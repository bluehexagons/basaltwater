"""Rank local Basaltwater Markdown sections. Prints locations by default, or one JSON object."""

from __future__ import annotations

import argparse
from collections import Counter
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import stat
import sys

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT.name == "agent_skills" and ROOT.parent.name == "common"
FILLER = set("a an are can do does for from get how i in is my of on or see the to use what where which with".split())
WORDS = re.compile(r"[^\W_]+")
FLAG = re.compile(r"(?<![\w-])--?[a-zA-Z0-9][\w-]*")
HEADING = re.compile(r"^ {0,3}(#{1,6})\s+(.+)")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
BUNDLE = re.compile(r"basaltwater-[a-z0-9-]+")
INVENTORIES = (".basaltwater-files.json", ".basaltwater-windows-files.json")


def read(root: Path, relative: str, digest: str | None = None, *, owner_uid: int | None = None) -> str:
    """Open only ordinary files below this catalog, including on Windows."""
    path = root
    for part in relative.split("/"):
        if part in ("", ".", "..") or not re.fullmatch(r"[\w .-]+", part):
            raise ValueError
        path /= part
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError
    if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024:
        raise ValueError
    if owner_uid is not None and (info.st_uid != owner_uid or info.st_mode & 0o022):
        raise ValueError
    content = path.read_bytes()
    if digest is not None and sha256(content).hexdigest() != digest.lower():
        raise ValueError
    return content.decode("utf-8-sig").replace("\r\n", "\n")


def front_matter(text: str) -> str:
    """Mirror the installer's opening boundary without importing checkout modules."""
    if not text.startswith("---\n"):
        return ""
    rest = text[4:]
    boundary = re.search(r"(?m)^[ \t]*(?:---|\.\.\.|```|~~~).*", rest)
    if boundary is None or boundary.group().rstrip(" \t") != "---":
        return ""
    return rest[:boundary.start()]


def installed(bundle: Path, owner_uid: int | None):
    """Select recorded Markdown only. Personal additions never enter the index."""
    for name in INVENTORIES:
        if not (bundle / name).exists():
            continue
        windows = name == ".basaltwater-windows-files.json"
        record = {k.lower(): v for k, v in json.loads(read(bundle, name, owner_uid=owner_uid)).items()}
        # Linux inventories written before completion tracking had no flag.
        if type(record["version"]) is not int or record["version"] != 1:
            raise ValueError
        if record.get("complete", not windows) is not True or "pending" in record:
            raise ValueError
        files = {k.replace("\\", "/"): v for k, v in record["files"].items()}
        if not all(isinstance(d, str) and re.fullmatch("[a-fA-F0-9]{64}", d) for d in files.values()):
            raise ValueError
        expected = files["SKILL.md"] if windows else None
        entry = read(bundle, "SKILL.md", expected, owner_uid=owner_uid)
        header = front_matter(entry)
        if (re.findall(r"(?m)^name: (.*)$", header) != [bundle.name]
                or not re.search(r"(?m)^metadata:\n(?:  .*\n)*?  managed-by: basaltwater$", header)):
            raise ValueError
        yield bundle / "SKILL.md", entry
        for key, digest in files.items():
            if key.startswith("references/") and key.lower().endswith(".md"):
                yield bundle / key, read(bundle, key, digest, owner_uid=owner_uid)
        break


def documents(scope: str, skill: str | None, skipped: list[str]):
    if scope != "docs":
        owner_uid = None if SOURCE or os.name == "nt" else ROOT.stat().st_uid
        for bundle in sorted(ROOT.glob("basaltwater-*")):
            if not BUNDLE.fullmatch(bundle.name) or (skill and bundle.name != skill):
                continue
            try:
                info = bundle.lstat()
                if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    continue
                if SOURCE:
                    yield bundle / "SKILL.md", read(bundle, "SKILL.md")
                    for path in (bundle / "references").rglob("*"):
                        if path.suffix.lower() == ".md":
                            yield path, read(bundle, path.relative_to(bundle).as_posix())
                else:
                    if owner_uid is not None and info.st_uid != owner_uid:
                        raise ValueError
                    yield from list(installed(bundle, owner_uid))
            except (OSError, ValueError, KeyError, AttributeError, TypeError, RecursionError):
                skipped.append(bundle.name)
    if scope != "skills":
        repo = ROOT.parents[1]
        guides = [repo / "AGENTS.md", repo / "README.md", *(repo / "docs").rglob("*.md"),
                  *(repo / "web/config").glob("*.md")]
        for path in guides:
            relative = path.relative_to(repo)
            if any(part.startswith(".") for part in relative.parts):
                continue
            try:
                yield path, read(repo, relative.as_posix())
            except (OSError, ValueError):
                skipped.append(relative.as_posix())


