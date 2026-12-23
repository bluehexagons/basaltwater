"""Bounded low-space reclamation of logs, downloads and unused build runtimes."""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess

from lib.agent.storage_inventory import inspect_storage, _mounts
from lib.atomic_io import write_json_atomic
from lib.builds.target_maintenance import trusted_path
from lib.cleanup_paths import process_uses_path, remove_checked_path
from lib.maintenance_defaults import BASALTWATER_TMP_DIRS, build_node_restore_marker
from lib.setup_directories import directory_fd
from lib.temporary_storage import SETUP_UPLOAD_PARENT, clean_temporary_artifacts
from lib.validation import validate_filesystem_path

SYSTEM_STORAGE_PATHS = ("/var/cache/apt/archives", "/var/log/journal", "/run/log/journal",
                        *BASALTWATER_TMP_DIRS, "/var/lib/systemd/coredump", SETUP_UPLOAD_PARENT)


def _run_system_cleaner(command: list[str], descriptor: int | None) -> None:
    executable = shutil.which(command[0])
    if not executable:
        raise OSError("Cleanup tool is unavailable")
    outcome = subprocess.run([executable, *command[1:]], capture_output=True, text=True,
                             timeout=120, check=False,
                             pass_fds=() if descriptor is None else (descriptor,))
    if outcome.returncode:
        raise OSError(f"Cleanup exit {outcome.returncode}: {(outcome.stderr or outcome.stdout or '')[-2000:]}")


def clean_system_storage(*, target: int, apply: bool, requirements: dict[str, dict] | None = None) -> list[dict]:
    from lib.managed_storage import _lock_fd, filesystem, needs_reclamation

    result = []
    candidates = [
        ("apt-downloads", "/var/cache/apt/archives",
         ["apt-get", "-o", "Dir::Cache::archives=/var/cache/apt/archives", "clean"]),
    ]
    for path in ("/var/log/journal", "/run/log/journal"):
        if os.path.isdir(path):
            candidates.append(("archived-journals", path,
                ["journalctl", f"--directory={path}", "--rotate", "--vacuum-size=64M", "--vacuum-time=7d"]))
    # Keep the OS administrator's age and exclusion policy. In particular,
    # --remove/--purge would discard files regardless of their retention age.
    for path in (*BASALTWATER_TMP_DIRS, "/var/lib/systemd/coredump"):
        if os.path.isdir(path):
            candidates.append(("expired-system-files", path,
                ["systemd-tmpfiles", "--clean", f"--prefix={path}"]))
    candidates.extend(("stale-basaltwater-temp", path, None)
                      for path in BASALTWATER_TMP_DIRS if os.path.isdir(path))
    if os.path.isdir(SETUP_UPLOAD_PARENT):
        candidates.append(("stale-setup-uploads", SETUP_UPLOAD_PARENT, None))
    for category, path, command in candidates:
        try:
            before = filesystem(path)
            needed = needs_reclamation(before, target=target, requirements=requirements)
        except (OSError, ValueError) as exc:
            result.append({"category": category, "path": path, "status": "failed", "reason": str(exc)[-2000:]})
            continue
        if not needed:
            continue
        row = {"category": category, "path": path, "status": "preview", "before": before}
        if command is not None:
            row["command"] = command
        result.append(row)
        try:
            if command is None:
                artifacts = clean_temporary_artifacts(path, apply=apply)
                row.update(selected=artifacts["selected"], deferred=artifacts["deferred"])
                if artifacts["failures"]:
                    raise OSError("\n".join(artifacts["failures"]))
            elif apply:
                _run_system_cleaner(command, _lock_fd.get())
            if apply:
                row["status"] = "cleaned"
        except (OSError, subprocess.SubprocessError) as exc:
            row.update(status="failed", reason=str(exc)[-2000:])
        if apply:
            try:
                after = filesystem(path)
                row["after"] = after
                if after["mount"] != before["mount"]:
                    raise ValueError("Cleanup filesystem changed during measurement")
                row["net_freed_bytes"] = after["free_bytes"] - before["free_bytes"]
                if before.get("inodes_supported") and after.get("inodes_supported"):
                    row["net_freed_inodes"] = after["free_inodes"] - before["free_inodes"]
            except (OSError, ValueError) as exc:
                reason = "; ".join(filter(None, (row.get("reason"), f"Final filesystem observation failed: {exc}")))
                row.update(status="failed", reason=reason[-2500:])
    return result


