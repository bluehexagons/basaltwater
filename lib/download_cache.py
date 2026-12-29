"""Daily retention and read-only previews for superseded tool downloads."""

from __future__ import annotations

from contextlib import nullcontext
import os
from pathlib import Path
import re
import stat
import time

from lib.agent.storage_inventory import _local, _mounts
from lib.cleanup_paths import CleanupPathError, process_uses_path, remove_checked_path
from lib.cleanup_process_observer import CacheName, observed_cache_in_use
from lib.node_runtime_ownership import runtime_lock
from lib.playwright_cache import browser_inventory, browser_lock, browser_size
from lib.setup_directories import directory_fd


_RETENTION = 14 * 86400
_NODE = re.compile(r"node-v([0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5})-linux-(x64|arm64)")
_LIMIT = 8


def _busy(path: Path, *, observed: bool | None) -> str | None:
    """Check argv per revision so an idle current MCP does not pin all browsers."""
    incomplete = False

    def denied() -> None:
        nonlocal incomplete
        incomplete = True

    if process_uses_path(str(path), include_open_files=True, on_incomplete=denied):
        return "active"
    if observed:
        return "active"
    if observed is None and incomplete:
        return "process_coverage"
    return None


def _node_archives(home: Path, root: Path) -> dict[str, str]:
    """Keep two recent downloads per major and architecture, plus installed versions."""
    groups: dict[tuple[int, str], list[tuple[tuple[int, ...], str]]] = {}
    with directory_fd(str(root)) as fd, os.scandir(fd) as entries:
        for index, entry in enumerate(entries):
            if index >= 256:
                raise ValueError("inventory_limit")
            match = _NODE.fullmatch(entry.name)
            if not match or not entry.is_dir(follow_symlinks=False):
                continue
            path = root / entry.name
            archive = entry.name + ".tar.xz"
            with directory_fd(str(path)) as parent, os.scandir(parent) as contents:
                first = next(contents, None)
                if not first or first.name != archive or next(contents, None) is not None:
                    continue
                info = first.stat(follow_symlinks=False)
                if not _owned(info, directory=False) or not _owned(os.fstat(parent), directory=True):
                    continue
                file = os.open(archive, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                try:
                    if not os.path.samestat(info, os.fstat(file)) or os.read(file, 6) != b"\xfd7zXZ\0":
                        continue
                finally:
                    os.close(file)
            version = tuple(map(int, match[1].split(".")))
            groups.setdefault((version[0], match[2]), []).append((version, entry.name))
    result = {}
    for versions in groups.values():
        for index, (_, name) in enumerate(sorted(versions, reverse=True)):
            installed = home / ".nvm/versions/node" / name.split("-")[1]
            try:
                installed.lstat()
            except FileNotFoundError:
                result[name] = "recent_version" if index < 2 else "superseded"
            else:
                result[name] = "installed"
    return result


def _owned(info: os.stat_result, *, directory: bool) -> bool:
    kind = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    return kind and info.st_uid == os.geteuid() and not info.st_mode & 0o002


def _local_cache(root: Path, mounts: dict) -> None:
    # The cache itself may be a mount: --storage-use supplies it from a data disk.
    if not _local(str(root), mounts) or any(m.startswith(str(root) + "/") for m in mounts):
        raise ValueError("unsafe_mount")
    with directory_fd(str(root)) as fd:
        if not _owned(os.fstat(fd), directory=True):
            raise ValueError("unsafe_cache")


def _verify_browser(path: str, name: str, cutoff: float, allocated: int) -> None:
    try:
        if browser_size(Path(path), name, _mounts(), cutoff) == allocated:
            return
    except (OSError, ValueError, IndexError):
        pass
    raise OSError("Isolated Playwright download changed during cleanup")


def _record_error(result: dict, exc: Exception, *, disposing: bool) -> None:
    """Unreadable manifests or locks are not evidence that a download is obsolete."""
    if isinstance(exc, CleanupPathError):
        result.update(status="failed", issue="disposal_failed", recovery_path=exc.recovery_path)
        return
    reason = str(exc) if type(exc) is ValueError and re.fullmatch("[a-z_]{1,48}", str(exc)) else "inventory_unavailable"
    if reason == "retention_disabled":
        result.update(status="disabled")
    elif reason == "offline_mode":
        result.update(status="disabled", issue=reason)
    elif disposing and isinstance(exc, OSError):
        result.update(status="failed", issue="disposal_failed")
    else:
        result.update(status="deferred", issue=reason)


def _reconcile(home: Path, cache: CacheName, *, apply: bool) -> dict:
    browser = cache == "ms-playwright"
    root = home / (".cache/ms-playwright" if browser else ".nvm/.cache/bin")
    result = {"cache": cache, "status": "applied" if apply else "preview", "items": [],
              "candidate_bytes": 0, "removed_bytes": 0}
    cutoff = time.time() - _RETENTION
    disposing = False
    try:
        mounts = _mounts()
        try:
            _local_cache(root, mounts)
        except FileNotFoundError:
            return {**result, "status": "absent"}
        guard = nullcontext() if browser else runtime_lock(home / ".nvm", create=False)
        with guard:
            inventory = browser_inventory(home, root, mounts) if browser else _node_archives(home, root)
            candidates = []
            for name, reason in sorted(inventory.items()):
                item = {"name": name, "reason": reason}
                result["items"].append(item)
                if reason != "superseded":
                    continue
                path = root / name
                if not browser:
                    path = path / (name + ".tar.xz")
                info = path.lstat()
                if not _owned(info, directory=browser):
                    item["reason"] = "unsafe_entry"
                    continue
                if info.st_mtime > cutoff:
                    item["reason"] = "recent"
                    continue
                size = browser_size(path, name, mounts, cutoff) if browser else info.st_blocks * 512
                if size is None:
                    item["reason"] = "unverified_payload"
                    continue
                item["allocated_bytes"] = size
                result["candidate_bytes"] += size
                candidates.append((item, path, info, size))

            for index, (item, path, info, size) in enumerate(candidates):
                if index >= _LIMIT:
                    item["reason"] = "batch_limit"
                    continue
                # Query the observer before opening the parent for isolation.
                # Our own NVM directory descriptor would pin the entire cache.
                observed = observed_cache_in_use(cache)
                busy = _busy(path, observed=observed)
                if busy or not apply:
                    item["reason"] = busy or "eligible"
                    continue
                name = item["name"]
                mounts = _mounts()
                _local_cache(root, mounts)
                if browser and browser_inventory(home, root, mounts).get(name) != "superseded":
                    item["reason"] = "changed"
                    continue
                # Do the expensive project scan before acquiring Playwright's
                # installer lock. Re-read the live registry inside the lock.
                with browser_lock(root) if browser else nullcontext() as lock_valid:
                    def changed() -> bool:
                        latest = _mounts()
                        _local_cache(root, latest)
                        if browser:
                            if (browser_inventory(home, root, latest, locked=True).get(name) != "superseded"
                                    or browser_size(path, name, latest, cutoff) != size):
                                return True
                        elif _node_archives(home, root).get(name) != "superseded":
                            return True
                        try:
                            activity = observed_cache_in_use(cache) if browser else observed
                        except OSError:
                            return True
                        return (_busy(path, observed=activity) is not None
                                or (browser and not lock_valid()))

                    disposing = True
                    removed = remove_checked_path(
                        str(path), info, uid=os.geteuid(), in_use=changed,
                        on_isolated=(lambda isolated: _verify_browser(isolated, name, cutoff, size)) if browser else None,
                    )
                    item["reason"] = "removed" if removed else "changed"
                    if removed:
                        result["removed_bytes"] += size
                disposing = False
    except (OSError, ValueError, IndexError, RuntimeError) as exc:
        _record_error(result, exc, disposing=disposing)
    return result


def download_caches(home: str, *, apply: bool = False) -> list[dict]:
    """Inspect only the caller's standard cache paths. Apply is reserved for maintenance."""
    return [_reconcile(Path(home), name, apply=apply) for name in ("ms-playwright", "nvm-downloads")]
