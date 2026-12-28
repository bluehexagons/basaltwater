"""Opt-in scratch directories for the login account's cache maintenance."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
import errno
import fcntl
import os
import re
import secrets
import stat
import time

from lib.agent.storage_inventory import _local, _mounts, _scan
from lib.cleanup_paths import remove_checked_path
from lib.setup_directories import directory_fd


CACHE = "basaltwater-artifacts"
_ID = re.compile("[0-9a-f]{32}")
_MARKER = "user.basaltwater.disposable"
_DAY = 86400


def _private(info: os.stat_result) -> bool:
    return (stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
            and stat.S_IMODE(info.st_mode) == 0o700)


@contextmanager
def _pool(home: str, *, create: bool = False) -> Iterator[tuple[str, int] | None]:
    """Serialize registration, cancellation and removal without a lock file."""
    root = os.path.join(home, ".cache", CACHE)
    with ExitStack() as stack:
        mounts = _mounts()
        if not _local(root, mounts) or root in mounts:
            raise ValueError("Disposable storage requires a local cache directory")
        try:
            with directory_fd(home) as parent:
                if os.fstat(parent).st_uid != os.geteuid():
                    raise ValueError("Expected the current account's home")
            fd = stack.enter_context(directory_fd(root, create=create, mode=0o700))
        except FileNotFoundError:
            if create:
                raise
            yield None
            return
        if not _private(os.fstat(fd)):
            raise ValueError("Expected a private artifact directory")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield root, fd


def _marker(name: str, info: os.stat_result, created: int, days: int) -> bytes:
    # An ordinary copy, replacement or rename must not inherit consent.
    return f"1:{name}:{info.st_ino}:{created}:{days}".encode("ascii")


def _registration(fd: int, name: str) -> dict | None:
    info = os.fstat(fd)
    if not _private(info):
        return None
    try:
        raw = os.getxattr(fd, _MARKER)
    except OSError as exc:
        if exc.errno == errno.ENODATA:
            return None
        raise
    match = re.fullmatch(rb"1:[0-9a-f]{32}:[0-9]+:([0-9]{1,12}):([0-9]{1,2})", raw)
    if not match:
        return None
    created, days = map(int, match.groups())
    if not 1 <= days <= 90 or raw != _marker(name, info, created, days):
        return None
    return {"id": name, "keep_days": days, "eligible_after": created + days * _DAY}


def register_artifact(home: str, days: int) -> dict:
    """Allocate an empty directory. Never enroll a caller-supplied path."""
    if not 1 <= days <= 90:
        raise ValueError("--keep-days must be between 1 and 90")
    with _pool(home, create=True) as pool:
        assert pool is not None
        root, parent = pool
        name = secrets.token_hex(16)
        path = os.path.join(root, name)
        os.mkdir(name, 0o700, dir_fd=parent)
        try:
            with directory_fd(path) as fd:
                info = os.fstat(fd)
                if not _private(info):
                    raise OSError("Could not create a private artifact directory")
                marker = _marker(name, info, int(time.time()), days)
                os.setxattr(fd, _MARKER, marker, os.XATTR_CREATE)
                registration = _registration(fd, name)
                if registration is None:
                    raise OSError("Could not verify artifact registration")
                return {**registration, "path": path}
        except OSError:
            os.rmdir(name, dir_fd=parent)
            raise


def keep_artifact(home: str, name: str) -> dict:
    """Cancel automatic cleanup in place, leaving the contents intact."""
    if not _ID.fullmatch(name):
        raise ValueError("Invalid artifact ID")
    with _pool(home) as pool:
        if pool is not None:
            path = os.path.join(pool[0], name)
            if path not in _mounts():
                with directory_fd(path) as fd:
                    if _registration(fd, name):
                        os.removexattr(fd, _MARKER)
                        return {"id": name, "path": path, "registered": False}
    raise ValueError("No matching artifact registration")


def _registered(root: str, parent: int) -> Iterator[tuple[dict, os.stat_result]]:
    mounts = _mounts()
    with os.scandir(parent) as entries:
        for entry in entries:
            if not _ID.fullmatch(entry.name) or not entry.is_dir(follow_symlinks=False):
                continue
            path = os.path.join(root, entry.name)
            if path in mounts:
                continue
            with directory_fd(path) as fd:
                registration = _registration(fd, entry.name)
                info = os.fstat(fd)
            if registration:
                yield {**registration, "path": path}, info


def list_artifacts(home: str) -> dict:
    items = []
    with _pool(home) as pool:
        if pool is not None:
            for item, _ in _registered(*pool):
                if len(items) == 256:
                    return {"items": items, "truncated": True}
                items.append(item)
    return {"items": items, "truncated": False}


def _safe_to_remove(path: str, item: dict, *, check_age: bool, now: float = 0.0) -> bool:
    mounts = _mounts()
    if any(m == path or m.startswith(path + "/") for m in mounts):
        return False
    report = _scan(path, mounts, {"entries": 250000, "deadline": time.monotonic() + 10},
                   entry_limit=250000, now=now or time.time())
    # rmtree unlinks interior symlinks without following them.
    if (report["status"] != "measured" or set(report["issues"]) - {"symlinks_skipped"}
            or report["other_owner_entries"] or report["owner_uid"] != os.geteuid()):
        return False
    if check_age and (report["newest_file_mtime"] or 0) > now - item["keep_days"] * _DAY:
        return False
    with directory_fd(path) as fd:
        registration = _registration(fd, item["id"])
    return registration is not None and {**registration, "path": item["path"]} == item


def _eligible(path: str, item: dict, now: float) -> bool:
    return _safe_to_remove(path, item, check_age=True, now=now)


def _verify_isolated(path: str, item: dict, now: float, *, check_age: bool = True) -> None:
    """Catch nested writes, mounts or lost consent during the process scan."""
    try:
        if _safe_to_remove(path, item, check_age=check_age, now=now):
            return
    except (ValueError, IndexError) as exc:
        raise OSError("Could not recheck isolated artifact") from exc
    raise OSError("Artifact changed during cleanup")


def remove_artifact(home: str, name: str, *, busy: Callable[[str], bool]) -> dict:
    """Remove one explicitly registered disposable directory immediately after safety checks."""
    if not _ID.fullmatch(name):
        raise ValueError("Invalid artifact ID")
    with _pool(home) as pool:
        if pool is None:
            raise ValueError("No matching artifact registration")
        path = os.path.join(pool[0], name)
        if path in _mounts():
            raise ValueError("No matching artifact registration")
        try:
            with directory_fd(path) as fd:
                registration = _registration(fd, name)
                info = os.fstat(fd)
        except OSError as exc:
            raise ValueError("No matching artifact registration") from exc
        if registration is None:
            raise ValueError("No matching artifact registration")
        item = {**registration, "path": path}
        removed = remove_checked_path(
            path, info, uid=os.geteuid(), dry_run=False,
            in_use=lambda: not _safe_to_remove(path, item, check_age=False) or busy(path),
            on_isolated=lambda isolated: _verify_isolated(isolated, item, 0.0, check_age=False),
        )
        return {"id": name, "path": path, "removed": removed, "deferred": not removed}


def clean_artifacts(home: str, *, dry_run: bool, busy: Callable[[str], bool]) -> dict:
    """Recheck each due registration under the same lock used by keep_artifact."""
    now = time.time()
    report = {"selected": 0, "deferred": 0, "failures": []}
    try:
        with _pool(home) as pool:
            if pool is None:
                return report
            for item, info in _registered(*pool):
                if now < max(item["eligible_after"], info.st_mtime + item["keep_days"] * _DAY):
                    continue
                try:
                    selected = remove_checked_path(
                        item["path"], info, uid=os.geteuid(), dry_run=dry_run,
                        in_use=lambda: not _eligible(item["path"], item, now) or busy(item["path"]),
                        on_isolated=lambda path: _verify_isolated(path, item, now),
                    )
                    report["selected" if selected else "deferred"] += 1
                except OSError as exc:
                    location = getattr(exc, "recovery_path", item["path"])
                    report["failures"].append(f"{location}: {exc}")
    except (BlockingIOError, ValueError):
        # A concurrent registration or an unsupported cache layout (including
        # linked or remote caches) must not break unrelated maintenance.
        report["deferred"] += 1
    except (OSError, IndexError) as exc:
        report["failures"].append(f"Disposable artifact inventory: {exc}")
    return report
