"""Keep controller setup attempts within bounds without operator action.

Installed on its own with the CachyOS cleanup copy, so it imports no other
build module.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import fcntl
import os
import re
import shutil
import stat
import time

from lib.agent.storage_inventory import _mounts
from lib.atomic_io import rename_noreplace
from lib.operation_state import OperationRecord, OperationStateError, OperationStateStore
from lib.setup_directories import directory_fd


ARCHIVE_PREFIX = "archived-"
MAX_ENTRIES = 100000
KEPT_ATTEMPTS = 3
KEPT_SECONDS = 7 * 24 * 60 * 60
# Finished builds that a later deployment of the same commit can reuse.
BUILD_CACHE = "build-cache"
BUILD_CACHE_NAME = re.compile(r"([0-9a-f]{64}-[0-9a-f]{64})\.(json|bundle)")
BUILD_CACHE_PARTIAL = ".partial-"
BUILD_CACHE_BYTES = 4 * 1024**3
# Preparing pinned sources needs 7 GiB free. Cached builds must not cause a refusal.
BUILD_CACHE_FREE_BYTES = 8 * 1024**3
_PARTIAL_SECONDS = 24 * 60 * 60
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_DELIVERY_PAYLOAD = re.compile(
    r"artifact-[0-9a-f]{32}\.bundle|verified-[0-9a-f]{32}|\.verify-retry-.+"
    r"|\.artifact-[0-9a-f]{32}|\.bundle-[0-9a-f]{32}|\.basaltwater-artifact-[0-9a-f]{32}\.part")


@dataclass
class AttemptRetirement:
    """What one retention pass changed and what it had to leave."""

    retired: int = 0
    freed_bytes: int = 0
    kept_whole: int = 0
    deferred: int = 0
    failures: list[str] = field(default_factory=list)


def payload_inventory(parent: int, names: list[str]) -> dict:
    """Measure payloads below one attempt, refusing links, mounts and other owners."""
    result = {}
    device = os.fstat(parent).st_dev
    parent_path = os.readlink(f"/proc/self/fd/{parent}")
    for mount in _mounts():
        if any(mount == parent_path + "/" + name or mount.startswith(parent_path + "/" + name + "/") for name in names):
            raise ValueError("Controller payload contains a mounted filesystem")

    def walk(directory, name, relative, depth):
        if depth > 64 or len(result) >= MAX_ENTRIES:
            raise ValueError("Controller payload inventory exceeds bounds")
        try:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return
        if (info.st_uid != os.geteuid() or info.st_dev != device
                or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
                or stat.S_ISREG(info.st_mode) and info.st_nlink != 1):
            raise ValueError("Controller payload has unsafe ownership, type, links or mount")
        identity = [info.st_dev, info.st_ino, info.st_mode, info.st_uid]
        if stat.S_ISREG(info.st_mode):
            identity += [info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
        result[relative] = dict(identity=identity, logical_bytes=info.st_size, allocated_bytes=info.st_blocks * 512)
        if stat.S_ISDIR(info.st_mode):
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            try:
                for entry in sorted(os.listdir(child)):
                    walk(child, entry, relative + "/" + entry, depth + 1)
            finally:
                os.close(child)

    for name in names:
        parts = name.split("/")
        if len(parts) == 1:
            walk(parent, name, name, 0)
        else:
            directory = os.open(parts[0], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            try:
                walk(directory, parts[1], name, 0)
            finally:
                os.close(directory)
    return result


def _started(root: int, name: str) -> float:
    """Return when preparation finished, which later maintenance does not change."""
    try:
        return os.stat(name + "/prepared.json", dir_fd=root, follow_symlinks=False).st_mtime
    except OSError:
        return os.stat(name, dir_fd=root, follow_symlinks=False).st_mtime


def _remove_payloads(attempt: int, *, apply: bool) -> int | None:
    """Remove rebuildable payloads. Return None when the attempt must stay whole."""
    try:
        if not stat.S_ISREG(os.stat("prepared.json", dir_fd=attempt, follow_symlinks=False).st_mode):
            return None
    except FileNotFoundError:
        # A source process may outlive a preparation that never finished.
        return None
    try:
        names = ["sources"]
        if "delivery" in os.listdir(attempt):
            delivery = os.open("delivery", _DIRECTORY, dir_fd=attempt)
            try:
                names += ["delivery/" + name for name in os.listdir(delivery) if _DELIVERY_PAYLOAD.fullmatch(name)]
            finally:
                os.close(delivery)
        # Refuse links, mounts and other owners before removing anything.
        entries = payload_inventory(attempt, names)
        if apply:
            for name in names:
                if name in entries and stat.S_ISDIR(entries[name]["identity"][2]):
                    shutil.rmtree(name, dir_fd=attempt)
                elif name in entries:
                    os.unlink(name, dir_fd=attempt)
        return sum(entry["allocated_bytes"] for entry in entries.values())
    except (OSError, ValueError):
        return None


def retire_attempts(host_root: str, operation: OperationRecord | None, *, apply: bool = True,
                    now: float | None = None) -> AttemptRetirement:
    """Retire one target's older attempts while the caller owns its setup journal.

    Recovery only ever opens the attempt named by the journal's unfinished
    operation, so every other attempt is history, whether it succeeded or a
    retry replaced it. The newest few stay complete for a week. Older ones lose
    their sources and bundles and move to ``archived-ATTEMPT``, which keeps the
    prepared requests, receipts and failure records. An attempt whose payloads
    cannot be removed safely is archived whole, so it cannot block later setups.
    """
    active = None
    if operation is not None:
        path = operation.context.get("attempt")
        if not isinstance(path, str) or os.path.dirname(path) != host_root:
            raise OperationStateError("The unfinished build setup does not name an attempt in this workspace")
        active = os.path.basename(path)
    now = time.time() if now is None else now
    result = AttemptRetirement()
    with directory_fd(host_root) as root:
        info = os.fstat(root)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("Setup attempts must be in a private directory owned by this account")
        attempts = sorted(((_started(root, name), name) for name in os.listdir(root)
                           if re.fullmatch(r"[0-9a-f]{32}", name) and name != active), reverse=True)
        for position, (started, name) in enumerate(attempts):
            if position < KEPT_ATTEMPTS and now - started < KEPT_SECONDS:
                continue
            try:
                attempt = os.open(name, _DIRECTORY, dir_fd=root)
                try:
                    if os.fstat(attempt).st_uid != os.geteuid():
                        raise PermissionError("Attempt belongs to another account")
                    freed = _remove_payloads(attempt, apply=apply)
                    if apply:
                        os.fsync(attempt)
                finally:
                    os.close(attempt)
                if apply:
                    rename_noreplace(root, name, ARCHIVE_PREFIX + name)
            except OSError as error:
                result.failures.append(f"{host_root}/{name}: {error.strerror or error}")
                continue
            result.retired += 1
            result.freed_bytes += freed or 0
            result.kept_whole += freed is None
        if apply and result.retired:
            os.fsync(root)
    return result


def retire_workspace_attempts(workspace: str, *, apply: bool) -> AttemptRetirement:
    """Retire older attempts for every target in one controller workspace."""
    total = AttemptRetirement()
    base = os.path.join(workspace, "build-setups")
    try:
        names = sorted(os.listdir(base))
    except FileNotFoundError:
        return total
    except OSError as error:
        total.failures.append(f"{base}: {error.strerror}")
        return total
    for name in names:
        host_root = os.path.join(base, name)
        journal = os.path.join(host_root, "setup.json")
        if not re.fullmatch(r"[0-9a-f]{64}", name) or not os.path.lexists(journal + ".lock"):
            continue
        try:
            with OperationStateStore(journal).ownership() as store:
                result = retire_attempts(host_root, store.load(), apply=apply)
        except OperationStateError:
            # A running setup or an unreadable journal keeps every attempt.
            total.deferred += 1
            continue
        except (OSError, ValueError) as error:
            total.failures.append(f"{host_root}: {error}")
            continue
        total.retired += result.retired
        total.freed_bytes += result.freed_bytes
        total.kept_whole += result.kept_whole
        total.failures += result.failures
    return total


def prune_build_cache(workspace: str, *, apply: bool, reserve: int = 0, now: float | None = None) -> int:
    """Drop expired builds, then the oldest until both space limits hold.

    ``reserve`` makes room for one more bundle. Every cached build can be made
    again, so this never asks for operator action. Return the bytes it frees.
    """
    root = os.path.join(workspace, BUILD_CACHE)
    if not os.path.lexists(root):
        return 0
    with directory_fd(root) as directory:
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("The build cache must be a private directory owned by this account")
        fcntl.flock(directory, fcntl.LOCK_EX)
        return prune_locked_build_cache(directory, apply=apply, reserve=reserve, now=now)


def prune_locked_build_cache(directory: int, *, apply: bool, reserve: int = 0, now: float | None = None) -> int:
    """Measure and evict while the caller holds the cache directory lock."""
    now = time.time() if now is None else now
    builds: dict[str, dict[str, os.stat_result]] = {}
    stale = []
    for name in os.listdir(directory):
        match = BUILD_CACHE_NAME.fullmatch(name)
        try:
            found = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            # Another setup gave up on its partial copy, which needs no lock.
            continue
        if match is not None:
            builds.setdefault(match[1], {})[name] = found
        elif name.startswith(BUILD_CACHE_PARTIAL) and now - found.st_mtime >= _PARTIAL_SECONDS:
            stale.append({name: found})
    kept = []
    for key, files in builds.items():
        # Publication holds this lock, so half an entry is left from a crash.
        if len(files) == 2 and 0 <= now - files[key + ".bundle"].st_mtime < KEPT_SECONDS:
            kept.append((files[key + ".bundle"].st_mtime, _allocated(files), files))
        else:
            stale.append(files)
    freed = sum(_allocated(files) for files in stale)
    space = os.fstatvfs(directory)
    free = space.f_bavail * space.f_frsize + freed - reserve
    total = sum(size for _, size, _ in kept) + reserve
    for _, size, files in sorted(kept, key=lambda build: build[0]):
        if total <= BUILD_CACHE_BYTES and free >= BUILD_CACHE_FREE_BYTES:
            break
        stale.append(files)
        total, free, freed = total - size, free + size, freed + size
    if apply and stale:
        for files in stale:
            # The record goes first: a bundle without one is never used.
            for name in sorted(files, reverse=True):
                os.unlink(name, dir_fd=directory)
        os.fsync(directory)
    return freed


def _allocated(files: dict[str, os.stat_result]) -> int:
    return sum(info.st_blocks * 512 for info in files.values())
