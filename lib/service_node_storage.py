"""Pressure retention for the root-owned service interpreter."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import stat
import subprocess

from lib import service_node
from lib.agent.storage_inventory import _local, _mounts
from lib.atomic_io import read_json_file, read_regular_file, rename_noreplace
from lib.concurrency import resource_lock
from lib.maintenance_results import note_reclaimed
from lib.setup_directories import directory_fd

_OWNER = 0
_CONFIG = ("/etc/systemd/system", "/run/systemd/system", "/usr/lib/systemd/system",
           "/etc/default", "/etc/basaltwater", "/usr/local/bin")
_RETIRING = re.compile(r"\.retiring-(" + service_node._RELEASE_DIRECTORY.pattern + r")-(\d+)-(\d+)")


def _raise(error: OSError) -> None:
    raise error


def _pinned(path: Path) -> bool:
    """Look for literal release paths in service units, configuration and launchers."""
    needle = os.fsencode(path)
    remaining = 64 * 1024 * 1024
    entries = 0
    for root in _CONFIG:
        try:
            info = os.lstat(root)
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("Service configuration directory is unsafe")
        for directory, folders, files in os.walk(root, onerror=_raise):
            for name in folders + files:
                entries += 1
                if entries > 16384:
                    raise ValueError("Service configuration inventory limit")
                candidate = Path(directory) / name
                info = candidate.lstat()
                if stat.S_ISLNK(info.st_mode):
                    resolved = candidate.resolve()
                    if resolved.is_relative_to(path):
                        return True
                    if resolved == Path("/dev/null") or root == "/usr/local/bin":
                        continue
                    if any(resolved.is_relative_to(base) for base in _CONFIG if base != "/usr/local/bin"):
                        continue  # Already scanned under its canonical configuration root.
                    # A unit can be linked into systemd from another directory.
                    # Never recurse into arbitrary linked directory trees.
                    candidate = resolved
                    info = candidate.lstat()
                    if not stat.S_ISREG(info.st_mode) or info.st_uid != _OWNER or info.st_mode & 0o022:
                        raise ValueError("Cannot verify linked service configuration")
                if stat.S_ISDIR(info.st_mode):
                    continue
                if root == "/usr/local/bin" and not name.startswith("basaltwater-"):
                    continue
                data = read_regular_file(str(candidate), max_bytes=min(remaining, 4 * 1024 * 1024))
                remaining -= len(data)
                if re.search(re.escape(needle) + rb"(?![0-9.])", data):
                    return True
    return False


def _live(paths: tuple[Path, ...], proc: Path = Path("/proc")) -> bool:
    """Check all UIDs. Never treat an inaccessible process as an idle one."""
    if (int(os.readlink(proc / "self")) != os.getpid() or not (proc / "1").is_dir()
            or re.search(r"\bhidepid=(?!0\b|off\b)", (proc / "self/mountinfo").read_text())):
        raise ValueError("Incomplete process visibility")
    pattern = re.compile(b"(?:" + b"|".join(re.escape(os.fsencode(p)) for p in paths) + rb")(?![0-9.])")
    for index, entry in enumerate(proc.iterdir()):
        if index >= 32768:
            raise ValueError("Process inventory limit")
        if not entry.name.isdigit():
            continue
        try:
            fields = (entry / "stat").read_bytes().rsplit(b") ", 1)[-1].split()
            if fields[0] == b"Z" or int(fields[6]) & 0x200000:  # PF_KTHREAD
                continue
            for link in ("exe", "cwd", "root"):
                if pattern.search(os.fsencode(os.readlink(entry / link))):
                    return True
            for filename in ("cmdline", "maps"):
                if pattern.search(read_regular_file(str(entry / filename), max_bytes=4 * 1024 * 1024)):
                    return True
            for number, descriptor in enumerate((entry / "fd").iterdir()):
                if number >= 4096:
                    raise ValueError("Process descriptor inventory limit")
                try:
                    if pattern.search(os.fsencode(os.readlink(descriptor))):
                        return True
                except FileNotFoundError:
                    continue  # Closed descriptor, including our own scandir.
        except (FileNotFoundError, ProcessLookupError):
            try:
                entry.stat()
            except FileNotFoundError:
                continue
            raise ValueError("Incomplete process visibility") from None
    return False


def _measure(path: Path) -> int:
    mounts = _mounts()
    if not _local(str(path), mounts) or any(Path(m).is_relative_to(path) for m in mounts):
        raise ValueError("Mounted or nonlocal service release")
    service_node._root_owned_path(path, directory=True)
    root = path.lstat()
    size = root.st_blocks * 512
    entries = 0
    for directory, folders, files in os.walk(path, onerror=_raise):
        for name in folders + files:
            info = os.lstat(os.path.join(directory, name))
            entries += 1
            if (entries > 100000 or info.st_dev != root.st_dev or info.st_uid != _OWNER
                    or not stat.S_ISLNK(info.st_mode) and info.st_mode & 0o022
                    or not stat.S_ISDIR(info.st_mode) and (
                        not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)) or info.st_nlink != 1)):
                raise ValueError("Unsafe service release contents or inventory limit")
            size += info.st_blocks * 512
    return size


def _selection(parent: Path) -> tuple[str, str]:
    current = service_node.verify_service_node()
    record = parent / ".selection.json"
    service_node._root_owned_path(record)
    selected = read_json_file(str(record), max_bytes=1024)
    if (not isinstance(selected, dict) or selected.get("current") != current
            or not isinstance(previous := selected.get("previous"), str) or previous == current
            or not service_node._RELEASE_DIRECTORY.fullmatch(previous)):
        raise ValueError("Unverified service Node rollback")
    service_node._verify_runtime(parent / previous, previous)
    return current, previous


def clean_service_versions(*, apply: bool, requirements: dict[str, dict]) -> list[dict]:
    """Inventory under the installer lock, resuming only identity-bound retirements."""
    parent = Path(service_node.SERVICE_NODE_PARENT)
    rows = []
    try:
        try:
            parent.lstat()
        except FileNotFoundError:
            return []
        if os.geteuid() != _OWNER:
            raise ValueError("Service Node maintenance requires root")
        service_node._root_owned_path(parent, directory=True)
        with resource_lock("service-node", str(parent)):
            paths = []
            for index, path in enumerate(parent.iterdir()):
                if index >= 128:
                    raise ValueError("Service release inventory limit")
                paths.append(path)
            try:
                current, previous = _selection(parent)
                blocked = "Pending service Node install" if any(p.name.startswith(".node-stage-") for p in paths) else None
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                current = previous = None
                blocked = "Current or rollback selection unverified"
            for path in sorted(paths):
                retry = _RETIRING.fullmatch(path.name)
                version = retry[1] if retry else path.name
                if not service_node._RELEASE_DIRECTORY.fullmatch(version):
                    continue
                row = dict(path=str(path), category="service-node", status="deferred")
                rows.append(row)
                try:
                    _maintain_release(row, path, version, bool(retry), current, previous,
                                      blocked, apply=apply, requirements=requirements)
                except (OSError, ValueError, RuntimeError, IndexError):
                    row.update(status="failed" if row["status"] == "preview" else "deferred",
                               reason="Release disposal failed" if row["status"] == "preview" else
                               "Release, configuration or process inventory incomplete")
    except (OSError, ValueError, RuntimeError):
        rows.append(dict(path=str(parent), category="service-node", status="deferred",
                         reason="Service installer busy or release inventory unavailable"))
    return rows


def _maintain_release(row: dict, path: Path, version: str, retry: bool,
                      current: str | None, previous: str | None, blocked: str | None,
                      *, apply: bool, requirements: dict[str, dict]) -> None:
    from lib.managed_storage import filesystem, needs_reclamation

    parent = path.parent
    identity = path.lstat()
    row["allocated_bytes"] = _measure(path)
    before = row["before"] = filesystem(str(path))
    original = parent / version
    if blocked or current is None:
        row["reason"] = blocked or "Unknown current release"
    elif version in (current, previous):
        row.update(status="protected", reason="current" if version == current else "rollback")
    elif tuple(map(int, version[1:].split("."))) > tuple(map(int, current[1:].split("."))):
        row["reason"] = "Possible staged release"
    elif not retry and not needs_reclamation(before, target=0, requirements=requirements):
        row["status"] = "below_limits"
    else:
        destination = parent / f".retiring-{version}-{identity.st_dev}-{identity.st_ino}"
        if retry:
            if path != destination or os.path.lexists(original):
                raise ValueError("Ambiguous interrupted retirement")
        else:
            service_node._root_owned_path(path / "bin/node")
            service_node._root_owned_path(path / "lib/node_modules/npm/bin/npm-cli.js")
        if _pinned(original):
            row["reason"] = "Pinned by service configuration"
            return
        if _live((original, destination)):
            row["reason"] = "Live service release"
            return
        row["status"] = "preview"
        if apply:
            # Persist the original version and inode in the isolated
            # name before removing even the first file.
            with directory_fd(str(parent)) as fd:
                if not os.path.samestat(identity, path.lstat()):
                    raise ValueError("Service release changed")
                if not retry:
                    rename_noreplace(fd, version, destination.name)
                os.fsync(fd)
                if not os.path.samestat(identity, destination.lstat()):
                    raise ValueError("Isolated release changed")
                size = _measure(destination)
                shutil.rmtree(destination.name, dir_fd=fd)
                os.fsync(fd)
            note_reclaimed(size)
            row["status"] = "cleaned"
            row["after"] = filesystem(str(parent))
            row["net_freed_bytes"] = row["after"]["free_bytes"] - before["free_bytes"]
