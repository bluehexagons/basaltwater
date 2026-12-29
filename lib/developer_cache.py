"""Daily retention and read-only previews for npx, Node and Yarn caches."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import time

from lib.agent.probe import run_probe
from lib.agent.storage_inventory import _local, _mounts, _scan
from lib.agent.task_storage import NODE_PROCESS_NAMES, _npm_activity
from lib.atomic_io import parse_json, read_regular_file
from lib.cleanup_paths import process_uses_path, remove_checked_path
from lib.cleanup_process_observer import observed_cache_in_use, observed_executables
from lib.download_cache import _busy, _local_cache, _record_error
from lib.maintenance_defaults import (
    NPM_NPX_CACHE_MAX_BYTES,
    STALE_NODE_COMPILE_CACHE_LATEST_MAX_AGE_DAYS,
    STALE_NODE_COMPILE_CACHE_MAX_AGE_DAYS,
    STALE_NPX_CACHE_MAX_AGE_DAYS,
    USER_CACHE_PRESSURE_MIN_BYTES,
    USER_CACHE_PRESSURE_MIN_IDLE_DAYS,
    user_cache_free_target,
)
from lib.playwright_cache import _names


_DAY = 86400
_NPX_ENTRY = re.compile(r"[0-9a-f]{16}")
_NODE_VERSION = re.compile(r"v([0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5})")
# Node names these VERSION-ARCH-V8TAG-UID.
_COMPILE_CACHE = re.compile(_NODE_VERSION.pattern + r"-[a-z0-9]{2,10}-[0-9a-f]{1,8}-[0-9]{1,10}")
_COMPILE_CACHE_TEMPORARY = ("/tmp", "/var/tmp")
_SYSTEM_NODES = ("/usr/bin/node", "/usr/local/bin/node")
_YARN_ARCHIVE = re.compile(r".+-([0-9a-f]{10})-[0-9a-z]+\.zip")
_YARN_RESOLUTION = re.compile(r'^  resolution: "(.+)"$', re.MULTILINE)
_YARN_LOCATOR = re.compile(r"(?:@([^/]+)/)?([^@/]+)@(.+)")
_YARN_OFFLINE = re.compile(
    r"""^(?:enableOfflineMode:\s*["']?true|enableNetwork:\s*["']?false)\b""", re.MULTILINE)
_YARN_PROJECTS = (".t3/worktrees", ".local/share/basaltwater/worktrees", ".codex/worktrees")
_YARN_SCAN_ENTRIES = 1_000_000
_YARN_SCAN_SECONDS = 20
_YARN_ACTIVITY_SECONDS = 5


@dataclass(frozen=True)
class _Entry:
    """One owned cache directory, with the last time anything in it was used."""

    path: Path
    info: os.stat_result
    used: float
    size: int

    def idle(self, days: float) -> bool:
        return self.used < time.time() - days * _DAY


def _result(cache: str, apply: bool) -> dict:
    return {"cache": cache, "status": "applied" if apply else "preview", "items": [],
            "candidate_bytes": 0, "removed_bytes": 0}


def _low_space(path: Path) -> bool:
    usage = shutil.disk_usage(path)
    return usage.free < user_cache_free_target(usage.total)


def _measure(path: Path, item: dict, mounts: dict) -> _Entry | None:
    """Return the entry, or note why it cannot be judged."""
    info = path.lstat()
    if info.st_uid != os.geteuid():
        item["reason"] = "other_owner"
        return None
    if not stat.S_ISDIR(info.st_mode):
        item["reason"] = "unverified_entry"
        return None
    used = info.st_mtime

    def on_file(name: str, file: os.stat_result) -> None:
        nonlocal used
        # Starting a tool reads its files, and relatime records that once a day.
        # Playwright retention reads browsers.json itself, so that is not use.
        used = max(used, file.st_mtime, 0 if name == "browsers.json" else file.st_atime)

    report = _scan(str(path), mounts, {"entries": 250000, "deadline": time.monotonic() + 10},
                   entry_limit=250000, now=time.time(), on_file=on_file)
    if (report["status"] != "measured" or set(report["issues"]) - {"symlinks_skipped"}
            or report["other_owner_entries"]):
        item["reason"] = "unverified_entry"
        return None
    return _Entry(path, info, used, report["allocated_bytes"])


def _remove(result: dict, item: dict, entry: _Entry, *, apply: bool,
            busy: Callable[[], str | None]) -> bool:
    """Preview or remove one entry selected by its policy, and record what happened."""
    item["allocated_bytes"] = entry.size
    result["candidate_bytes"] += entry.size
    reason = busy()
    if reason or not apply:
        item["reason"] = reason or "eligible"
        return False
    try:
        removed = remove_checked_path(str(entry.path), entry.info, uid=os.geteuid(),
                                      in_use=lambda: busy() is not None)
    except FileNotFoundError:
        removed = False
    except (OSError, ValueError) as exc:
        item["reason"] = "failed"
        _record_error(result, exc, disposing=True)
        return False
    item["reason"] = "removed" if removed else "changed"
    result["removed_bytes"] += entry.size if removed else 0
    return removed


def _npx_packages(path: Path) -> list[str]:
    """Name an entry's packages without marking its files as used."""
    try:
        descriptor = os.open(path / "package.json",
                             os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOATIME)
        with os.fdopen(descriptor, "rb") as stream:
            data = parse_json(stream.read(65537))
        packages = data["_npx"]["packages"]
        return [name[:200] for name in packages[:8] if isinstance(name, str)]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def npx_cache(home: Path, *, root: Path | None = None, apply: bool = False) -> dict:
    """Check each npx entry separately, so one running tool does not keep the others."""
    result = _result("npx", apply)
    default = home / ".npm/_npx"
    root = default if root is None else root

    def busy(entry: _Entry, *, expired: bool) -> str | None:
        incomplete = False

        def denied() -> None:
            nonlocal incomplete
            incomplete = True

        if process_uses_path(str(entry.path), include_open_files=True, on_incomplete=denied):
            return "active"
        # Arguments stay readable when a process hides its open files, and they
        # name the entry a tool runs from. That is enough after a month unused.
        if expired or not incomplete:
            return None
        observed = observed_cache_in_use("npx") if root == default else None
        return None if observed is False else "process_coverage"

    try:
        mounts = _mounts()
        try:
            _local_cache(root, mounts)
        except FileNotFoundError:
            return {**result, "status": "absent"}
        entries = []
        for name in sorted(_names(root)):
            if not _NPX_ENTRY.fullmatch(name):
                continue
            item = {"name": name, "packages": _npx_packages(root / name)}
            result["items"].append(item)
            if entry := _measure(root / name, item, mounts):
                entries.append((entry, item))
        retained = sum(entry.size for entry, _ in entries)
        for entry, item in sorted(entries, key=lambda row: row[0].used):
            item["idle_days"] = max(0, int((time.time() - entry.used) / _DAY))
            expired = entry.idle(STALE_NPX_CACHE_MAX_AGE_DAYS)
            if expired:
                item["policy"] = "expired"
            elif not entry.idle(USER_CACHE_PRESSURE_MIN_IDLE_DAYS):
                item["reason"] = "recent"
                continue
            elif retained > NPM_NPX_CACHE_MAX_BYTES:
                item["policy"] = "size_limit"
            elif retained >= USER_CACHE_PRESSURE_MIN_BYTES and _low_space(root):
                item["policy"] = "low_space"
            else:
                item["reason"] = "recent"
                continue
            removed = _remove(result, item, entry, apply=apply,
                              busy=lambda: busy(entry, expired=expired))
            if removed or item["reason"] == "eligible":
                retained -= entry.size
    except (OSError, ValueError, IndexError) as exc:
        _record_error(result, exc, disposing=False)
    return result


def _account_executables() -> Iterator[str]:
    """List this account's executables. Fail if a Node process hides its own."""
    with os.scandir("/proc") as entries:
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                if entry.stat(follow_symlinks=False).st_uid != os.getuid():
                    continue
                try:
                    yield os.readlink(entry.path + "/exe")
                except PermissionError:
                    with open(entry.path + "/comm", "rb") as stream:
                        if stream.read(65).strip() in NODE_PROCESS_NAMES:
                            raise ValueError("process_coverage") from None
            except (FileNotFoundError, ProcessLookupError):
                continue


def _command_version(command: str) -> str | None:
    result = run_probe([command, "--version"], cwd="/", env={"PATH": os.defpath, "LC_ALL": "C"},
                       timeout=10, max_bytes=4096)
    match = None if result.issue is not None else _NODE_VERSION.fullmatch(result.output.strip())
    return match[1] if match else None


def _node_versions(home: Path) -> set[str]:
    """Return installed and running Node versions. Fail when one cannot be identified."""
    installed = home / ".nvm/versions/node"
    try:
        versions = {match[1] for name in _names(installed) if (match := _NODE_VERSION.fullmatch(name))}
    except FileNotFoundError:
        versions = set()
    commands = {path for path in (*_SYSTEM_NODES, str(home / ".local/bin/node")) if os.path.exists(path)}
    observed = observed_executables(os.getuid())
    for path in _account_executables() if observed is None else observed:
        if os.path.basename(path.removesuffix(" (deleted)")) in ("node", "nodejs"):
            commands.add(path)
    managed = re.compile(re.escape(str(installed)) + "/" + _NODE_VERSION.pattern + r"/bin/node(?: \(deleted\))?")
    for path in sorted(commands):
        if match := managed.fullmatch(path):
            versions.add(match[1])
            continue
        version = None if path.endswith(" (deleted)") else _command_version(path)
        if version is None:
            raise ValueError("node_version_unknown")
        versions.add(version)
    return versions


def _compile_cache_roots(home: Path) -> Iterator[Path]:
    """Yield Node's default directories and per-program ones under ~/.cache."""
    for parent in _COMPILE_CACHE_TEMPORARY:
        yield Path(parent) / "node-compile-cache"
    cache = home / ".cache"
    yield cache / "node-compile-cache"
    try:
        names = _names(cache, limit=1024)
    except FileNotFoundError:
        return
    for name in sorted(names):
        for child in ("compile-cache", "node-compile-cache"):
            if (cache / name).is_dir() and not (cache / name).is_symlink():
                yield cache / name / child


def node_compile_caches(home: Path, *, apply: bool = False) -> dict:
    """Retire compile caches of Node versions that are no longer installed or running."""
    result = _result("node-compile-cache", apply)
    try:
        mounts = _mounts()
        found = []
        for root in _compile_cache_roots(home):
            if not os.path.lexists(root):
                continue
            try:
                _local_cache(root, mounts)
                names = sorted(name for name in _names(root) if _COMPILE_CACHE.fullmatch(name))
            except (OSError, ValueError):
                result["items"].append({"path": str(root), "reason": "unverified_entry"})
                continue
            entries = []
            for name in names:
                item = {"path": str(root / name)}
                result["items"].append(item)
                if entry := _measure(root / name, item, mounts):
                    entries.append((entry, item))
            latest = max((entry.used for entry, _ in entries), default=0)
            found.extend((entry, item, entry.used == latest) for entry, item in entries)
        if not result["items"]:
            return {**result, "status": "absent"}
        versions = _node_versions(home) if found else set()
        for entry, item, latest in found:
            version = _COMPILE_CACHE.fullmatch(entry.path.name)[1]
            days = STALE_NODE_COMPILE_CACHE_LATEST_MAX_AGE_DAYS if latest else STALE_NODE_COMPILE_CACHE_MAX_AGE_DAYS
            if version in versions:
                item["reason"] = "installed"
            elif not entry.idle(days):
                item["reason"] = "latest" if latest else "recent"
            else:
                item["policy"] = "obsolete"
                _remove(result, item, entry, apply=apply, busy=lambda: (
                    "active" if version in _node_versions(home)
                    or process_uses_path(str(entry.path)) else None))
    except (OSError, ValueError, IndexError) as exc:
        _record_error(result, exc, disposing=False)
    return result


def _yarn_archive_key(resolution: str) -> str:
    """Return the hash Yarn puts in the archive name for one resolved package."""
    match = _YARN_LOCATOR.fullmatch(resolution)
    if match is None:
        raise ValueError("unreadable_lockfile")

    def digest(*parts: str) -> str:
        return hashlib.sha512("".join(parts).encode()).hexdigest()

    return digest(digest(match[1] or "", match[2]), match[3])[:10]


def _yarn_projects(home: Path, mounts: dict) -> set[str]:
    """Return the archives that lockfiles below home need. Fail on incomplete evidence."""
    deadline = time.monotonic() + _YARN_SCAN_SECONDS
    remaining = _YARN_SCAN_ENTRIES
    needed: set[str] = set()
    pending = [home, *(home / name for name in _YARN_PROJECTS)]
    while pending:
        directory = pending.pop()
        try:
            entries = os.scandir(directory)
        except FileNotFoundError:
            continue
        except PermissionError as exc:
            if directory.lstat().st_uid == os.geteuid():
                raise ValueError("project_unreadable") from exc
            continue  # Another account's directory, such as a container volume.
        with entries:
            for entry in entries:
                remaining -= 1
                if remaining < 0 or time.monotonic() > deadline:
                    raise ValueError("project_scan_limit")
                if entry.name == ".yarnrc.yml" and entry.is_file(follow_symlinks=False):
                    settings = read_regular_file(entry.path, max_bytes=1024 * 1024)
                    if _YARN_OFFLINE.search(settings.decode("utf-8", errors="replace")):
                        raise ValueError("offline_mode")
                elif entry.name == "yarn.lock" and entry.is_file(follow_symlinks=False):
                    lock = read_regular_file(entry.path, max_bytes=64 * 1024 * 1024).decode()
                    needed.update(_yarn_archive_key(name) for name in _YARN_RESOLUTION.findall(lock))
                elif entry.is_dir(follow_symlinks=False):
                    if entry.name in ("node_modules", ".git") or directory == home and entry.name.startswith("."):
                        continue
                    if entry.path in mounts and not _local(entry.path, mounts):
                        raise ValueError("nonlocal_project")
                    pending.append(Path(entry.path))
    return needed


def _yarn_archives(cache: Path) -> dict[str, tuple[os.stat_result, str]]:
    """Return owned archives and their keys, leaving unfamiliar files out."""
    archives = {}
    with os.scandir(cache) as entries:
        for index, entry in enumerate(entries):
            if index >= 200000:
                raise ValueError("inventory_limit")
            match = _YARN_ARCHIVE.fullmatch(entry.name)
            if match and entry.is_file(follow_symlinks=False):
                info = entry.stat(follow_symlinks=False)
                if info.st_uid == os.geteuid() and info.st_nlink == 1:
                    archives[entry.name] = info, match[1]
    return archives


def yarn_caches(home: Path, *, apply: bool = False) -> list[dict]:
    """Evict Yarn 2+ metadata, then archives no lockfile needs, only while space is low."""
    metadata, archives = _result("yarn-metadata", apply), _result("yarn-archives", apply)
    results = [metadata, archives]
    root = home / ".yarn/berry"
    checked = 0.0
    activity: str | None = None

    def busy() -> str | None:
        # Checking every process for each of several thousand archives is too slow.
        nonlocal checked, activity
        if not checked or time.monotonic() - checked > _YARN_ACTIVITY_SECONDS:
            activity = ("active" if _npm_activity((b"yarn",))
                        else _busy(root, observed=observed_cache_in_use("yarn")))
            checked = time.monotonic()
        return activity

    try:
        mounts = _mounts()
        try:
            _local_cache(root, mounts)
        except FileNotFoundError:
            return [{**result, "status": "absent"} for result in results]
        if os.path.lexists(root / ".basaltwater-keep"):
            raise ValueError("retention_disabled")
        low = _low_space(root)
        if apply and not low:
            for result in results:
                result["items"].append({"name": result["cache"], "reason": "space_available"})
            return results
        needed = _yarn_projects(home, mounts)
        if os.path.lexists(root / "metadata"):
            item = {"name": "metadata"}
            metadata["items"].append(item)
            entry = _measure(root / "metadata", item, mounts)
            if entry and (not low or entry.size < USER_CACHE_PRESSURE_MIN_BYTES):
                item.update(reason="small" if low else "space_available", allocated_bytes=entry.size)
            elif entry:
                item["policy"] = "low_space"
                _remove(metadata, item, entry, apply=apply, busy=busy)
    except (OSError, ValueError, IndexError) as exc:
        for result in results:
            _record_error(result, exc, disposing=False)
        return results
    try:
        _evict_yarn_archives(archives, root / "cache", needed, apply=apply, low=low, busy=busy)
    except FileNotFoundError:
        archives["status"] = "absent"
    except (OSError, ValueError) as exc:
        _record_error(archives, exc, disposing=False)
    return results


def _evict_yarn_archives(result: dict, cache: Path, needed: set[str], *, apply: bool, low: bool,
                         busy: Callable[[], str | None]) -> None:
    """Remove the archives unused for longest until enough space is free."""
    groups: dict[str, dict] = {}

    def record(reason: str, size: int) -> None:
        item = groups.setdefault(reason, {"name": "archives", "reason": reason, "count": 0, "allocated_bytes": 0})
        item["count"] += 1
        item["allocated_bytes"] += size

    result["items"] = items = []
    recent = time.time() - USER_CACHE_PRESSURE_MIN_IDLE_DAYS * _DAY
    unused = []
    archives = _yarn_archives(cache)
    small = sum(info.st_blocks * 512 for info, _ in archives.values()) < USER_CACHE_PRESSURE_MIN_BYTES
    for name, (info, key) in archives.items():
        used, size = max(info.st_mtime, info.st_atime), info.st_blocks * 512
        if key in needed:
            record("project", size)
        elif used > recent:
            record("recent", size)
        elif small or not low:
            record("small" if low else "space_available", size)
        else:
            unused.append((used, name, info, size))
    try:
        for _, name, info, size in sorted(unused, key=lambda row: row[:2]):
            result["candidate_bytes"] += size
            if reason := busy():
                record(reason, size)
            elif not apply:
                record("eligible", size)
            elif not _low_space(cache):
                record("space_available", size)
            # Checked above: here our own handle on the cache would count as use.
            elif remove_checked_path(str(cache / name), info, uid=os.geteuid(), in_use=lambda: False):
                record("removed", size)
                result["removed_bytes"] += size
    except OSError as exc:
        _record_error(result, exc, disposing=True)
    finally:
        items.extend(groups.values())


def developer_caches(home: str, *, apply: bool = False) -> list[dict]:
    """Inspect only the caller's own caches. Apply is reserved for maintenance."""
    path = Path(home)
    return [npx_cache(path, apply=apply), node_compile_caches(path, apply=apply),
            *yarn_caches(path, apply=apply)]
