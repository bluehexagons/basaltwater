"""Resolve Linux Playwright payloads from installed packages without running them."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import stat
import time

from lib.agent.storage_inventory import _local, _scan
from lib.atomic_io import read_json_file, read_regular_file
from lib.cleanup_paths import process_uses_path
from lib.setup_directories import directory_fd
from lib.validation import validate_filesystem_path


_PREFIXES = (Path("/opt/basaltwater-playwright"), Path("/opt/basaltwater-playwright-stable"))
_PROJECTS = ("repos", ".t3/worktrees", ".local/share/basaltwater/worktrees", ".t3/runtime/versions",
             ".local/share/basaltwater/t3code", ".npm/_npx", ".nvm/versions/node", ".local/lib")
_RELEASE = re.compile(r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}")
_EXECUTABLES = {
    "chromium": "chrome-linux64/chrome",
    "chromium_headless_shell": "chrome-headless-shell-linux64/chrome-headless-shell",
    "firefox": "firefox/firefox",
    "ffmpeg": "ffmpeg-linux",
}
_PAYLOAD = re.compile(r"(chromium|chromium_headless_shell|firefox|ffmpeg)-([0-9]{1,9})")


def _names(path: Path, limit: int = 256) -> set[str]:
    with directory_fd(str(path)) as fd, os.scandir(fd) as entries:
        names = set()
        for entry in entries:
            if len(names) >= limit:
                raise ValueError("inventory_limit")
            names.add(entry.name)
        return names


def _revisions(core: Path, mounts: dict) -> dict[str, set[str]]:
    if not _local(str(core), mounts):
        raise ValueError("nonlocal_package")
    with directory_fd(str(core)) as fd:
        data = read_json_file("browsers.json", dir_fd=fd, max_bytes=65536)
    rows = data.get("browsers") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError("invalid_browser_manifest")
    result = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("name"), str):
            raise ValueError("invalid_browser_manifest")
        name = row["name"].replace("-", "_")
        overrides = row.get("revisionOverrides", {})
        if name in result or not isinstance(overrides, dict):
            raise ValueError("invalid_browser_manifest")
        result[name] = set()
        for revision in (row.get("revision"), *overrides.values()):
            if not isinstance(revision, str) or not re.fullmatch("[0-9]{1,9}", revision):
                raise ValueError("invalid_browser_revision")
            result[name].add(f"{name}-{revision}")
    if not {"chromium", "firefox"} <= result.keys():
        raise ValueError("incomplete_browser_manifest")
    return result


def _managed(prefix: Path, mounts: dict) -> Iterator[tuple[Path, bool]]:
    """Protect current, prior and newer releases, including a flat predecessor."""
    if not _local(str(prefix), mounts):
        raise ValueError("nonlocal_runtime")
    try:
        names = _names(prefix)
    except FileNotFoundError:
        return
    if any(name.startswith(".playwright-stage-") for name in names):
        raise ValueError("runtime_staging")
    flat = "node_modules" in names
    if "current" not in names:
        if "releases" in names:
            raise ValueError("missing_activation")
        if flat:
            yield prefix, True
        return
    target = os.readlink(prefix / "current")
    releases = _names(prefix / "releases")
    if any(not _RELEASE.fullmatch(name) for name in releases):
        raise ValueError("unknown_runtime")
    ordered = sorted(releases, key=lambda v: tuple(map(int, v.split("."))))
    if target not in {"releases/" + name for name in ordered}:
        raise ValueError("invalid_activation")
    current = ordered.index(Path(target).name)
    if flat:
        yield prefix, current == 0
    for index, name in enumerate(ordered):
        yield prefix / "releases" / name, index >= current - 1


def _managed_references(cache: Path, mounts: dict) -> tuple[set[Path], set[str], set[str]]:
    keep, retired, managed = set(), set(), set()
    for prefix in _PREFIXES:
        for release, protected in _managed(prefix, mounts):
            modules = release / "node_modules"
            core = modules / "playwright-core"
            revisions = _revisions(core, mounts)
            managed.add(core)
            with directory_fd(str(core)) as fd:
                package = read_json_file("package.json", dir_fd=fd, max_bytes=65536)
            version = package.get("version") if isinstance(package, dict) else None
            if (not isinstance(version, str) or not re.fullmatch(_RELEASE.pattern + r"(?:-[0-9A-Za-z.-]{1,75})?", version)
                    or package.get("name") != "playwright-core"):
                raise ValueError("invalid_runtime")
            # Old MCP servers can outlive an upgrade and launch a browser later.
            if protected or process_uses_path(str(modules)):
                keep.update(*revisions.values())
                continue
            for engine, payloads in (("chromium", ("chromium", "chromium_headless_shell", "ffmpeg")),
                                     ("firefox", ("firefox", "ffmpeg"))):
                marker = cache / f".basaltwater-{engine}-{version}.installed"
                try:
                    if read_regular_file(str(marker), max_bytes=128) != (version + "\n").encode():
                        raise ValueError("invalid_setup_marker")
                except FileNotFoundError:
                    continue
                for payload in payloads:
                    retired.update(revisions.get(payload, ()))
    return managed, keep, retired


def _registered(cache: Path, managed: set[Path], mounts: dict) -> set[str]:
    keep = set()
    links = cache / ".links"
    for key in _names(links):
        raw = read_regular_file(str(links / key), max_bytes=4096)
        path = raw.decode()
        validate_filesystem_path(path)
        core = Path(path)
        if (not core.is_absolute() or ".." in core.parts or str(core) != path
                or key != hashlib.sha1(raw, usedforsecurity=False).hexdigest()):
            raise ValueError("invalid_registration")
        if core in managed:
            continue
        # Old setup versions registered a temporary directory before moving it.
        # Only that exact, vanished layout may be ignored.
        if (len(core.parents) >= 4 and core.parent.name == "node_modules" and core.name == "playwright-core"
                and core.parents[1].name == "package" and core.parents[3] in _PREFIXES
                and re.fullmatch(r"\.playwright-stage-[a-z0-9_]{8}", core.parents[2].name)):
            try:
                core.parents[2].lstat()
            except FileNotFoundError:
                continue
        keep.update(*_revisions(core, mounts).values())
    return keep


def _projects(home: Path, mounts: dict) -> set[str]:
    """Projects can reuse an existing browser without a native .links entry."""
    roots = tuple(home / name for name in _PROJECTS)
    deadline = time.monotonic() + 10
    remaining = 750000
    keep = set()

    def visit(path: Path, fd: int, depth: int) -> None:
        nonlocal remaining
        with os.scandir(fd) as entries:
            for entry in entries:
                remaining -= 1
                if remaining < 0 or depth > 32 or time.monotonic() > deadline:
                    raise ValueError("project_scan_limit")
                if entry.name == ".git":
                    continue
                core = entry.name == "playwright-core" and path.name == "node_modules"
                if entry.is_symlink() and (core or entry.name == "node_modules"):
                    # pnpm links within inventoried trees are covered by their real directory.
                    target = (path / entry.name).resolve(strict=True)
                    if not any(target.is_relative_to(root) for root in roots) or ".git" in target.parts:
                        raise ValueError("external_package_link")
                    if core:
                        keep.update(*_revisions(target, mounts).values())
                    elif target.name != "node_modules":
                        raise ValueError("external_package_link")
                if not entry.is_dir(follow_symlinks=False):
                    continue
                child = path / entry.name
                if str(child) in mounts:
                    raise ValueError("nested_project_mount")
                if core:
                    keep.update(*_revisions(child, mounts).values())
                elif entry.name == "package" and path.parts[-2:] == ("playwright", "driver"):
                    keep.update(*_revisions(child, mounts).values())
                else:
                    opened = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    try:
                        visit(child, opened, depth + 1)
                    finally:
                        os.close(opened)

    for root in roots:
        if not _local(str(root), mounts):
            raise ValueError("nonlocal_project")
        try:
            root.lstat()
        except FileNotFoundError:
            continue
        with directory_fd(str(root)) as fd:
            visit(root, fd, 0)
    return keep


def browser_inventory(home: Path, cache: Path, mounts: dict, *, locked: bool = False) -> dict[str, str]:
    """Classify known downloads. No package scripts, registry writes or network."""
    names = _names(cache)
    if ("__dirlock" in names) != locked:
        raise ValueError("installer_busy")
    if ".basaltwater-keep" in names:
        raise ValueError("retention_disabled")
    managed, keep, retired = _managed_references(cache, mounts)
    external = _registered(cache, managed, mounts) if retired else set()
    payloads = {name: match for name in names if (match := _PAYLOAD.fullmatch(name))}
    reasons = {}
    for name, match in payloads.items():
        if name in keep:
            reasons[name] = "managed"
        elif name in external:
            reasons[name] = "registered"
        elif name not in retired:
            reasons[name] = "unmanaged"
        elif not any(m[1] == match[1] and int(m[2]) > int(match[2]) and other in keep
                     and _complete(cache / other, m[1]) for other, m in payloads.items()):
            reasons[name] = "no_replacement"
        else:
            reasons[name] = "superseded"
    if not locked and "superseded" in reasons.values():
        for name in _projects(home, mounts) & reasons.keys():
            if reasons[name] == "superseded":
                reasons[name] = "project"
    return reasons


def _complete(path: Path, engine: str) -> bool:
    with directory_fd(str(path)) as fd:
        marker = os.stat("INSTALLATION_COMPLETE", dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(marker.st_mode) or marker.st_size or marker.st_uid != os.geteuid():
            return False
    binary = path / _EXECUTABLES[engine]
    with directory_fd(str(binary.parent)) as parent:
        info = os.stat(binary.name, dir_fd=parent, follow_symlinks=False)
    return stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and bool(info.st_mode & 0o100)


def browser_size(path: Path, name: str, mounts: dict, cutoff: float) -> int | None:
    """Reject incomplete, changed, linked, foreign or unfamiliar payloads."""
    match = _PAYLOAD.fullmatch(name)
    if not match or not _complete(path, match[1]):
        return None
    binary = _EXECUTABLES[match[1]]
    allowed = {"INSTALLATION_COMPLETE", "DEPENDENCIES_VALIDATED", binary.split("/")[0]}
    if match[1] == "ffmpeg":
        allowed.add("COPYING.LGPLv2.1")
    if _names(path) - allowed:
        return None
    report = _scan(str(path), mounts, {"entries": 25000, "deadline": time.monotonic() + 2},
                   entry_limit=25000, now=time.time())
    if (report["status"] != "measured" or report["issues"] or report["other_owner_entries"]
            or report["hardlinked_files"] or report["owner_uid"] != os.geteuid()
            or (report["newest_file_mtime"] or 0) > cutoff):
        return None
    return report["allocated_bytes"]


@contextmanager
def browser_lock(cache: Path) -> Iterator[Callable[[], bool]]:
    """Share Playwright's directory lock only for the short final disposal."""
    with directory_fd(str(cache)) as fd:
        os.mkdir("__dirlock", 0o700, dir_fd=fd)
        lock = os.stat("__dirlock", dir_fd=fd, follow_symlinks=False)
        # Playwright may reclaim a directory lock after ten seconds.
        deadline = time.monotonic() + 5

        def owned() -> bool:
            return os.path.samestat(lock, os.stat("__dirlock", dir_fd=fd, follow_symlinks=False))

        try:
            yield lambda: time.monotonic() < deadline and owned()
        finally:
            if not owned():
                raise OSError("Playwright installer lock changed")
            os.rmdir("__dirlock", dir_fd=fd)