def sections(text: str):
    """Keep line numbers and heading ancestry. A shell comment is not a heading."""
    lines = text.splitlines()
    start, fence = 0, ""
    header = text.startswith("---\n")
    headings = {}
    for i, line in enumerate(lines):
        if fence:
            if line.strip().startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
        elif marker := FENCE.match(line):
            fence = marker[1]
        elif heading := HEADING.match(line):
            if i > start and any(lines[start:i]) and not header:
                yield start + 1, i, list(headings.values()), lines[start:i]
            level = len(heading[1])
            headings = {k: v for k, v in headings.items() if k < level}
            headings[level] = heading[2]
            if not header:
                start = i
            header = False
    if lines:
        yield start + 1, len(lines), list(headings.values()), lines[start:]


def words(text: str, *, skip_filler: bool = False) -> set[str]:
    return {word[:-1] if len(word) >= 4 and word.endswith("s") and not word.endswith(("ss", "us", "os")) else word
            for word in WORDS.findall(text.casefold()) if not skip_filler or word not in FILLER}


def excerpt(line: str, terms: set[str], phrase: str) -> str:
    """Keep a match visible even near the end of a long Markdown table row."""
    line = line.strip()
    start = 0
    if len(line) > 180:
        folded = line.casefold()
        position = folded.find(phrase)
        if position < 0:
            position = min((folded.index(t) for t in terms if t in folded), default=0)
        start = min(len(line) - 180, max(0, position - 45))
    return line[start:start + 180]


def catalog(sources, skill):
    """Show entrypoints first. Within one bundle show its guides and their topics."""
    for path, text in sorted(sources, key=lambda item: item[0].as_posix()):
        bundle = ROOT / path.relative_to(ROOT).parts[0]
        entrypoint = bundle / "SKILL.md"
        if path == entrypoint:
            heading = bundle.name
            summary = next((line.removeprefix("description: ") for line in front_matter(text).splitlines()
                            if line.startswith("description: ")), "")
        elif skill:
            topics = [titles[-1] for _, _, titles, _ in sections(text) if titles]
            heading = topics[0] if topics else path.stem
            summary = " · ".join(topics[1:])
        else:
            continue
        yield dict(path=str(path), entrypoint=str(entrypoint), heading=heading[:180],
                   line=1, end_line=len(text.splitlines()), excerpt=summary[:180])


def rank(documents, terms: set[str], phrase: str, flags: set[str]) -> list[dict]:
    """Weight rare terms, then favor direct headings over incidental mentions."""
    candidates = []
    complete = []
    frequency = Counter()
    count = 0
    for path, text in documents:
        labels = terms & words(path.relative_to(ROOT if path.is_relative_to(ROOT) else ROOT.parents[1]).as_posix())
        for first, last, titles, lines in sections(text):
            count += 1
            # Keep example queries in the usage guide from answering themselves.
            lines = ["" if "scripts/search.py" in line and "python" in line else line for line in lines]
            content = "\n".join(lines)
            if flags and not flags.issubset(FLAG.findall(content)):
                continue
            content = content.casefold()
            if not any(term in content for term in terms):
                continue
            body = terms & words(content)
            if not body:
                continue
            title = terms & words(titles[-1]) if titles else set()
            context = labels | (terms & words(" ".join(titles[:-1])))
            frequency.update(body | context)
            matches = complete if body | context == terms else candidates
            matches.append((path, first, last, titles, lines, body, title, context))
    weights = {term: math.log((count + 1) / (frequency[term] + 1)) + 1 for term in terms}

    def score(found):
        return sum(weights[t] for t in sorted(found))

    # Prefer sections covering every term. Fall back to partial matches only
    # when necessary, before computing more expensive per-line excerpts.
    hits = []
    for path, first, last, titles, lines, body, title, context in complete or candidates:
        line = max(lines, key=lambda s: (len(flags.intersection(FLAG.findall(s))) if flags else 0,
                                         phrase in s.casefold(), score(terms & words(s))))
        priority = (len(body | context), phrase in line.casefold(),
                    score(body) + score(title) + 0.4 * score(context), score(terms & words(line)))
        entrypoint = None
        if path.is_relative_to(ROOT):
            entrypoint = str(ROOT / path.relative_to(ROOT).parts[0] / "SKILL.md")
        item = dict(path=str(path), line=first, end_line=last, match_line=first + lines.index(line),
                    entrypoint=entrypoint, heading=" / ".join(titles)[:180], excerpt=excerpt(line, terms, phrase),
                    partial=not complete)
        hits.append((priority, item))
    hits.sort(key=lambda hit: (tuple(-n for n in hit[0]), hit[1]["path"], hit[1]["line"]))
    return [item for _, item in hits]


