"""Find and restore backed up files as the current user."""

from __future__ import annotations

import argparse
from contextlib import suppress
from datetime import datetime, timezone
import os
import re
import stat
import subprocess
from typing import Any

from lib.backup_views import list_backups, open_copy
from lib.tool_results import add_json_to_leaves, exception_issue, exit_status, failure, success, write_result

_OPEN_DIRECTORY = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_MAX_PROBLEMS = 20
# rsync closes other descriptors when it starts, but keeps standard input.
_VIEW = "/proc/self/fd/0"


class IncompleteRestore(RuntimeError):
    """Some files could not be copied. The others are in place."""

    def __init__(self, result: dict[str, Any], problems: list[str]) -> None:
        super().__init__(f"Some files could not be restored to {result['restored_to']}")
        self.result = {**result, "problems": problems}


def _locate(path: str, destination: str | None) -> tuple[list[dict[str, Any]], str]:
    """Return the backups that cover a path, restore points first, and its relative path."""
    backups = [backup for backup in list_backups() if destination in {None, backup["destination"]}]
    # A backup can name either the path or the directory that a link leads to.
    for candidate in dict.fromkeys((os.path.abspath(path), os.path.realpath(path))):
        covering = [backup for backup in backups
                    if os.path.commonpath((backup["source"], candidate)) == backup["source"]]
        if covering:
            source = max((backup["source"] for backup in covering), key=len)
            matches = [backup for backup in covering if backup["source"] == source]
            matches.sort(key=lambda backup: not backup["keep"])
            relative = os.path.relpath(candidate, source)
            return matches, "" if relative == "." else relative
    known = ", ".join(sorted({backup["source"] for backup in backups})) or "none"
    raise ValueError(f"No backup covers {os.path.abspath(path)}. Directories with a backup: {known}")


