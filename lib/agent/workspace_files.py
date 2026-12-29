"""Identify and preserve ignored worktree files before managed Git removal."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import time

from lib.agent.storage_inventory import _local, _mounts, _open_directory
from lib.agent.task_context import private_directory
from lib.atomic_io import fsync_tree, write_json_atomic
from lib.streamed_process import run_captured


def _read(path: Path, deadline: float, destination: Path | None = None) -> dict:
    parent = _open_directory(str(path.parent))
    try:
        descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    finally:
        os.close(parent)
    with os.fdopen(descriptor, "rb") as source:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise ValueError("Ignored entry is not an owned regular file")
        digest = hashlib.sha256()
        output = destination.open("xb") if destination else None
        try:
            while chunk := source.read(1024 * 1024):
                if time.monotonic() >= deadline:
                    raise ValueError("Ignored file inspection timed out")
                digest.update(chunk)
                if output:
                    output.write(chunk)
        finally:
            if output:
                output.close()
        if os.fstat(descriptor).st_ctime_ns != info.st_ctime_ns:
            raise ValueError("Ignored file changed during inspection")
    return {"bytes": info.st_size, "mode": stat.S_IMODE(info.st_mode), "sha256": digest.hexdigest()}


def ignored_files(path: Path) -> dict:
    mounts = _mounts()
    if not _local(str(path), mounts) or any(Path(mount).is_relative_to(path) for mount in mounts):
        raise ValueError("Worktree contains mounts or is not local")
    result = run_captured(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(path),
         "ls-files", "-z", "--others", "--ignored", "--exclude-standard"],
        timeout=20, max_bytes=16 * 1024 * 1024,
    )
    if result.returncode or result.stderr or "\ufffd" in result.stdout:
        raise ValueError("Git ignored file inventory incomplete")
    files = {}
    deadline = time.monotonic() + 30
    for name in result.stdout.split("\0"):
        if not name:
            continue
        if (len(files) >= 100000 or Path(name).is_absolute() or ".." in Path(name).parts
                or str(Path(name)) != name or time.monotonic() >= deadline):
            raise ValueError("Unsafe or incomplete ignored file inventory")
        files[name] = _read(path / name, deadline)
    return files


def review_ignored(record: dict, files: dict, ownership: dict | None) -> dict:
    info = os.lstat(record["path"])
    plan = [record["path"], info.st_dev, info.st_ino, record["branch"], record["head"],
            record["primary_head"], ownership, files]
    return {"ignored_count": len(files), "ignored_bytes": sum(item["bytes"] for item in files.values()),
            "revision": hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()}


def preserve_ignored(home: Path, record: dict, files: dict) -> Path:
    """Leave a private, verified copy with branch, commits and per-file digests."""
    worktree = Path(record["path"])
    parent = home / ".local/state/basaltwater/workspace-archives"
    if parent.is_relative_to(worktree):
        raise ValueError("Cannot preserve ignored files inside the worktree")
    private_directory(str(home), parent, create=True)
    archive = Path(tempfile.mkdtemp(prefix="worktree-", dir=parent))
    deadline = time.monotonic() + 120
    for name, expected in files.items():
        destination = archive / "files" / name
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if _read(worktree / name, deadline, destination) != expected:
            raise ValueError("Ignored file changed while preserving it")
        destination.chmod(expected["mode"] & 0o777)
        if _read(destination, deadline) != expected:
            raise ValueError("Ignored archive verification failed")
    write_json_atomic(str(archive / "manifest.json"), {**record, "files": files})
    fsync_tree(str(archive))
    fd = _open_directory(str(parent))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return archive
