"""Retention for completed first-party browser-test runs."""

from __future__ import annotations

from collections.abc import Callable
import fcntl
import os
from pathlib import Path
import re
import stat
import time

from lib.agent.storage_inventory import _local, _mounts, _scan
from lib.atomic_io import read_regular_file, write_bytes_atomic
from lib.cleanup_paths import process_uses_path, remove_checked_path
from lib.setup_directories import directory_fd

BROWSER_TEST_RUNS = ".local/state/basaltwater/browser-tests"
RUN_RETENTION_DAYS = 14
_RUNS_ALWAYS_KEPT = 10
_RUN_NAME = re.compile(r"run-[a-z0-9_]{8}")
_COMPLETION_FILE = ".basaltwater-complete"


def _marker_content(name: str, info: os.stat_result) -> bytes:
    return f"1:{name}:{info.st_ino}\n".encode("ascii")


def mark_complete(run: Path) -> None:
    """Record that the runner has finished writing results and stopped its fixture."""
    write_bytes_atomic(str(run / _COMPLETION_FILE), _marker_content(run.name, run.stat()))


def _completed_at(path: str, name: str, expected: os.stat_result) -> float | None:
    with directory_fd(path) as fd:
        if not os.path.samestat(os.fstat(fd), expected):
            return None
        marker = os.stat(_COMPLETION_FILE, dir_fd=fd, follow_symlinks=False)
        content = _marker_content(name, expected)
        if (not stat.S_ISREG(marker.st_mode) or marker.st_uid != expected.st_uid
                or marker.st_nlink != 1 or marker.st_size != len(content)):
            return None
        if read_regular_file(_COMPLETION_FILE, max_bytes=len(content), dir_fd=fd) == content:
            return marker.st_mtime
    return None


def _safe_to_remove(path: str, name: str, expected: os.stat_result, cutoff: float, now: float) -> bool:
    mounts = _mounts()
    if any(mount == path or mount.startswith(path + "/") for mount in mounts):
        return False
    completed = _completed_at(path, name, expected)
    if completed is None or completed >= cutoff:
        return False
    inventory = _scan(path, mounts, {"entries": 25000, "deadline": time.monotonic() + 2},
                      entry_limit=25000, now=now)
    return (inventory["status"] == "measured" and not inventory["issues"]
            and inventory["owner_uid"] == expected.st_uid and not inventory["other_owner_entries"]
            and not inventory["hardlinked_files"] and (inventory["newest_file_mtime"] or 0) < cutoff)


def clean_browser_test_runs(home: Path, *, dry_run: bool, now: float | None = None,
                            busy: Callable[[str], bool] | None = None) -> dict:
    """Keep recent and newest completed runs. Defer on incomplete evidence."""
    now = time.time() if now is None else now
    cutoff = now - RUN_RETENTION_DAYS * 86400
    root = str(home / BROWSER_TEST_RUNS)
    uid = os.geteuid()
    report = {"selected": 0, "deferred": 0, "failures": []}
    try:
        with directory_fd(root) as fd:
            metadata = os.fstat(fd)
            mounts = _mounts()
            if (metadata.st_uid != uid or stat.S_IMODE(metadata.st_mode) != 0o700
                    or not _local(root, mounts) or root in mounts):
                raise ValueError("Expected private browser-test storage on a local filesystem")
            # Only cleaners need the lock. The runner publishes its marker after
            # the last output write, so a concurrent run can only add newer evidence.
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            runs = []
            with os.scandir(fd) as entries:
                for index, entry in enumerate(entries):
                    if index >= 1024:
                        raise ValueError("Browser-test run inventory exceeds limit")
                    if not _RUN_NAME.fullmatch(entry.name):
                        continue
                    path = os.path.join(root, entry.name)
                    if path in mounts or os.path.join(path, _COMPLETION_FILE) in mounts:
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                        if info.st_uid != uid or not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077:
                            continue
                        completed = _completed_at(path, entry.name, info)
                    except FileNotFoundError:
                        continue
                    if completed is not None:
                        runs.append((completed, entry.name, info))

            expired = [run for run in sorted(runs, reverse=True)[_RUNS_ALWAYS_KEPT:] if run[0] < cutoff]
            for _, name, info in reversed(expired[-8:]):
                path = os.path.join(root, name)

                def protected() -> bool:
                    return (not _safe_to_remove(path, name, info, cutoff, now)
                            or (busy(path) if busy else process_uses_path(path, include_open_files=True)))

                def verify_isolated(isolated: str) -> None:
                    try:
                        if _safe_to_remove(isolated, name, info, cutoff, now):
                            return
                    except (OSError, ValueError, IndexError):
                        pass
                    raise OSError("Browser-test evidence changed during cleanup")

                try:
                    selected = remove_checked_path(path, info, uid=uid, in_use=protected,
                                                   dry_run=dry_run, on_isolated=verify_isolated)
                    report["selected" if selected else "deferred"] += 1
                except FileNotFoundError:
                    continue
                except (OSError, ValueError) as exc:
                    report["failures"].append(f"{getattr(exc, 'recovery_path', path)}: {exc}")
    except FileNotFoundError:
        pass
    except BlockingIOError:
        report["deferred"] += 1
    except (OSError, ValueError, IndexError) as exc:
        report["failures"].append(f"Browser-test run inventory: {exc}")
    return report
