"""Lifespans for existing directories: remove after a date or a reviewed condition."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
import errno
import fcntl
import os
import secrets
import stat
import subprocess
import time

from lib.agent.project_cleanup import _overlap, _sensitive, _text
from lib.agent.storage_inventory import _ROOTS, _local, _mounts, _scan
from lib.atomic_io import read_json_file, write_json_atomic
from lib.cleanup_paths import remove_checked_path
from lib.setup_directories import directory_fd
from lib.validation import validate_filesystem_path


STATE = ".local/state/basaltwater"
_FILE = "lifespans.json"
_MARKER = "user.basaltwater.lifespan"
_DAY = 86400
_MAX_DAYS = 3650
_MAX_ENTRIES = 256
_MAX_BYTES = 1024 * 1024
_SCAN_ENTRIES = 250_000
_SCAN_SECONDS = 20
_GIT_SECONDS = 30
# T3 keeps user projects and worktrees beside its own state. Each entry gives
# the number of leading components that belong to T3.
_T3_CONTENT = {(".t3", "projects"): 2, (".t3", "scratch"): 2, (".t3", "worktrees"): 3}
_OWNED = (
    ".bun", ".cargo", ".claude", ".config", ".gemini", ".local/bin", ".local/share/claude", ".local/share/keyrings",
    ".mozilla", ".opencode", ".password-store", ".pki", ".cache/basaltwater-artifacts",
    *(f"{STATE}/{name}" for name in (
        "agent-backups", "desktop-control", "installers", "locks", "notification-delivery",
        "project-memory", "prompt-tasks", "reservations")),
)


class _Blocked(Exception):
    """The directory is due, but removing it now could lose work."""


@contextmanager
def _registry(home: str, *, create: bool = False, write: bool = False) -> Iterator[list[dict]]:
    """Yield the saved entries and keep other writers out until the block ends."""
    root = os.path.join(home, STATE)
    try:
        with directory_fd(root, create=create, mode=0o700) as folder:
            info = os.fstat(folder)
            # A private home protects directories created with a group umask.
            unsafe_writes = 0o022 if os.stat(home).st_mode & 0o077 else 0o002
            if info.st_uid != os.geteuid() or info.st_mode & unsafe_writes:
                raise ValueError("Lifespans require a state directory only this account can change")
            if not write:
                yield _load(root)
                return
            lock = os.open("lifespans.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=folder)
            try:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise BlockingIOError("Another lifespan change is running. Try again shortly") from exc
                yield _load(root)
            finally:
                os.close(lock)
    except FileNotFoundError:
        if create or os.path.lexists(root):
            raise
        yield []


def _load(root: str) -> list[dict]:
    try:
        value = read_json_file(os.path.join(root, _FILE), max_bytes=_MAX_BYTES)
    except FileNotFoundError:
        return []
    entries = value.get("entries") if isinstance(value, dict) and value.get("version") == 1 else None
    if not isinstance(entries, list) or len(entries) > _MAX_ENTRIES:
        raise ValueError("The saved lifespans are not readable")
    for entry in entries:
        if (not isinstance(entry, dict) or not isinstance(entry.get("path"), str) or not isinstance(entry.get("id"), str)
                or type(entry.get("inode")) is not int or type(entry.get("set_at")) is not int
                or sum(entry.get(kind) is not None for kind in ("days", "until", "when")) != 1
                or type(entry.get("days")) not in (int, type(None)) or type(entry.get("met_at")) not in (int, type(None))):
            raise ValueError("The saved lifespans are not readable")
        if entry.get("until") is not None:
            date.fromisoformat(entry["until"])
    return entries


def _save(home: str, entries: list[dict]) -> None:
    write_json_atomic(os.path.join(home, STATE, _FILE), {"version": 1, "entries": entries}, max_bytes=_MAX_BYTES)


def _check_path(home: str, path: str) -> os.stat_result:
    """Accept one ordinary directory of the account, never a shared or managed root."""
    validate_filesystem_path(path)
    if not os.path.isabs(path) or os.path.normpath(path) != path:
        raise ValueError("Give the directory's absolute path")
    relative = os.path.relpath(path, home)
    parts = tuple(relative.split(os.sep))
    if parts[0] in (".", ".."):
        raise ValueError("Lifespans cover directories inside the account's home")
    managed = _T3_CONTENT.get(parts[:2], 0)
    if (managed >= len(parts) or _sensitive("/".join(parts[managed:]))
            or len(parts) == 1 and relative.startswith(".")
            or any(relative == owned or relative.startswith(owned + "/") for owned in _OWNED)
            or any(root == relative or root.startswith(relative + "/")
                   for root in (*_OWNED, *(root for root, _category, _retention in _ROOTS)))):
        raise ValueError("That directory holds credentials, tool state or other projects. Choose a directory inside it, or use its own cleanup command")
    with directory_fd(path) as folder:
        info = os.fstat(folder)
    mounts = _mounts()
    if info.st_uid != os.geteuid() or path in mounts or not _local(path, mounts):
        raise ValueError("Lifespans need a local directory owned by this account")
    return info


def _mark(path: str, name: str | None) -> None:
    with directory_fd(path) as folder:
        if name is not None:
            os.setxattr(folder, _MARKER, name.encode("ascii"))
            return
        try:
            os.removexattr(folder, _MARKER)
        except OSError as exc:
            if exc.errno != errno.ENODATA:
                raise


def _is_same(entry: dict) -> bool:
    """A directory recreated or copied to this path does not inherit the rule."""
    try:
        with directory_fd(entry["path"]) as folder:
            return (os.fstat(folder).st_ino == entry["inode"]
                    and os.getxattr(folder, _MARKER) == entry["id"].encode("ascii"))
    except ValueError:
        return False
    except OSError as exc:
        if exc.errno == errno.ENODATA:
            return False
        raise


def _eligible_after(entry: dict) -> int | None:
    if entry.get("days") is not None:
        return entry["set_at"] + entry["days"] * _DAY
    if entry.get("until") is not None:
        end = datetime.combine(date.fromisoformat(entry["until"]) + timedelta(days=1), datetime.min.time())
        return int(end.timestamp())
    return entry["met_at"] + _DAY if entry.get("met_at") is not None else None


def _status(entry: dict, now: float) -> str:
    if not os.path.lexists(entry["path"]):
        return "missing"
    if not _is_same(entry):
        return "replaced"
    eligible = _eligible_after(entry)
    if eligible is None:
        return "review"
    return "due" if eligible <= now else "waiting"


def _view(entry: dict, now: float) -> dict:
    shown = {key: entry[key] for key in ("path", "days", "until", "when", "note", "set_at", "met_at", "evidence")
             if entry.get(key) is not None}
    return {**shown, "status": _status(entry, now), "eligible_after": _eligible_after(entry)}


def set_lifespan(home: str, path: str, *, days: int | None = None, until: str | None = None,
                 when: str | None = None, note: str | None = None) -> dict:
    """Save or replace the rule for one existing directory."""
    if sum(value is not None for value in (days, until, when)) != 1:
        raise ValueError("Choose one of --days, --until or --when")
    now = time.time()
    if days is not None and not 1 <= days <= _MAX_DAYS:
        raise ValueError(f"--days must be between 1 and {_MAX_DAYS}")
    if until is not None:
        try:
            until = date.fromisoformat(until).isoformat()
        except ValueError as exc:
            raise ValueError("--until needs a date such as 2030-01-31") from exc
        today = datetime.fromtimestamp(now).date()
        if not today <= date.fromisoformat(until) <= today + timedelta(days=_MAX_DAYS):
            raise ValueError("--until must be today or a later date within ten years")
    if when is not None:
        _text(when, "--when condition", 500)
    if note is not None:
        _text(note, "--note", 500)
    info = _check_path(home, path)
    entry = {"path": path, "id": secrets.token_hex(16), "inode": info.st_ino, "set_at": int(now),
             "days": days, "until": until, "when": when, "note": note}
    with _registry(home, create=True, write=True) as entries:
        kept = [other for other in entries if other["path"] != path]
        for other in kept:
            if _overlap(path, other["path"]) and os.path.lexists(other["path"]):
                raise ValueError(f"{other['path']} already has a lifespan and overlaps this directory")
        if len(kept) >= _MAX_ENTRIES:
            raise ValueError("Too many saved lifespans. Clear some first")
        # An interrupted save leaves an unknown marker, which never permits removal.
        _mark(path, entry["id"])
        _save(home, [*kept, entry])
    return _view(entry, now)


def list_lifespans(home: str, *, limit: int = _MAX_ENTRIES) -> dict:
    now = time.time()
    with _registry(home) as entries:
        items = [_view(entry, now) for entry in entries]
    order = ("review", "due", "replaced", "missing", "waiting")
    items.sort(key=lambda item: (order.index(item["status"]), item["eligible_after"] or 0, item["path"]))
    return {"items": items[:limit], "truncated": len(items) > limit}


def _find(entries: list[dict], path: str) -> dict:
    for entry in entries:
        if entry["path"] == path:
            return entry
    raise ValueError("That path has no saved lifespan")


def meet_lifespan(home: str, path: str, evidence: str) -> dict:
    """Record why a written condition is satisfied. Removal waits another day."""
    _text(evidence, "--evidence", 500)
    now = time.time()
    with _registry(home, write=True) as entries:
        entry = _find(entries, path)
        if entry.get("when") is None:
            raise ValueError("Only --when lifespans need a decision. This one ends on its own")
        if not os.path.lexists(path) or not _is_same(entry):
            raise ValueError("The directory changed since its lifespan was set. Set it again")
        entry.update(met_at=int(now), evidence=evidence)
        _save(home, entries)
        return _view(entry, now)


def clear_lifespan(home: str, path: str) -> dict:
    """Forget the rule and leave the directory alone."""
    with _registry(home, write=True) as entries:
        entry = _find(entries, path)
        _save(home, [other for other in entries if other is not entry])
        if os.path.lexists(path) and _is_same(entry):
            _mark(path, None)
    return {"path": path, "cleared": True}


def _git(folder: str, *arguments: str) -> tuple[int, str]:
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        result = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-C", folder, *arguments],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, errors="surrogateescape", timeout=_GIT_SECONDS, check=False, env=environment)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _Blocked("Git could not check a repository inside") from exc
    return result.returncode, result.stdout


def _git_output(folder: str, *arguments: str) -> str:
    code, output = _git(folder, *arguments)
    if code:
        raise _Blocked("Git could not check a repository inside")
    return output.removesuffix("\n")


def _check_repository(target: str, folder: str, *, bare: bool) -> str | None:
    """Refuse to lose Git work. Return the shared Git directory of a linked worktree."""
    def blocked(reason: str) -> _Blocked:
        where = os.path.relpath(folder, target)
        return _Blocked(reason if where == "." else f"{reason} in {where}")

    if not bare and _git_output(folder, "status", "--porcelain"):
        raise blocked("Uncommitted changes")
    common = os.path.realpath(os.path.join(folder, _git_output(folder, "rev-parse", "--git-common-dir")))
    real = os.path.realpath(target)
    if common != real and not common.startswith(real + os.sep):
        # Branches stay in the main repository. Only a detached commit could be lost.
        own = os.path.realpath(os.path.join(folder, _git_output(folder, "rev-parse", "--git-dir")))
        if os.path.lexists(os.path.join(own, "locked")):
            raise blocked("Locked Git worktree")
        if not _git_output(folder, "for-each-ref", "--count=1", "--contains=HEAD"):
            raise blocked("Commits that are on no branch")
        return common
    for line in _git_output(folder, "worktree", "list", "--porcelain").splitlines():
        other = os.path.realpath(line.removeprefix("worktree "))
        if (line.startswith("worktree ") and other != real and not other.startswith(real + os.sep)
                and os.path.lexists(other)):
            raise blocked("Another worktree uses the Git repository")
    if not _git(folder, "rev-parse", "--verify", "--quiet", "refs/stash")[0]:
        raise blocked("Stashed changes")
    heads = [] if _git(folder, "rev-parse", "--verify", "--quiet", "HEAD")[0] else ["HEAD"]
    if _git_output(folder, "rev-list", "--max-count=1", *heads, "--branches", "--tags", "--not", "--remotes"):
        raise blocked("Commits that are on no remote")
    return None


def _check_tree(target: str) -> str | None:
    """Check every repository inside, and that ordinary removal can finish."""
    deadline = time.monotonic() + _SCAN_SECONDS
    remaining = _SCAN_ENTRIES
    worktree = None

    def unreadable(exc: OSError) -> None:
        raise _Blocked("Some contents cannot be read") from exc

    for folder, folders, files in os.walk(target, onerror=unreadable):
        remaining -= len(folders) + len(files) + 1
        if remaining < 0 or time.monotonic() > deadline:
            raise _Blocked("Too many files to check")
        if os.lstat(folder).st_mode & 0o300 != 0o300:
            raise _Blocked("Contains read-only directories")
        bare = "HEAD" in files and {"objects", "refs"} <= set(folders)
        if bare or ".git" in folders or ".git" in files:
            common = _check_repository(target, folder, bare=bare)
            if folder == target:
                worktree = common
            folders[:] = [] if bare else [name for name in folders if name != ".git"]
    return worktree


def _measure(entry: dict, path: str, now: float) -> int:
    """Require a complete inventory and no recent change. Return allocated bytes."""
    mounts = _mounts()
    if any(mount == path or mount.startswith(path + "/") for mount in mounts):
        raise _Blocked("Contains a mounted filesystem")
    report = _scan(path, mounts, {"entries": _SCAN_ENTRIES, "deadline": time.monotonic() + _SCAN_SECONDS},
                   entry_limit=_SCAN_ENTRIES, now=now)
    if report["status"] != "measured" or set(report["issues"]) - {"symlinks_skipped"}:
        raise _Blocked("Some contents could not be checked")
    if report["other_owner_entries"] or report["owner_uid"] != os.geteuid():
        raise _Blocked("Contains files owned by another account")
    idle = entry["days"] if entry.get("days") is not None else 1
    if (report["newest_file_mtime"] or 0) > now - idle * _DAY:
        raise _Blocked(f"Files changed within the last {idle} day{'' if idle == 1 else 's'}")
    return report["allocated_bytes"]


def _remove(entry: dict, info: os.stat_result, worktree: str | None, busy: Callable[[str], bool], now: float) -> None:
    path = entry["path"]
    if worktree is not None:
        if busy(path):
            raise _Blocked("In use by a running process")
        # Git also drops the worktree's registration, and refuses new changes itself.
        if _git(worktree, "worktree", "remove", "--", path)[0] or os.path.lexists(path):
            raise OSError("Git did not remove the worktree")
        return

    def verify(isolated: str) -> None:
        try:
            _measure(entry, isolated, now)
        except _Blocked as exc:
            raise OSError(f"Changed during cleanup: {exc}") from exc

    if not remove_checked_path(path, info, uid=os.geteuid(), in_use=lambda: busy(path), on_isolated=verify):
        raise _Blocked("In use by a running process")


def clean_lifespans(home: str, *, apply: bool, busy: Callable[[str], bool]) -> dict:
    """Preview or remove directories whose lifespan ended. Written conditions wait for a decision."""
    now = time.time()
    items: list[dict] = []
    with _registry(home, write=True) as entries:
        for entry in list(entries):
            path = entry["path"]
            status = _status(entry, now)
            if status == "missing" and apply:
                entries.remove(entry)
                _save(home, entries)
            if status != "due":
                continue
            item: dict = {"path": path}
            items.append(item)
            try:
                info = _check_path(home, path)
                item["allocated_bytes"] = _measure(entry, path, now)
                worktree = _check_tree(path)
                if not apply:
                    if busy(path):
                        raise _Blocked("In use by a running process")
                    item["status"] = "preview"
                    continue
                _remove(entry, info, worktree, busy, now)
            except _Blocked as exc:
                item.update(status="blocked", reason=str(exc))
            except (OSError, ValueError, IndexError) as exc:
                item.update(status="failed", reason=str(exc))
                recovery = getattr(exc, "recovery_path", None)
                if recovery:
                    item["recovery_path"] = recovery
            else:
                item["status"] = "removed"
                entries.remove(entry)
                _save(home, entries)
    return {"read_only": not apply, "items": items}