def _find(view: int, relative: str) -> os.stat_result | None:
    """Return the state of a path in a copy, without following links out of it."""
    if not relative:
        return os.stat(".", dir_fd=view)
    *parents, name = relative.split(os.path.sep)
    current = os.dup(view)
    try:
        for parent in parents:
            following = os.open(parent, _OPEN_DIRECTORY, dir_fd=current)
            os.close(current)
            current = following
        return os.stat(name, dir_fd=current, follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        return None
    finally:
        os.close(current)


def _current(path: str) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None


def _describe(info: os.stat_result | None) -> dict[str, Any]:
    if info is None:
        return {"state": "missing"}
    kind = ("directory" if stat.S_ISDIR(info.st_mode) else "link" if stat.S_ISLNK(info.st_mode)
            else "file" if stat.S_ISREG(info.st_mode) else "other")
    result: dict[str, Any] = {"state": kind, "modified": datetime.fromtimestamp(
        int(info.st_mtime), timezone.utc).isoformat().replace("+00:00", "Z")}
    if kind == "file":
        result["bytes"] = info.st_size
    return result


def _names(backup: dict[str, Any], at: str | None) -> list[str]:
    """Return matching copies, newest first."""
    return [name for name in reversed(backup["copies"]) if name.startswith(at or "")]


def _newest(path: str, at: str | None, destination: str | None) -> tuple[dict[str, Any], str, str]:
    """Return the newest copy that still holds a path."""
    matches, relative = _locate(path, destination)
    problems = []
    for backup in matches:
        if problem := backup.get("problem"):
            problems.append(f"{backup['destination']}: {problem}")
        for name in _names(backup, at):
            with open_copy(backup["destination"], name) as view:
                if _find(view, relative) is not None:
                    return backup, name, relative
    when = f" from {at}" if at else ""
    raise ValueError(f"No copy{when} holds {os.path.abspath(path)}" + (f" ({'; '.join(problems)})" if problems else ""))


def history(path: str, destination: str | None = None) -> dict[str, Any]:
    """Describe a path in every copy, newest first."""
    matches, relative = _locate(path, destination)
    result = []
    for backup in matches:
        copies = []
        for name in _names(backup, None):
            with open_copy(backup["destination"], name) as view:
                copies.append({"copy": name, **_describe(_find(view, relative))})
        result.append({**backup, "copies": copies})
    return {"path": os.path.abspath(path), "current": _describe(_current(path)), "backups": result}


def files(path: str, at: str | None = None, destination: str | None = None) -> dict[str, Any]:
    """List one directory, or describe one file, in a copy."""
    backup, name, relative = _newest(path, at, destination)
    with open_copy(backup["destination"], name) as view:
        info = _find(view, relative)
        entries = [{"name": os.path.basename(relative), **_describe(info)}]
        if info is not None and stat.S_ISDIR(info.st_mode):
            directory = os.open(relative or ".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=view)
            try:
                entries = [{"name": entry, **_describe(os.stat(entry, dir_fd=directory, follow_symlinks=False))}
                           for entry in sorted(os.listdir(directory))]
            finally:
                os.close(directory)
    return {"path": os.path.abspath(path), "backup": backup["destination"], "copy": name, "entries": entries}


def _copy(view: int, relative: str, target: str, *options: str, directory: bool) -> tuple[int, list[str]]:
    """Copy out of a view and return the number of files and what could not be copied."""
    source = os.path.join(_VIEW, relative)
    result = subprocess.run(
        ["/usr/bin/rsync", "-a", "--stats", *options, "--",
         *((source.rstrip("/") + "/", target + "/") if directory else (source, target))],
        stdin=view, capture_output=True, text=True, errors="replace", env={**os.environ, "LC_ALL": "C"},
        umask=0, check=False,
    )
    problems = [line.replace(_VIEW + "/", "") for line in result.stderr.splitlines()
                if line and not line.startswith("rsync error:")]
    if result.returncode not in {0, 23, 24}:
        raise RuntimeError(f"Copying to {target} failed: {'; '.join(problems[-3:]) or result.returncode}. "
                           "Run the same command again to continue")
    count = re.search(r"^Number of regular files transferred: ([\d,]+)", result.stdout, re.M)
    return int(count[1].replace(",", "")) if count else 0, problems if result.returncode else []


def restore(path: str, *, at: str | None = None, to: str | None = None, replace: bool = False,
            destination: str | None = None) -> dict[str, Any]:
    """Copy a file or directory back without changing any existing file."""
    backup, name, relative = _newest(path, at, destination)
    target = os.path.abspath(to or os.path.join(backup["source"], relative))
    result: dict[str, Any] = {"path": os.path.abspath(path), "backup": backup["destination"], "copy": name,
                              "restored_to": target}
    with open_copy(backup["destination"], name) as view:
        info = _find(view, relative)
        if info is None:
            raise ValueError(f"{name} no longer holds {os.path.abspath(path)}")
        directory = stat.S_ISDIR(info.st_mode)
        if directory:
            # Keep a link that places the directory on another disk.
            result["restored_to"] = target = os.path.realpath(target)
            if not backup["git"]:
                result["note"] = "This backup leaves out .git directories"
        exists = os.path.lexists(target)
        if exists and not replace:
            if not directory or not os.path.isdir(target):
                raise ValueError(f"{target} already exists. Add --replace to move it aside first, "
                                 "or --to PATH to restore to another place")
            # Directories that exist keep their permissions and times.
            result["files"], problems = _copy(view, relative, target, "--ignore-existing", "--no-perms",
                                              "--omit-dir-times", directory=True)
            result["action"] = "added_missing_files"
        else:
            parent, base = os.path.split(target)
            os.makedirs(parent, exist_ok=True)
            if not os.access(parent, os.W_OK | os.X_OK):
                raise PermissionError(f"You cannot write to {parent}. Add --to PATH to restore to another place")
            # A hidden name keeps unfinished copies apart, and a later run continues with it.
            staged = os.path.join(parent, f".{base}.restoring-{name}")
            result["files"], problems = _copy(view, relative, staged, *(["--delete"] if directory else []),
                                              directory=directory)
            if not os.path.lexists(staged):
                raise RuntimeError(f"Could not restore {target}: {'; '.join(problems[-3:])}")
            result["action"] = "restored"
            if exists:
                aside = f"{target}.before-restore-{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H%M%SZ')}"
                if os.path.lexists(aside):
                    raise RuntimeError(f"{aside} already exists. Run the same command again")
                os.rename(target, aside)
                result.update(action="replaced", previous=aside)
            try:
                os.rename(staged, target)
            except OSError:
                if exists:
                    with suppress(OSError):
                        os.rename(result["previous"], target)
                raise
    if problems:
        del result["files"]  # rsync also counts the files that failed.
        raise IncompleteRestore(result, problems[:_MAX_PROBLEMS])
    return result


def add_backups_parser(commands: argparse._SubParsersAction) -> None:
    parser = commands.add_parser("backups", help="Find and restore backed up files without sudo")
    actions = parser.add_subparsers(dest="backups_command", required=True)
    listing = actions.add_parser("list", help="Show the backups, or every copy of one file or directory")
    listing.add_argument("path", nargs="?", metavar="PATH", help="Original location, which may be deleted")
    entries = actions.add_parser("files", help="List what a copy holds")
    entries.add_argument("path", metavar="PATH", help="Original location, which may be deleted")
    copying = actions.add_parser(
        "restore", help="Copy a file or directory back",
        description="Copy a file or directory back. An existing directory only gains the files it is missing.",
    )
    copying.add_argument("path", metavar="PATH", help="Original location, which may be deleted")
    copying.add_argument("--to", metavar="PATH", help="Restore to this path instead")
    copying.add_argument("--replace", action="store_true",
                         help="Rename what is there now and restore the whole copy")
    for action in (entries, copying):
        action.add_argument("--at", metavar="DATE",
                            help="Use the newest copy whose name starts with this, such as 2026-01-14")
    for action in (listing, entries, copying):
        action.add_argument("--from", dest="destination", metavar="DESTINATION",
                            help="Use the backup in this directory")
    add_json_to_leaves(parser)


def _state(entry: dict[str, Any]) -> str:
    if entry["state"] == "missing":
        return "missing"
    size = f"{entry['bytes']:,} bytes" if "bytes" in entry else entry["state"]
    return f"{size}, modified {entry['modified']}"


def _print(command: str, result: dict[str, Any]) -> None:
    if command == "list":
        if "path" in result:
            print(f"{result['path']} now: {_state(result['current'])}")
        for backup in result["backups"]:
            copies = backup["copies"]
            kind = f"{len(copies)} of {backup['keep']} restore points" if backup["keep"] else "one mirror"
            print(f"{backup['source']} -> {backup['destination']}: {backup['interval']}, "
                  f"{kind if copies else 'no copy yet'}{'' if backup['git'] else ', without .git'}")
            if problem := backup.get("problem"):
                print(f"  ! {problem}")
            if "path" in result:
                for copy in copies:
                    print(f"  {copy['copy']}  {_state(copy)}")
            elif copies and backup["keep"]:
                print(f"  {' to '.join(dict.fromkeys((copies[0], copies[-1])))}")
        if not result["backups"]:
            print("No backups are configured for this account")
    elif command == "files":
        print(f"{result['path']} in {result['copy']}")
        for entry in result["entries"]:
            print(f"  {entry['name']}{'/' if entry['state'] == 'directory' else ''}  {_state(entry)}")
    else:
        count = result.get("files")
        files = "" if count is None else f" ({count} file{'s' if count != 1 else ''})"
        added = result["action"] == "added_missing_files"
        print(f"{'Added missing files to' if added else 'Restored'} {result['restored_to']} from {result['copy']}{files}")
        if added:
            print("  Existing files are unchanged")
        if previous := result.get("previous"):
            print(f"  The previous version is in {previous}")
        if note := result.get("note"):
            print(f"  {note}")
        for problem in result.get("problems", []):
            print(f"  ! {problem}")


def run_backups_command(args: argparse.Namespace) -> int:
    command = args.backups_command
    details: dict[str, Any] = {}
    if args.destination:
        args.destination = os.path.abspath(args.destination)
    try:
        if command == "list":
            details = history(args.path, args.destination) if args.path else {
                "backups": [backup for backup in list_backups() if args.destination in {None, backup["destination"]}]}
        elif command == "files":
            details = files(args.path, args.at, args.destination)
        else:
            details = restore(args.path, at=args.at, to=args.to, replace=args.replace, destination=args.destination)
        result = success(**details)
    except IncompleteRestore as exc:
        details = exc.result
        result = failure("incomplete_restore", str(exc), **details)
    except (OSError, RuntimeError, ValueError) as exc:
        result = failure(exception_issue(exc), str(exc))
    if args.json:
        return write_result(result)
    if details:
        _print(command, details)
    if not result["ok"]:
        print(f"Error: {result['error']}")
    return exit_status(result)
