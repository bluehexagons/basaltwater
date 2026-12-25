"""Rank local Basaltwater Markdown sections. Prints locations by default, or one JSON object."""

from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import Counter
from functools import lru_cache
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
FILLER = set(("a actually an and any are can could do does for from get how i in inside is it me my need new not "
              "of old on only or please see should some that the this to use using want what when where which why "
              "will with would").split())
# Everyday words and the terms these guides use. A related word counts for less than the word itself.
RELATED = [set(group.split()) for group in (
    "disk storage space", "full space headroom", "upgrade update refresh", "clean cleanup prune remove delete",
    "screenshot capture image", "save keep retain capture", "output log", "login auth credential",
    "docker podman container", "slow pressure performance", "phone mobile device", "sudo privilege root",
    "key secret credential token", "deploy release publish", "undo rollback restore recover", "resume continue catch",
    "parallel subagent worker", "error fail failure", "server service", "site website page", "ci check workflow",
    "schedule recur timer", "note memory", "package software tool", "css style theme", "certificate trust ca tls")]
WORDS = re.compile(r"[^\W_]+")
LOGIN = re.compile(r"\b(?:log(?:ged|ging)?|sign(?:ed|ing)?)[ -]in\b")
FLAG = re.compile(r"(?<![\w-])--?[a-zA-Z0-9][\w-]*")
HEADING = re.compile(r"^ {0,3}(#{1,6})\s+(.+)")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
BUNDLE = re.compile(r"basaltwater-[a-z0-9-]+")
PATH_PART = re.compile(r"[\w .-]+")
HEX_SHA256 = re.compile(r"[a-fA-F0-9]{64}")
INVENTORIES = (".basaltwater-files.json", ".basaltwater-windows-files.json")
_EMPTY_SET: frozenset[str] = frozenset()


def path_part(part: str) -> bool:
    return part not in ("", ".", "..") and PATH_PART.fullmatch(part) is not None


def _path_key(path: Path) -> str:
    raw = str(path)
    return os.path.normcase(raw) if os.name == "nt" else raw


def _is_under(path: Path, base: Path) -> bool:
    """Fast equivalent of path.is_relative_to(base) for paths sharing a root."""
    p = _path_key(path)
    b = _path_key(base)
    if p == b:
        return True
    if not b.endswith(os.sep):
        b += os.sep
    return p.startswith(b)


def read(root: Path, relative: str, digest: str | None = None, *, owner_uid: int | None = None,
         verified_dirs: set[Path] | None = None) -> str:
    """Open only ordinary files below this catalog, including on Windows."""
    parts = relative.split("/")
    path = root
    last_index = len(parts) - 1
    info = None
    for idx, part in enumerate(parts):
        if not path_part(part):
            raise ValueError
        path /= part
        if idx < last_index and verified_dirs is not None and path in verified_dirs:
            continue
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError
        if idx < last_index and verified_dirs is not None:
            verified_dirs.add(path)
    if info is None or not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024:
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


def installed(bundle: Path, owner_uid: int | None, verified_dirs: set[Path] | None = None):
    """Select recorded Markdown only. Personal additions never enter the index."""
    for name in INVENTORIES:
        if not os.path.lexists(bundle / name):
            continue
        windows = name == ".basaltwater-windows-files.json"
        record = {k.lower(): v for k, v in json.loads(read(bundle, name, owner_uid=owner_uid,
                                                           verified_dirs=verified_dirs)).items()}
        # Linux inventories written before completion tracking had no flag.
        if type(record["version"]) is not int or record["version"] != 1:
            raise ValueError
        if record.get("complete", not windows) is not True or "pending" in record:
            raise ValueError
        files = {k.replace("\\", "/"): v for k, v in record["files"].items()}
        if not all(isinstance(d, str) and HEX_SHA256.fullmatch(d) for d in files.values()):
            raise ValueError
        expected = files["SKILL.md"] if windows else None
        entry = read(bundle, "SKILL.md", expected, owner_uid=owner_uid, verified_dirs=verified_dirs)
        header = front_matter(entry)
        if (re.findall(r"(?m)^name: (.*)$", header) != [bundle.name]
                or not re.search(r"(?m)^metadata:\n(?:  .*\n)*?  managed-by: basaltwater$", header)):
            raise ValueError
        yield bundle / "SKILL.md", entry
        for key, digest in files.items():
            if key.startswith("references/") and key.lower().endswith(".md"):
                yield bundle / key, read(bundle, key, digest, owner_uid=owner_uid, verified_dirs=verified_dirs)
        break


