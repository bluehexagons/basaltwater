#!/usr/bin/env python3
"""Clear exact Antistatic material cache records from idle dated test profiles."""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import date, datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib.agent.storage_inventory import _local, _mounts
from lib.cleanup_paths import CleanupPathError, process_uses_path, remove_checked_path
from lib.setup_directories import directory_fd
from lib.validation import validate_filesystem_path


AGE = 7 * 86400
PROJECT = re.compile(r"(\d{4}-\d\d-\d\d)-[\w.-]+")
PROJECT_ROOT = re.compile(r"repos/[\w.-]+/local-artifacts/projects")
EXCLUDED = {"assets", "credentials", "fixtures", "node_modules", "saves", "secrets",
            "source", "src", "vendor", "worktrees"}
# Matches Antistatic's current writer and its legacy RGBA records. The
# 36 bytes are the key and CRC header. Detail has 20 packed material layers.
DETAIL = {256: 576036, 512: 2304036, 1024: 36864036}


def _cache_record(name: str, size: int) -> bool:
    detail = re.fullmatch(r"(256|512|1024)\.detail", name)
    if detail:
        return size == DETAIL[int(detail[1])]
    slot = re.fullmatch(r"(256|512|1024)-(0|[1-9][0-9]?)\.(rgba|zst)", name)
    if not slot:
        return False
    raw_size = int(slot[1]) ** 2 * 4
    if slot[3] == "rgba":
        return int(slot[2]) <= 31 and size == raw_size + 36
    return int(slot[2]) < 12 and 36 < size <= min(raw_size, 2 * 1024**2) + 36


def _identity(info: os.stat_result) -> tuple:
    return (info.st_dev, info.st_ino, info.st_uid, info.st_mode, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _owned(directory: os.stat_result) -> bool:
    return (stat.S_ISDIR(directory.st_mode) and directory.st_uid == os.geteuid()
            and not directory.st_mode & 0o022)


def _cache_items(path: Path, cutoff: float, mounts: dict[str, str]) -> dict[Path, os.stat_result]:
    if str(path) in mounts or not _local(str(path), mounts):
        return {}
    result = {}
    with directory_fd(str(path)) as fd:
        directory = os.fstat(fd)
        if not _owned(directory) or directory.st_mtime > cutoff:
            return {}
        with os.scandir(fd) as entries:
            for count, entry in enumerate(entries, start=1):
                if count > 256:
                    return {}
                info = entry.stat(follow_symlinks=False)
                file = path / entry.name
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or info.st_dev != directory.st_dev or str(file) in mounts or info.st_mtime > cutoff):
                    return {}
                if info.st_nlink == 1 and _cache_record(entry.name, info.st_size):
                    result[file] = info
        if _identity(os.fstat(fd)) != _identity(directory):
            return {}
    return result


def _protected_by_aliases(files: dict[Path, os.stat_result], aliases: set[Path]) -> set[Path]:
    return {file for file in files if file in aliases or not aliases.isdisjoint(file.parents)}


def _project_caches(project: Path, device: int, cutoff: float, mounts: dict[str, str],
                    deadline: float) -> tuple[dict[Path, os.stat_result], set[Path]]:
    candidates = {}
    aliases = set()
    for folder, dirs, files in os.walk(project, followlinks=False, onerror=_walk_error):
        if time.monotonic() > deadline:
            raise TimeoutError("Project cache scan exceeded its time limit")
        path = Path(folder)
        info = path.lstat()
        if (not _owned(info) or info.st_dev != device or folder in mounts
                or ".git" in dirs or ".git" in files):
            dirs.clear()
            continue
        # Match the persistent data directory created by Antistatic's runtime.
        if path.parts[-3:] == ("antistatic", "cache", "material-textures"):
            candidates.update(_cache_items(path, cutoff, mounts))
            dirs.clear()
            continue
        for leaf in [*dirs, *files]:
            entry = path / leaf
            if entry.is_symlink():
                aliases.add(entry.resolve())
        dirs[:] = [d for d in dirs if d not in EXCLUDED and not d.startswith((".git", ".basaltwater-dispose-"))]
    return candidates, aliases


