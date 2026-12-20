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
FILLER = set(("a actually an are can could do does for from get how i in inside is my of on or please see "
              "should the to use using what where which why will with would").split())
WORDS = re.compile(r"[^\W_]+")
FLAG = re.compile(r"(?<![\w-])--?[a-zA-Z0-9][\w-]*")
HEADING = re.compile(r"^ {0,3}(#{1,6})\s+(.+)")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
BUNDLE = re.compile(r"basaltwater-[a-z0-9-]+")
INVENTORIES = (".basaltwater-files.json", ".basaltwater-windows-files.json")


def path_part(part: str) -> bool:
    return part not in ("", ".", "..") and re.fullmatch(r"[\w .-]+", part) is not None


def read(root: Path, relative: str, digest: str | None = None, *, owner_uid: int | None = None) -> str:
    """Open only ordinary files below this catalog, including on Windows."""
    path = root
    for part in relative.split("/"):
        if not path_part(part):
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
        if not os.path.lexists(bundle / name):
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


def documents(scope: str, skill: str | None, prefix: Path, skipped: list[str]):
    if scope != "docs":
        owner_uid = None if SOURCE or os.name == "nt" else ROOT.stat().st_uid
        for bundle in sorted(ROOT.glob("basaltwater-*")):
            if not BUNDLE.fullmatch(bundle.name) or (skill and bundle.name != skill):
                continue
            if not (bundle.is_relative_to(prefix) or prefix.is_relative_to(bundle)):
                continue
            try:
                info = bundle.lstat()
                if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ValueError
                if SOURCE:
                    for path in (bundle / "SKILL.md", *(bundle / "references").rglob("*")):
                        if path.is_relative_to(prefix) and path.suffix.lower() == ".md":
                            yield path, read(bundle, path.relative_to(bundle).as_posix())
                else:
                    if owner_uid is not None and info.st_uid != owner_uid:
                        raise ValueError
                    for path, content in list(installed(bundle, owner_uid)):
                        if path.is_relative_to(prefix):
                            yield path, content
            except (OSError, ValueError, KeyError, AttributeError, TypeError, RecursionError):
                skipped.append(bundle.name)
    if scope != "skills":
        repo = ROOT.parents[1]
        guides = [repo / "AGENTS.md", repo / "README.md", *(repo / "docs").rglob("*.md"),
                  *(repo / "web/config").glob("*.md")]
        for path in guides:
            if not path.is_relative_to(prefix):
                continue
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
    return {word[:-1] if len(word) >= 4 and word.endswith("s")
            and not word.endswith(("ss", "us", "os")) and word != "windows" else word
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


def catalog(sources, skill, *, include_guides: bool):
    """Show entrypoints first. Within one bundle show its guides and their topics."""
    for path, text in sorted(sources, key=lambda item: item[0].as_posix()):
        bundle = ROOT / path.relative_to(ROOT).parts[0]
        entrypoint = bundle / "SKILL.md"
        if path == entrypoint:
            heading = bundle.name
            summary = next((line.removeprefix("description: ") for line in front_matter(text).splitlines()
                            if line.startswith("description: ")), "")
        elif skill or include_guides:
            topics = [titles[-1] for _, _, titles, _ in sections(text) if titles]
            heading = topics[0] if topics else path.stem
            summary = " · ".join(topics[1:])
        else:
            continue
        yield dict(path=str(path), entrypoint=str(entrypoint), heading=heading[:180],
                   line=1, end_line=len(text.splitlines()), excerpt=summary[:180])


def rank(documents, terms: set[str], phrase: str, flags: set[str]) -> list[dict]:
    """Weight rare terms, with extra credit for headings and nearby matches."""
    candidates = []
    frequency = Counter()
    count = 0
    for path, text in documents:
        labels = terms & words(path.relative_to(ROOT if path.is_relative_to(ROOT) else ROOT.parents[1]).as_posix())
        for first, last, titles, lines in sections(text):
            # Keep example queries in the usage guide from answering themselves.
            lines = ["" if "scripts/search.py" in line and "python" in line else line for line in lines]
            if not any(line.strip() and not HEADING.match(line) for line in lines):
                continue
            count += 1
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
            candidates.append((path, first, last, titles, lines, body, title, context))
    weights = {term: math.log((count + 1) / (frequency[term] + 1)) + 1 for term in terms}

    def score(found):
        return sum(weights[t] for t in sorted(found))

    # A section spanning many topics can cover more terms than a focused guide.
    # Rank both so the focused guide remains visible, and report omitted terms.
    hits = []
    for path, first, last, titles, lines, body, title, context in candidates:
        line = max(lines, key=lambda s: (len(flags.intersection(FLAG.findall(s))) if flags else 0,
                                         phrase in s.casefold(), score(terms & words(s))))
        nearby = score(terms & words(line))
        title_score = score(title)
        if title == terms and words(titles[-1], skip_filler=not flags) == terms:
            title_score *= 1.5
        relevance = score(body) + 1.1 * title_score + 0.4 * score(context - body) + 1.2 * nearby
        missing = sorted(terms - (body | context))
        priority = (phrase in line.casefold(), relevance, -len(missing))
        entrypoint = None
        if path.is_relative_to(ROOT):
            entrypoint = str(ROOT / path.relative_to(ROOT).parts[0] / "SKILL.md")
        item = dict(path=str(path), line=first, end_line=last, match_line=first + lines.index(line),
                    entrypoint=entrypoint, heading=" / ".join(titles)[:180], excerpt=excerpt(line, terms, phrase),
                    partial=bool(missing), missing_terms=missing)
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
    prefix = ROOT.parents[1] if SOURCE else ROOT
    if args.path is not None:
        parts = args.path.replace("\\", "/").removeprefix("./").removesuffix("/").split("/")
        if not all(map(path_part, parts)):
            raise ValueError("Use a relative path from the checkout or installed skill catalog.")
        prefix = prefix.joinpath(*parts)
    skipped = []
    sources = list(documents(args.scope, skill, prefix, skipped))
    if not sources:
        raise OSError
    hits = list(catalog(sources, skill, include_guides=args.path is not None)) if args.list else rank(sources, terms, phrase, flags)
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
    parser.add_argument("--path", help="restrict to a file or directory relative to the checkout or installed catalog")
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
            if item.get("partial"):
                print(f"  Missing terms: {', '.join(item['missing_terms'])}")
        label = ("guides" if args.skill or args.path else "skills") if args.list else "matching sections"
        print(f"{result['total']} {label} in {result['files']} files.")
        if result["skipped"]:
            print(f"Incomplete search. Skipped {result['skipped']} sources.")
        if result["output_truncated"]:
            print(f"Continue with --offset {result['next_offset']}")
    return code


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