def documents(scope: str, skill: str | None, prefix: Path, skipped: list[str]):
    verified_dirs: set[Path] = set()
    if scope != "docs":
        owner_uid = None if SOURCE or os.name == "nt" else ROOT.stat().st_uid
        for bundle in sorted(ROOT.glob("basaltwater-*")):
            if not BUNDLE.fullmatch(bundle.name) or (skill and bundle.name != skill):
                continue
            if not (_is_under(bundle, prefix) or _is_under(prefix, bundle)):
                continue
            try:
                info = bundle.lstat()
                if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ValueError
                if SOURCE:
                    bundle_prefix = _path_key(bundle)
                    if not bundle_prefix.endswith(os.sep):
                        bundle_prefix += os.sep
                    refs_dir = bundle / "references"
                    candidates = [bundle / "SKILL.md"]
                    if refs_dir.is_dir():
                        candidates.extend(refs_dir.rglob("*"))
                    for path in candidates:
                        if path.suffix.lower() == ".md" and _is_under(path, prefix):
                            rel = str(path)[len(bundle_prefix):].replace("\\", "/")
                            yield path, read(bundle, rel, verified_dirs=verified_dirs)
                else:
                    if owner_uid is not None and info.st_uid != owner_uid:
                        raise ValueError
                    for path, content in list(installed(bundle, owner_uid, verified_dirs)):
                        if _is_under(path, prefix):
                            yield path, content
            except (OSError, ValueError, KeyError, AttributeError, TypeError, RecursionError):
                skipped.append(bundle.name)
    if scope != "skills":
        repo = ROOT.parents[1]
        repo_prefix = _path_key(repo)
        if not repo_prefix.endswith(os.sep):
            repo_prefix += os.sep
        guides = [repo / "AGENTS.md", repo / "README.md", *(repo / "docs").rglob("*.md"),
                  *(repo / "web/config").glob("*.md")]
        for path in guides:
            if not _is_under(path, prefix):
                continue
            rel_posix = str(path)[len(repo_prefix):].replace("\\", "/")
            if any(part.startswith(".") for part in rel_posix.split("/")):
                continue
            try:
                yield path, read(repo, rel_posix, verified_dirs=verified_dirs)
            except (OSError, ValueError):
                skipped.append(rel_posix)


def sections(text: str):
    """Keep line numbers and heading ancestry. A shell comment is not a heading."""
    lines = text.splitlines()
    start, fence = 0, ""
    header = text.startswith("---\n")
    headings = {}
    for i, line in enumerate(lines):
        if fence:
            stripped = line.strip()
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = ""
            continue
        if not line:
            continue
        first_char = line[0]
        if first_char in "`~ ":
            marker = FENCE.match(line)
            if marker:
                fence = marker[1]
                continue
            heading = HEADING.match(line) if first_char == " " else None
        elif first_char == "#":
            heading = HEADING.match(line)
        else:
            continue
        if heading is not None:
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