def _walk_error(error: OSError) -> None:
    raise error


def _tracked_or_unknown(repo: Path, paths: list[Path]) -> bool:
    result = subprocess.run(
        ["/usr/bin/git", "--literal-pathspecs", "-c", "core.fsmonitor=false", "-C", str(repo), "ls-files", "-z", "--",
         *(str(p.relative_to(repo)) for p in paths)],
        capture_output=True, timeout=30, check=False,
    )
    return bool(result.returncode or result.stderr or result.stdout)


def _activity(path: Path, result: dict) -> bool:
    # Hidden desktop services are reported as a visibility limitation. The
    # scheduled owner check and seven idle days remain required safeguards.
    def incomplete() -> None:
        result["open_file_visibility_limited"] = True

    return process_uses_path(str(path), include_open_files=True, on_incomplete=incomplete)


def _inventory(home: Path, root: Path, reviewed: date, skip: set[str], cutoff: float, result: dict):
    mounts = _mounts()
    with directory_fd(str(root)) as fd:
        info = os.fstat(fd)
        if not _owned(info) or not _local(str(root), mounts) or str(root) in mounts:
            raise ValueError("Expected a local, owned project root")
        with os.scandir(fd) as directories:
            names = sorted(entry.name for entry in directories if entry.is_dir(follow_symlinks=False))
    candidates = {}
    aliases = set()
    deadline = time.monotonic() + 120
    groups = {}
    for name in names:
        project = root / name
        key = PROJECT.fullmatch(name)
        if not key or name in skip:
            continue
        try:
            if date.fromisoformat(key[1]) <= reviewed:
                continue
        except ValueError:
            continue
        try:
            found, links = _project_caches(project, info.st_dev, cutoff, mounts, deadline)
        except TimeoutError:
            raise
        except (OSError, ValueError, RuntimeError):
            result["deferred"][name] = "Incomplete or changed project inventory"
            continue
        # Wine profiles can expose the entire filesystem through a drive
        # alias. Protect links into a dated project, where they select data.
        aliases.update(link for link in links if link != root and link.is_relative_to(root))
        if found and not _activity(project, result):
            candidates.update(found)
            groups.update(dict.fromkeys(found, project))
        elif found:
            result["deferred"][name] = "Project in use"
    for file in _protected_by_aliases(candidates, aliases):
        del candidates[file]
    for project in sorted({groups[file] for file in candidates}):
        if _tracked_or_unknown(root.parent.parent, [project]):
            result["deferred"][project.name] = "Tracked project output or invalid Git inventory"
            for file in [file for file in candidates if groups[file] == project]:
                del candidates[file]
    return candidates, groups


def _append(stream, event: dict) -> None:
    stream.write(json.dumps(event, sort_keys=True) + "\n")
    stream.flush()
    os.fsync(stream.fileno())


def _verify_isolated(path: str, expected: os.stat_result) -> None:
    # Rename changes ctime. It must preserve type, link count, size and mtime.
    if _identity(os.lstat(path))[:-1] != _identity(expected)[:-1]:
        raise OSError("Cache record changed during isolation")