def search(args) -> dict:
    query = " ".join(args.query).strip()
    flags = set(FLAG.findall(query))
    phrase = query.casefold()
    terms = words(phrase, skip_filler=not flags) or words(phrase)
    if args.list and (args.query or args.scope != "skills"):
        raise ValueError("Use --list without a query in the skills scope.")
    if (not args.list and not 1 <= len(terms) <= 16) or not 1 <= args.limit <= 20 or args.offset < 0:
        raise ValueError("Use 1–16 search terms, limit 1–20 and a nonnegative offset.")
    if args.skill is not None and args.scope != "skills":
        raise ValueError("--skill requires --scope skills.")
    if args.scope != "skills" and (not SOURCE or not (ROOT.parents[1] / "docs").is_dir()):
        raise ValueError("Use the script in a Basaltwater checkout to search operator docs.")
    skill = "basaltwater-" + args.skill.removeprefix("basaltwater-") if args.skill is not None else None
    if skill and not BUNDLE.fullmatch(skill):
        raise ValueError("Use a skill ID or short name.")
    skipped = []
    sources = list(documents(args.scope, skill, skipped))
    if not sources:
        raise OSError
    hits = list(catalog(sources, skill)) if args.list else rank(sources, terms, phrase, flags)
    end = args.offset + args.limit
    return dict(ok=True, schema_version=1, items=hits[args.offset:end], total=len(hits),
                next_offset=end if end < len(hits) else None, output_truncated=end < len(hits),
                files=len(sources), skipped=len(skipped), coverage_complete=not skipped)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("query", nargs="*", help="keywords, a quoted task or -- followed by exact flags")
    parser.add_argument("--list", action="store_true", help="list skills, or list one skill's guides with --skill")
    parser.add_argument("--scope", choices=("skills", "docs", "all"), default="skills",
                        help="search skills (default), repository docs or both")
    parser.add_argument("--skill", help="restrict skills to one ID or short name")
    parser.add_argument("--limit", type=int, default=5, help="results per page (1–20)")
    parser.add_argument("--offset", type=int, default=0, help="next_offset from a previous search")
    parser.add_argument("--json", action="store_true", help="print one object instead of text")
    args = parser.parse_args()
    code = 0
    try:
        result = search(args)
    except ValueError as exc:
        code = 2
        result = dict(ok=False, schema_version=1, issue="invalid_input", error=str(exc))
    except OSError:
        code = 1
        result = dict(ok=False, schema_version=1, issue="unavailable", error="No readable guides in this selection.")
    if args.json:
        print(json.dumps(result))
    elif code:
        print(result["error"], file=sys.stderr)
    else:
        for item in result["items"]:
            print(f"{item['path']}:{item['line']}-{item['end_line']}  {item['heading']}\n  {item['excerpt']}")
        label = ("guides" if args.skill else "skills") if args.list else "matching sections"
        print(f"{result['total']} {label} in {result['files']} files.")
        if result["items"] and result["items"][0].get("partial"):
            print("Partial matches only. Try fewer terms or a different phrase.")
        if result["skipped"]:
            print(f"Incomplete search. Skipped {result['skipped']} sources.")
        if result["output_truncated"]:
            print(f"Continue with --offset {result['next_offset']}")
    return code


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