@lru_cache(maxsize=None)
def stem(word: str) -> str:
    """Join plain word forms, such as schedule, schedules, scheduled and scheduling."""
    if len(word) < 4 or word == "windows":
        return word
    if word.endswith("ies") and len(word) > 4:
        word = word[:-3] + "y"
    elif word.endswith("s") and not word.endswith(("ss", "us", "os", "is")):
        word = word[:-1]
    for suffix in ("ing", "ed"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            word = word[:-len(suffix)]
            if word[-1] == word[-2] and word[-1] not in "ls":
                word = word[:-1]
            break
    return word[:-1] if len(word) >= 5 and word.endswith("e") else word


def words(text: str, *, skip_filler: bool = False) -> dict[str, str]:
    """Map each stem to the word that produced it."""
    text = LOGIN.sub("login", text.casefold())
    return {stem(word): word for word in WORDS.findall(text) if not skip_filler or word not in FILLER}


_RELATED_STEMS = tuple(frozenset(stem(word) for word in group) for group in RELATED)


@lru_cache(maxsize=None)
def related(term: str) -> frozenset[str]:
    result: set[str] = set()
    for group in _RELATED_STEMS:
        if term in group:
            result.update(group)
    result.discard(term)
    return frozenset(result)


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


def rank(documents, terms: dict[str, str], phrase: str, flags: set[str]) -> list[dict]:
    """Weight rare terms, with extra credit for headings, nearby matches and focused sections."""
    # Exact flags are looked up literally, so related words would only add noise.
    variants = {term: {term: 1.0} | ({} if flags else dict.fromkeys(related(term), 0.5)) for term in terms}
    wanted = {word for options in variants.values() for word in options}
    # A stem starts every form of its word, except that "policy" becomes "policies".
    starts = "|".join(re.escape(word.removesuffix("y")) for word in sorted(wanted))
    forms = re.compile(rf"(?<![^\W_])(?:{starts})[^\W_]*")
    has_login = "login" in wanted
    root_prefix = _path_key(ROOT)
    if not root_prefix.endswith(os.sep):
        root_prefix += os.sep
    repo_root = ROOT.parents[1]
    repo_prefix = _path_key(repo_root)
    if not repo_prefix.endswith(os.sep):
        repo_prefix += os.sep

    def mentions_folded(folded: str):
        if has_login:
            folded = LOGIN.sub("login", folded)
        found_words = forms.findall(folded)
        if not found_words:
            return _EMPTY_SET
        return wanted.intersection(map(stem, found_words))

    def mentions(text: str):
        return mentions_folded(text.casefold())

    candidates = []
    frequency = Counter()
    count = length = 0
    for path, text in documents:
        path_str = str(path)
        path_key = os.path.normcase(path_str) if os.name == "nt" else path_str
        in_skills = path_key.startswith(root_prefix)
        rel_posix = path_str[len(root_prefix if in_skills else repo_prefix):].replace("\\", "/")
        rel_parts = rel_posix.split("/")
        is_plan = not in_skills and len(rel_parts) >= 2 and rel_parts[0] == "docs" and rel_parts[1] == "plans"
        entrypoint = str(ROOT / rel_parts[0] / "SKILL.md") if in_skills else None
        labels = mentions(rel_posix)
        name = mentions(path.stem)
        has_search_example = "scripts/search.py" in text
        for first, last, titles, lines in sections(text):
            # Keep example queries in the usage guide from answering themselves.
            if has_search_example:
                lines = ["" if "scripts/search.py" in line and "python" in line else line for line in lines]
            if not any(line.strip() and not HEADING.match(line) for line in lines):
                continue
            content = "\n".join(lines)
            count += 1
            length += len(content)
            if flags and not flags.issubset(FLAG.findall(content)):
                continue
            size = len(content)
            content_folded = content.casefold()
            content_norm = LOGIN.sub("login", content_folded) if has_login else content_folded
            line_terms: dict[int, set[str]] = {}
            nl_positions: list[int] | None = None
            body_set: set[str] = set()
            for match in forms.finditer(content_norm):
                word = stem(match.group())
                if word not in wanted:
                    continue
                body_set.add(word)
                if nl_positions is None:
                    nl_positions = []
                    pos = content_norm.find("\n")
                    while pos != -1:
                        nl_positions.append(pos)
                        pos = content_norm.find("\n", pos + 1)
                idx = bisect_right(nl_positions, match.start()) if nl_positions else 0
                bucket = line_terms.get(idx)
                if bucket is None:
                    line_terms[idx] = {word}
                else:
                    bucket.add(word)
            if not body_set:
                continue
            title = mentions(titles[-1]) if titles else _EMPTY_SET
            context = labels | (mentions(" ".join(titles[:-1])) if len(titles) > 1 else _EMPTY_SET)
            frequency.update(body_set | context)
            has_phrase = phrase in content_folded
            folded_lines = content_folded.split("\n") if has_phrase else None
            candidates.append((path_str, entrypoint, is_plan, first, last, titles, lines, line_terms, folded_lines, size, body_set, title, name, context))
    weights = {term: math.log((count + 1) / (frequency[term] + 1)) + 1 for term in wanted}
    variant_scores = tuple(
        tuple((word, weights[word] * share) for word, share in options.items())
        for options in variants.values()
    )

    def score(found) -> float:
        if not found:
            return 0.0
        total = 0.0
        for options in variant_scores:
            best = 0.0
            for word, weighted in options:
                if word in found and weighted > best:
                    best = weighted
            total += best
        return total

    terms_keys = set(terms.keys())
    exact_bonus = 0.5 * score(terms)
    exact_lookup = bool(flags) or " " not in phrase
    # A section spanning many topics can cover more terms than a focused guide.
    # Rank both so the focused guide remains visible, and report omitted terms.
    hits = []
    for path_str, entrypoint, is_plan, first, last, titles, lines, line_terms, folded_lines, size, body, title, name, context in candidates:
        best_line = lines[0]
        best_idx = 0
        best_exact = False
        best_line_score = 0.0
        best_key = (-1, False, -1.0)
        if flags or folded_lines is not None:
            for idx, candidate_line in enumerate(lines):
                flag_hits = len(flags.intersection(FLAG.findall(candidate_line))) if (flags and "-" in candidate_line) else 0
                exact_line = (phrase in folded_lines[idx]) if folded_lines is not None else False
                matched = line_terms.get(idx)
                line_score = score(matched) if matched else 0.0
                key = (flag_hits, exact_line, line_score)
                if key > best_key:
                    best_key = key
                    best_line = candidate_line
                    best_idx = idx
                    best_exact = exact_line
                    best_line_score = line_score
        else:
            for idx, matched in line_terms.items():
                line_score = score(matched)
                if line_score > best_line_score:
                    best_line = lines[idx]
                    best_idx = idx
                    best_line_score = line_score
        title_score = score(title)
        if titles and title >= terms_keys and words(titles[-1], skip_filler=not flags).keys() == terms_keys:
            title_score *= 1.5
        # Long sections mention many words in passing. Very short ones earn no extra credit.
        focus = 1 / (0.4 + 0.6 * math.sqrt(max(0.5, size * count / length)))
        relevance = (score(body) * focus + 1.1 * title_score + 0.8 * score(name - title) + 0.4 * score(context - body)
                     + best_line_score)
        if best_exact:
            relevance += exact_bonus
        if is_plan:
            relevance *= 0.8  # Unfinished work, not current procedure.
        missing = sorted(terms[term] for term in terms_keys - (body | context))
        # A flag or file name is a lookup. Words in a task can sit together by chance.
        priority = (best_exact and exact_lookup, relevance, -len(missing))
        item = dict(path=path_str, line=first, end_line=last, match_line=first + best_idx,
                    entrypoint=entrypoint, heading=" / ".join(titles)[:180], excerpt=excerpt(best_line, wanted, phrase),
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
