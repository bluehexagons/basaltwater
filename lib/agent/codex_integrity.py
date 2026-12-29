"""Bounded checks for Codex package equality, channel selection and rollback."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile

from lib.agent.storage_inventory import _local, _mounts
from lib.atomic_io import fsync_tree, parse_json, read_json_file, read_regular_file
from lib.release_management import validate_release_sha256_digest


def _fail(error: OSError) -> None:
    raise error


def package_digest(package: Path, *, selected_ns: int | None = None) -> str:
    """Include every relative name, type, executable mode, link and file byte."""
    mounts = _mounts()
    if not _local(str(package), mounts) or any(Path(m).is_relative_to(package) for m in mounts):
        raise ValueError("Mounted or remote Codex package")
    root = package.lstat()
    if (not stat.S_ISDIR(root.st_mode) or root.st_uid != os.geteuid()
            or selected_ns is not None and root.st_ctime_ns > selected_ns):
        raise ValueError("Unverified Codex package directory")
    digest = hashlib.sha256()
    remaining = 2 * 1024**3
    entries = 0
    for directory, dirs, files in os.walk(package, onerror=_fail):
        dirs.sort()
        for name in sorted(dirs + files):
            path = Path(directory) / name
            relative = str(path.relative_to(package))
            info = path.lstat()
            entries += 1
            remaining -= info.st_size
            if (entries > 8192 or remaining < 0 or info.st_uid != os.geteuid()
                    or selected_ns is not None and (info.st_ctime_ns > selected_ns
                        or stat.S_ISREG(info.st_mode) and info.st_nlink != 1)):
                raise ValueError("Unverified Codex package contents")
            digest.update(os.fsencode(relative) + b"\0" + str(info.st_mode).encode() + b"\0")
            if stat.S_ISDIR(info.st_mode):
                continue
            if stat.S_ISLNK(info.st_mode) and relative == "codex" and os.readlink(path) == "bin/codex":
                digest.update(b"bin/codex\0")
                continue
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Unexpected Codex package entry")
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
                if not os.path.samestat(info, os.fstat(stream.fileno())):
                    raise ValueError("Codex package file replaced")
                digest.update(hashlib.file_digest(stream, "sha256").digest())
                if os.fstat(stream.fileno()).st_ctime_ns != info.st_ctime_ns:
                    raise ValueError("Codex package file changed")
    after = package.lstat()
    if not os.path.samestat(root, after) or root.st_ctime_ns != after.st_ctime_ns:
        raise ValueError("Codex package changed during verification")
    return digest.hexdigest()


def _current(home: str) -> Path:
    from lib.agent.storage import codex_package_for_executable

    link = Path(home) / ".codex/packages/standalone/current"
    package = link.resolve(strict=True)
    launcher = str(Path(home) / ".local/bin/codex")
    if (not link.is_symlink() or link.lstat().st_uid != os.geteuid()
            or package.parent != link.parent / "releases"
            or codex_package_for_executable(home, launcher) != str(package)):
        raise ValueError("Codex launcher and selection differ")
    return package


def _complete(package: Path) -> dict:
    manifest = read_json_file(str(package / "codex-package.json"), max_bytes=65536)
    if not isinstance(manifest, dict):
        raise ValueError("Invalid Codex manifest")
    for key, name in (("execServer", "bin/codex-exec-server"), ("resourcesDir", "codex-resources"),
                      ("pathDir", "codex-path")):
        if key in manifest and manifest[key] != name:
            raise ValueError("Unknown Codex package layout")
    for name in ("bin/codex", "bin/codex-exec-server", "codex-resources/bwrap", "codex-path/rg"):
        info = (package / name).lstat()
        if not stat.S_ISREG(info.st_mode) or not info.st_size or not info.st_mode & 0o111:
            raise ValueError("Incomplete Codex package")
    return manifest


def _latest() -> dict:
    result = subprocess.run(
        ["/usr/bin/curl", "-q", "--fail", "--silent", "--location", "--proto", "=https",
         "--max-time", "10", "--max-filesize", "4194304", "https://releases.openai.com/codex/channels/latest"],
        check=True, capture_output=True, timeout=12,
    )
    value = parse_json(result.stdout)
    if not isinstance(value, dict) or not isinstance(value.get("assets"), list):
        raise ValueError("Missing Codex channel assets")
    return value


def verified_current(home: str, version: str) -> bool:
    """Only skip the rolling installer for an intact, already subscribed selection."""
    try:
        package = _current(home)
        root = package.parent.parent
        if read_regular_file(str(root / "auto-update-version"), max_bytes=256).decode().strip() != package.name:
            return False
        manifest = _complete(package)
        number = manifest["version"]
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", number) or version != "codex-cli " + number:
            return False
        selected = (root / "current").lstat()
        latest = _latest()
        if latest.get("tag_name") != "rust-v" + number:
            return False
        for name in (f"codex-package-{manifest['target']}.tar.gz", "codex-package_SHA256SUMS"):
            matches = [item.get("digest") for item in latest["assets"] if isinstance(item, dict) and item.get("name") == name]
            if len(matches) != 1 or not isinstance(matches[0], str):
                return False
            validate_release_sha256_digest(matches[0])
        package_digest(package, selected_ns=selected.st_ctime_ns)
        return _current(home) == package and selected.st_ctime_ns == (root / "current").lstat().st_ctime_ns
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, IndexError):
        return False


def snapshot(package: Path, directory: Path, *, link: bool = False) -> tuple[str, str]:
    """Publish a durable copy, or protect the prior inactive release against unlink."""
    digest = package_digest(package)
    root = Path(tempfile.mkdtemp(dir=directory, prefix="codex-package-"))
    destination = root / package.name
    try:
        shutil.copytree(package, destination, symlinks=True, copy_function=os.link if link else shutil.copy2)
        if package_digest(destination) != digest:
            raise ValueError("Codex snapshot differs from source")
        fsync_tree(str(root))
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return str(destination / "bin/codex"), digest
    except BaseException:
        shutil.rmtree(root)
        raise


def duplicate(home: str, backup: str) -> bool:
    package = _current(home)
    saved = Path(backup).parents[1]
    return (saved.name == package.name and not saved.samefile(package)
            and package_digest(saved) == package_digest(package))


def previous_selection(home: str) -> Path:
    """Bind the vendor's previous selection to the unchanged current symlink."""
    from lib.agent.storage import codex_package_for_executable

    package = _current(home)
    root = package.parent.parent
    info = (root / "current").lstat()
    seconds, nanos = divmod(info.st_ctime_ns, 10**9)
    identity = f"{info.st_dev} {info.st_ino} {seconds}.{nanos:09d}"
    history_path = root / "selection-history"
    if history_path.lstat().st_uid != os.geteuid():
        raise ValueError("Unexpected Codex selection history owner")
    history = read_regular_file(str(history_path), max_bytes=1024).decode().splitlines()
    if (len(history) != 3 or history[0] != package.name or history[2] != identity
            or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+-[\w.-]+", history[1])):
        raise ValueError("Unverified Codex selection history")
    previous = package.parent / history[1]
    executable = str(previous / "bin/codex")
    if previous == package or codex_package_for_executable(home, executable) != str(previous):
        raise ValueError("No independent Codex rollback")
    return previous


def previous_release(home: str) -> Path:
    previous = previous_selection(home)
    package = _current(home)
    info = (package.parent.parent / "current").lstat()
    if (previous.stat().st_ctime_ns > info.st_ctime_ns
            or _complete(previous)["target"] != _complete(package)["target"]):
        raise ValueError("Codex rollback platform mismatch")
    package_digest(previous, selected_ns=info.st_ctime_ns)
    return previous