def _process_uids() -> set[int]:
    result = set()
    with os.scandir("/proc") as entries:
        for index, entry in enumerate(entries):
            if index >= 32768:
                raise ValueError("Process inventory exceeds limit")
            if entry.name.isdigit():
                try:
                    result.add(entry.stat(follow_symlinks=False).st_uid)
                except FileNotFoundError:
                    continue
    return result


def _kept_versions(root: Path, versions: list[Path]) -> set[str]:
    """Keep newest in each major and all exact/partial alias selections."""
    ordered = sorted(versions, key=lambda path: tuple(map(int, path.name[1:].split("."))), reverse=True)
    keep = set()
    majors = set()
    for version in ordered:
        major = version.name.split(".")[0]
        if major not in majors:
            majors.add(major)
            keep.add(version.name)
    aliases = root / "alias"
    count = 0
    if aliases.is_symlink():
        raise ValueError("Unsafe Node alias directory")
    if aliases.exists():
        def fail_scan(error):
            raise error
        for directory, dirs, files in os.walk(aliases, followlinks=False, onerror=fail_scan):
            for name in dirs + files:
                count += 1
                path = Path(directory) / name
                if count > 128 or path.is_symlink():
                    raise ValueError("Alias inventory is unsafe or too large")
            for name in files:
                path = Path(directory) / name
                if not stat.S_ISREG(path.lstat().st_mode) or path.stat().st_size > 1024:
                    raise ValueError("Invalid Node alias")
                value = path.read_text().strip().removeprefix("v")
                if re.fullmatch(r"\d+(?:\.\d+){0,2}", value):
                    match = next((v.name for v in ordered if v.name[1:] == value or v.name[1:].startswith(value + ".")), None)
                    if match:
                        keep.add(match)
    return keep


def clean_build_versions(*, target: int, apply: bool, requirements: dict[str, dict] | None = None) -> list[dict]:
    from common.service_tools.build_target import DEFAULT_CONFIG
    from lib.builds.storage_maintenance import converted_build_accounts
    from lib.builds.target_maintenance import target_maintenance
    from lib.managed_storage import BUILD_HOMES, accounts, filesystem, needs_reclamation

    builders = [account for account in accounts([]) if account.pw_name.startswith("build-")
                and account.pw_dir == f"{BUILD_HOMES}/{account.pw_name}"]
    result = _clean_node_versions(builders, target=target, apply=apply, requirements=requirements)
    if builders and os.path.lexists(DEFAULT_CONFIG):
        try:
            constrained = []
            for account in builders:
                path = os.path.join(account.pw_dir, ".nvm/versions/node")
                if account.pw_uid != 0 and os.path.isdir(path) and needs_reclamation(
                        filesystem(path), target=target, requirements=requirements):
                    constrained.append(account)
            if not constrained:
                return result
            with target_maintenance():
                converted = converted_build_accounts()
                result.extend(_clean_node_versions(
                    [account for account in constrained if account.pw_name in converted],
                    target=target, apply=apply, requirements=requirements, converted=True,
                ))
        except (OSError, ValueError, RuntimeError):
            result.append({"category": "node-runtime", "path": DEFAULT_CONFIG, "status": "deferred",
                           "reason": "Completed target conversion could not be verified"})
    return result


def _standard_build_runtime(version: Path) -> bool:
    """Defer prefixes with global tools other than the ordinary provisioned set."""
    packages = version / "lib/node_modules"
    binaries = version / "bin"
    if any(os.path.realpath(path) != str(path) for path in (packages, binaries)) or not (binaries / "node").is_file():
        return False
    return (all(path.name in {"bin", "include", "lib", "share", "CHANGELOG.md", "LICENSE", "README.md",
                             ".basaltwater-runtime.json"} for path in version.iterdir())
            and packages.is_dir()
            and all(path.name in {"corepack", "npm", "pnpm"} for path in packages.iterdir())
            and all(path.name in {"corepack", "node", "npm", "npx", "pnpm", "pnpx", "yarn", "yarnpkg", "pnpm.cjs"}
                    for path in binaries.iterdir()))


