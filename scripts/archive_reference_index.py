"""Index references to reviewed evidence paths in explicitly scoped local text."""

from __future__ import annotations

import argparse
import base64
from collections import defaultdict
import fcntl
import html
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
from urllib.parse import quote, unquote

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib.setup_directories import directory_fd
from lib.validation import validate_filesystem_path
from scripts.archive_development import _group, _unique


TEXT_FILES = "*.{md,rst,adoc,txt,log,json,jsonl,ndjson,csv,html,yml,yaml,toml,ini,xml,sh,py,ts,js,mjs,org,patch,diff}"
SKIP_DIRS = (".git", "node_modules", ".venv", "__pycache__", "sessions", "chat", "chat-history")
BOUNDARY = b" \t\r\n\"'<>=,;{}[]()?`#\x00"
MAX_EVENT = 4 * 1024**2
SCAN_SECONDS = 180


def _relative(value: str) -> Path:
    validate_filesystem_path(value)
    path = Path(value)
    if path.is_absolute() or str(path) != value or value == "." or ".." in path.parts:
        raise ValueError("Expected canonical home-relative paths")
    return path


def _bytes(field: dict) -> bytes:
    if "text" in field:
        return field["text"].encode()
    return base64.b64decode(field["bytes"], validate=True)


def _token(line: bytes, start: int, end: int) -> str:
    while start > 0 and line[start - 1] not in BOUNDARY:
        start -= 1
    while end < len(line) and line[end] not in BOUNDARY:
        end += 1
    token = html.unescape(unquote(os.fsdecode(line[start:end]))).rstrip(".")
    if token.startswith("file://"):
        token = token.removeprefix("file://")
    return token.replace("\\/", "/")


def _targets(home: Path, referrer: Path, token: str, candidates: set[Path]) -> tuple[set[Path], str]:
    path = Path(token)
    if path.is_absolute() or token.startswith("~/") or path.parts[:1] in (("repos",), (".local",), ("Pictures",)):
        target = path if path.is_absolute() else home / token.removeprefix("~/")
        return {Path(os.path.abspath(target))} & candidates, "exact"
    # Relative links may use the containing document, a project directory,
    # or a repository as their base. A bare name with no matching base
    # remains ambiguous and is sent for review.
    scoped = [parent for parent in referrer.parents if parent.is_relative_to(home)]
    possible = {Path(os.path.abspath(parent / path)) for parent in scoped}
    exact = possible & candidates
    if exact:
        return exact, "exact" if len(exact) == 1 else "ambiguous"
    return candidates, "ambiguous"


def index(home: Path, paths: list[str], roots: list[str]) -> dict:
    if not 1 <= len(paths) <= 25000 or not 1 <= len(roots) <= 128:
        raise ValueError("Expected 1 to 25000 evidence paths and 1 to 128 reference roots")
    names: dict[str, set[Path]] = defaultdict(set)
    variants: dict[str, set[str]] = defaultdict(set)
    spellings = set()
    for name in paths:
        _group(name)
        path = _relative(name)
        if any(c in path.name for c in "\r\n"):
            raise ValueError("Evidence names must be single line")
        folded = path.name.casefold()
        names[folded].add(home / path)
        for spelling in (path.name, quote(path.name, safe="")):
            spellings.add(spelling)
            variants[spelling.casefold()].add(folded)
    locations = []
    for name in dict.fromkeys(roots):
        path = home / _relative(name)
        if set(path.relative_to(home).parts) & set(SKIP_DIRS):
            raise ValueError("Unsupported reference root")
        with directory_fd(str(path)):
            locations.append(str(path))
    # Store only locators and classification. Raw log contents stay in the
    # pipe and never become ledger entries.
    references: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    globs = ["-g", TEXT_FILES, "-g", "README", "-g", "AGENTS.md", "-g", "notes", "-g", "devlog"]
    for dirname in SKIP_DIRS:
        globs.extend(("-g", f"!**/{dirname}/**"))
    state = home / ".local/state/basaltwater/development-archive"
    with directory_fd(str(state), create=True, mode=0o700) as lease, tempfile.TemporaryFile(mode="w+b") as patterns:
        info = os.fstat(lease)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("Expected private archive state")
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Another archive reference scan is active") from exc
        patterns.write(("\n".join(sorted(spellings)) + "\n").encode())
        patterns.seek(0)
        cmd = ["/usr/bin/timeout", "--kill-after=5s", f"{SCAN_SECONDS}s",
               "/usr/bin/ionice", "-c", "2", "-n", "7", "/usr/bin/nice", "-n", "10",
               "/usr/bin/rg", "--threads", "2", "--no-config", "--json", "--fixed-strings", "--ignore-case",
               "--hidden", "--no-ignore", "--text", *globs, "-f", "-", "--", *locations]
        # Inherit the lease through the exec chain so an interrupted parent
        # cannot release it while its bounded scan is still running.
        with subprocess.Popen(cmd, stdin=patterns, stdout=subprocess.PIPE,
                              start_new_session=True, pass_fds=(lease,)) as rg:
            assert rg.stdout is not None
            try:
                while event := rg.stdout.readline(MAX_EVENT + 1):
                    if len(event) > MAX_EVENT:
                        raise ValueError("Oversized reference scan event. Narrow the reference roots.")
                    entry = json.loads(event)
                    if entry["type"] != "match":
                        continue
                    data = entry["data"]
                    referrer = Path(os.fsdecode(_bytes(data["path"])))
                    line = _bytes(data["lines"])
                    locator = f"{referrer.relative_to(home).as_posix()}:{data['line_number']}"
                    for match in data["submatches"]:
                        key = os.fsdecode(_bytes(match["match"])).casefold()
                        if key not in variants:
                            raise ValueError("Could not normalize a matched evidence basename")
                        token = _token(line, match["start"], match["end"])
                        candidates = set().union(*(names[name] for name in variants[key]))
                        if variants[key] != {Path(token).name.casefold()}:
                            targets, certainty = candidates, "ambiguous"
                        else:
                            targets, certainty = _targets(home, referrer, token, candidates)
                        for target in targets:
                            # Keep a bounded set of examples. One hit is enough
                            # to require review of the candidate.
                            hits = references[target.relative_to(home).as_posix()][certainty]
                            if len(hits) < 8:
                                hits.add(locator)
            except BaseException:
                try:
                    os.killpg(rg.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise
            status = rg.wait()
            if status in (124, 137):
                raise ValueError("Reference scan reached its time limit. Narrow the reference roots.")
            if status not in (0, 1):
                raise ValueError("Reference scan incomplete")
    return {"candidates": len(set(paths)), "roots": roots,
            "references": {name: {kind: sorted(hits) for kind, hits in result.items()}
                           for name, result in sorted(references.items())}}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="JSON object with files and roots arrays of home-relative paths")
    args = parser.parse_args()
    try:
        validate_filesystem_path(str(args.input), must_exist=True)
        info = args.input.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > 16 * 1024**2:
            raise ValueError("Expected a regular index input up to 16 MiB")
        request = json.loads(args.input.read_bytes(), object_pairs_hook=_unique)
        if (not isinstance(request, dict) or set(request) != {"files", "roots"}
                or any(not isinstance(values, list) or any(not isinstance(value, str) for value in values)
                       for values in request.values())):
            raise ValueError("Expected files and roots arrays")
        print(json.dumps(index(Path.home(), request["files"], request["roots"])))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