def _dispose(home: Path, root: Path, files: dict, projects: dict, review: dict, result: dict) -> None:
    archive = home / "Archives" / "development"
    with directory_fd(str(archive)) as parent:
        info = os.fstat(parent)
        if not _owned(info) or info.st_mode & 0o077 or str(archive) in _mounts() or not _local(str(archive), _mounts()):
            raise ValueError("Expected an existing private local archive directory")
        fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stamp = datetime.now(timezone.utc)
        name = f"{stamp.date()}-antistatic-material-records-{stamp:%H%M%S%f}-{review['preview'][:12]}.jsonl"
        receipt = os.open(name, os.O_WRONLY | os.O_NOFOLLOW | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        result["receipt"] = str(archive / name)
        by_group = defaultdict(list)
        for file in sorted(files):
            by_group[projects[file]].append(file)
        with os.fdopen(receipt, "w") as journal:
            _append(journal, review)
            os.fsync(parent)
            for group, members in by_group.items():
                if _activity(group, result) or _tracked_or_unknown(root.parent.parent, [group]):
                    result["deferred"][group.name] = "Project activity or Git index changed"
                    continue
                mounts = _mounts()
                # Changes to any record or a new cache writer defer that cache.
                checked = {}
                for cache in sorted({file.parent for file in members}):
                    try:
                        if any(os.path.lexists(directory / ".git") or str(directory) in mounts
                               for directory in (cache, *cache.parents) if directory.is_relative_to(group)):
                            continue
                        checked[cache] = _cache_items(cache, review["cutoff"], mounts)
                    except (OSError, ValueError):
                        continue
                for file in members:
                    entry = files[file]
                    rel = str(file.relative_to(home))
                    accepted = checked.get(file.parent, {}).get(file)
                    if accepted is None or _identity(accepted) != _identity(entry):
                        result["deferred"][rel] = "Cache changed"
                        continue
                    try:
                        def changed() -> bool:
                            return _identity(file.lstat()) != _identity(entry)
                        if remove_checked_path(
                            str(file), entry, uid=os.geteuid(), in_use=changed,
                            on_isolated=lambda path: _verify_isolated(path, entry),
                        ):
                            result["removed"] += 1
                            result["removed_allocated_bytes"] += entry.st_blocks * 512
                            _append(journal, {"removed": rel})
                    except (OSError, ValueError) as exc:
                        result["deferred"][rel] = str(exc)
                        if isinstance(exc, CleanupPathError):
                            _append(journal, {"file": rel, "recovery": exc.recovery_path})
            _append(journal, result)


def maintain(home: Path, projects: str, reviewed: date, skip: set[str], apply: str | None) -> dict:
    validate_filesystem_path(projects)
    if not PROJECT_ROOT.fullmatch(projects) or ".." in Path(projects).parts or "." in Path(projects).parts:
        raise ValueError("Expected a literal home-relative dated project root")
    if any(not PROJECT.fullmatch(name) for name in skip):
        raise ValueError("Excluded project must be a dated project name")
    root = home / projects
    cutoff = time.time() - AGE
    result = {"deferred": {}, "open_file_visibility_limited": False,
              "removed": 0, "removed_allocated_bytes": 0}
    files, owners = _inventory(home, root, reviewed, skip, cutoff, result)
    entries = {str(p.relative_to(home)): {"identity": _identity(s), "allocated_bytes": s.st_blocks * 512}
               for p, s in files.items()}
    inputs = {"project_root": projects, "reviewed_through": reviewed.isoformat(), "excluded": sorted(skip),
              "entries": entries}
    token = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    result.update(preview=token, files=len(files), allocated_bytes=sum(st.st_blocks * 512 for st in files.values()),
                  projects=sorted({owners[p].name for p in files}))
    if apply is not None:
        if apply != token:
            raise ValueError("Cache inventory changed since preview. Preview again.")
        if files:
            _dispose(home, root, files, owners,
                     {**inputs, "schema": 1, "preview": token, "cutoff": cutoff}, result)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--projects", required=True)
    parser.add_argument("--reviewed-through", type=date.fromisoformat, required=True)
    parser.add_argument("--skip-project", action="append", default=[])
    parser.add_argument("--apply", metavar="PREVIEW_SHA256")
    args = parser.parse_args()
    try:
        if os.geteuid() == 0 or os.getuid() != os.geteuid():
            raise ValueError("Run as the desktop account")
        print(json.dumps(maintain(Path.home(), args.projects, args.reviewed_through, set(args.skip_project), args.apply)))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