def _clean_node_versions(builders: list, *, target: int, apply: bool, requirements: dict[str, dict] | None,
                         converted: bool = False) -> list[dict]:
    from lib.managed_storage import activity, filesystem, needs_reclamation, safe_cache_path

    result = []
    for account in builders:
        home = account.pw_dir
        root = Path(home) / ".nvm"
        parent = root / "versions/node"
        descriptor = None
        try:
            if not parent.exists() or not needs_reclamation(filesystem(str(parent)), target=target, requirements=requirements):
                continue
            if activity(account.pw_uid):
                continue
            validate_filesystem_path(str(root), must_exist=True)
            if not safe_cache_path(str(root), home, account.pw_uid):
                raise ValueError("Unsafe NVM root")
            if apply:
                lock = ".basaltwater-runtime.lock"
                with directory_fd(str(root)) as root_fd:
                    try:
                        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=root_fd)
                        os.fchown(descriptor, account.pw_uid, account.pw_gid)
                    except FileExistsError:
                        descriptor = os.open(lock, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != account.pw_uid or info.st_mode & 0o077 or info.st_nlink != 1:
                    raise ValueError("Unsafe Node runtime lock")
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not safe_cache_path(str(parent), home, account.pw_uid):
                raise ValueError("Unsafe Node versions directory")
            versions = []
            for index, path in enumerate(parent.iterdir()):
                if index >= 128:
                    raise ValueError("Node version inventory exceeds limit")
                if re.fullmatch(r"v[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}", path.name):
                    if not safe_cache_path(str(path), home, account.pw_uid):
                        raise ValueError("Unsafe installed Node version")
                    versions.append(path)
            keep = _kept_versions(root, versions)
            if converted:
                # An explicit local alias may still be used by external tools.
                aliases = root / "alias"
                if aliases.exists() and any(path.name not in {"default", "lts"} for path in aliases.iterdir()):
                    continue
            candidates = keep if converted else {version.name for version in versions} - keep
            if not candidates:
                continue
            uids = _process_uids()
            for version in sorted(versions, key=lambda p: tuple(map(int, p.name[1:].split(".")))):
                if (version.name not in candidates
                        or not needs_reclamation(filesystem(str(version)), target=target, requirements=requirements)):
                    continue
                row = {"category": "node-runtime", "path": str(version), "status": "deferred"}
                result.append(row)
                if not safe_cache_path(str(version), home, account.pw_uid):
                    row["reason"] = "Version directory changed or is unsafe"
                    continue
                identity = version.lstat()
                measured = inspect_storage(home=home, paths=[str(version)], timeout=10)
                if measured["issues"] or len(measured["candidates"]) != 1:
                    row["reason"] = "Version inventory is unavailable or incomplete"
                    continue
                scan = measured["candidates"][0]
                if (scan["status"] != "measured" or set(scan["issues"]) - {"symlinks_skipped"}
                        or scan["other_owner_entries"] or scan["hardlinked_files"] or scan["is_mountpoint"]):
                    row["reason"] = "Version inventory is unsafe or incomplete"
                    continue
                row["allocated_bytes"] = scan["allocated_bytes"]
                if converted and not _standard_build_runtime(version):
                    row["reason"] = "Version contains custom tools or has an unexpected runtime layout"
                    continue

                def in_use():
                    return (bool(activity(account.pw_uid))
                            or converted and any(Path(mount).is_relative_to(version) for mount in _mounts())
                            or any(process_uses_path(str(version), uid=uid, include_open_files=True)
                                   for uid in uids | _process_uids()))

                if converted:
                    row["rebuild_cost"] = "A future local build reinstalls the Node toolchain"
                    marker = build_node_restore_marker(home)
                    trusted_path(os.path.dirname(marker), directory=True)
                    if apply:
                        if in_use():
                            row["reason"] = "Version is in use or process visibility is incomplete"
                            continue
                        if not os.path.lexists(marker):
                            write_json_atomic(marker, {})
                if remove_checked_path(str(version), identity, uid=account.pw_uid,
                                       in_use=in_use, dry_run=not apply):
                    row["status"] = "cleaned" if apply else "preview"
                else:
                    row["reason"] = "Version is in use or process visibility is incomplete"
        except (OSError, ValueError) as exc:
            result.append({"category": "node-runtime", "path": str(root), "status": "deferred_or_failed",
                           "reason": str(exc)[-2000:]})
        finally:
            if descriptor is not None:
                os.close(descriptor)
    return result
