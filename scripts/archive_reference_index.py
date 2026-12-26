"""Index references to reviewed evidence paths in explicitly scoped local text."""

from __future__ import annotations

import argparse
from collections import defaultdict
import fcntl
import html
from itertools import groupby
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
MATCH_LIMIT = 16 * 1024
CONTEXT = 8192
SCAN_SECONDS = 180
CAPTURE_RECEIPT = ".capture.json"
CAPTURE_STDOUT = ".stdout.log"


def _relative(value: str) -> Path:
    validate_filesystem_path(value)
    path = Path(value)
    if path.is_absolute() or str(path) != value or value == "." or ".." in path.parts:
        raise ValueError("Expected canonical home-relative paths")
    return path


def _locations(stream):
    # JSON mode includes the entire line even with --only-matching. A gallery
    # with embedded images can put hundreds of MiB on a single line.
    while record := stream.readline(MATCH_LIMIT + 1):
        if len(record) > MATCH_LIMIT or not record.endswith(b"\n"):
            raise ValueError("Invalid or oversized reference locator")
        filename, position = record[:-1].split(b"\0", 1)
        number, offset, match = position.split(b":", 2)
        if not number.isdigit() or not offset.isdigit() or not match:
            raise ValueError("Invalid reference locator")
        yield Path(os.fsdecode(filename)), int(number), int(offset), match


def _matches(home: Path, stream):
    for path, records in groupby(_locations(stream), key=lambda record: record[0]):
        relative = path.relative_to(home)
        with directory_fd(str(path.parent)) as parent:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Expected a regular reference file")
            for _, number, offset, match in records:
                start = max(0, offset - CONTEXT)
                data = os.pread(source.fileno(), 2 * CONTEXT + len(match), start)
                left = offset - start
                right = left + len(match)
                # A transcoded match or a token crossing the window boundary
                # still protects every candidate with this basename.
                token = None
                line = b""
                if (data[left:right] == match
                        and (start == 0 or any(c in BOUNDARY for c in data[:left]))
                        and (start + len(data) == info.st_size or any(c in BOUNDARY for c in data[right:]))):
                    token = _token(data, left, right)
                    if ((start == 0 or b"\n" in data[:left])
                            and (start + len(data) == info.st_size or b"\n" in data[right:])):
                        line = data[data.rfind(b"\n", 0, left) + 1:].split(b"\n", 1)[0]
                yield path, f"{relative}:{number}", os.fsdecode(match).casefold(), token, line
            if os.fstat(fd).st_ctime_ns != info.st_ctime_ns or not os.path.samestat(info, path.lstat()):
                raise ValueError("Reference file changed during scan")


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


def _capture_result(record, target: Path) -> bool:
    return (isinstance(record, dict) and record.get("type") == "headless-screenshot-result"
            and record.get("status") == "ok" and record.get("path") == str(target))


def _mentions_capture(value, target: Path) -> bool:
    text = html.unescape(unquote(json.dumps(value, ensure_ascii=False)))
    return target.name.casefold() in text.casefold()


def _own_capture_receipt(target: Path) -> bool:
    receipt = target.with_name(target.name + CAPTURE_RECEIPT)
    try:
        with directory_fd(str(receipt.parent)) as parent:
            fd = os.open(receipt.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or info.st_nlink != 1 or info.st_size > 1024**2):
                    return False
                raw = stream.read(1024**2 + 1)
                if len(raw) > 1024**2 or os.fstat(fd).st_ctime_ns != info.st_ctime_ns:
                    return False
        record = json.loads(raw, object_pairs_hook=_unique)
        if (not isinstance(record, dict) or record.get("schemaVersion") != 1
                or not isinstance(record.get("requested"), dict)
                or not _capture_result(record.get("result"), target)):
            return False
        del record["result"]["path"]
        return not _mentions_capture(record, target)
    except (OSError, ValueError):
        return False


def _is_provenance(home: Path, referrer: Path, line: bytes, token: str, target: Path,
                   receipts: dict[Path, bool], *, exact: bool) -> bool:
    if target.relative_to(home).parts[0] != "repos" or referrer.parent != target.parent:
        return False
    suffix = referrer.name.removeprefix(target.name)
    if suffix not in (CAPTURE_RECEIPT, CAPTURE_STDOUT) or referrer.name != target.name + suffix:
        return False
    if target not in receipts:
        receipts[target] = _own_capture_receipt(target)
    if not receipts[target]:
        return False
    if suffix == CAPTURE_RECEIPT:
        return exact
    text = os.fsdecode(line).strip()
    if not exact:
        # The producer also logs its own separate run profile. Its directory
        # name shares the PNG basename but the path names a different output.
        return token.startswith(f"{target}.user-data/") and text == f"filesystem file: {token}"
    if text == f"filesystem file: {target}":
        return True
    try:
        record = json.loads(text, object_pairs_hook=_unique)
    except ValueError:
        return False
    if not _capture_result(record, target):
        return False
    del record["path"]
    return not _mentions_capture(record, target)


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
    receipts: dict[Path, bool] = {}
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
               "/usr/bin/rg", "--threads", "2", "--no-config", "--fixed-strings", "--ignore-case",
               "--with-filename", "--null", "--no-heading", "--color", "never",
               "--line-number", "--byte-offset", "--only-matching",
               "--hidden", "--no-ignore", "--text", *globs, "-f", "-", "--", *locations]
        # Inherit the lease through the exec chain so an interrupted parent
        # cannot release it while its bounded scan is still running.
        with subprocess.Popen(cmd, stdin=patterns, stdout=subprocess.PIPE,
                              start_new_session=True, pass_fds=(lease,)) as rg:
            assert rg.stdout is not None
            try:
                for referrer, locator, key, token, line in _matches(home, rg.stdout):
                    if key not in variants:
                        raise ValueError("Could not normalize a matched evidence basename")
                    candidates = set().union(*(names[name] for name in variants[key]))
                    if token is None or variants[key] != {Path(token).name.casefold()}:
                        targets, certainty = candidates, "ambiguous"
                    else:
                        targets, certainty = _targets(home, referrer, token, candidates)
                    for target in targets:
                        producer = bool(line and token) and _is_provenance(
                            home, referrer, line, token, target, receipts, exact=certainty == "exact")
                        kind = "provenance" if producer else certainty
                        hits = references[target.relative_to(home).as_posix()][kind]
                        if len(hits) < 8:
                            hits.add(locator)
            except BaseException:
                try:
                    os.killpg(rg.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                # A killed scan can keep its inherited descriptor open for a
                # moment. Unlock the shared lease so a retry can start at once.
                fcntl.flock(lease, fcntl.LOCK_UN)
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
