#!/usr/bin/env python3
"""Check local Markdown links in operator docs and shipped skills, without network I/O."""

from __future__ import annotations

from collections.abc import Iterator
import html
import os
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[1]
REPOSITORY_DOC_URL = "https://github.com/bluehexagons/basaltwater/blob/main/"
_LINK = re.compile(r"!?\[[^\[\]]*\]\(\s*(?:<([^>\n]+)>|([^\s)]+))(?:\s+[\"'][^\n]*?[\"'])?\s*\)")
_REFERENCE = re.compile(r"(?m)^ {0,3}\[[^\]\n]+\]:\s*(?:<([^>\n]+)>|(\S+))")
_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_COMMENT = re.compile(r"<!--.*?-->", re.S)
_INLINE_CODE = re.compile(r"(`+).*?\1", re.S)
_HEADING = re.compile(r"(?m)^ {0,3}#{1,6}\s+(.+?)(?:\s+#+)?\s*$")
_HEADING_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_HTML_TAG = re.compile(r"<[^>]+>")
_SLUG_STRIP = re.compile(r"[^\w\- ]")
_HTML_ANCHOR = re.compile(r"""\b(?:id|name)=["']([^"']+)["']""")
_NON_NEWLINE = re.compile(r"[^\n]")


def _blank(text: str) -> str:
    if "\n" not in text:
        return " " * len(text)
    return _NON_NEWLINE.sub(" ", text)


def _blank_line(line: str) -> str:
    if line.endswith("\n"):
        return " " * (len(line) - 1) + "\n"
    return " " * len(line)


def _is_closing_fence(line: str, fence_char: str, fence_len: int) -> bool:
    idx = 0
    limit = min(3, len(line))
    while idx < limit and line[idx] == " ":
        idx += 1
    start = idx
    length = len(line)
    while idx < length and line[idx] == fence_char:
        idx += 1
    if idx - start < fence_len:
        return False
    return idx == length or line[idx:].isspace()


def _prose(text: str) -> str:
    """Hide fenced examples and comments while preserving source line numbers."""
    if "```" not in text and "~~~" not in text:
        if "<!--" not in text:
            return text
        return _COMMENT.sub(lambda match: _blank(match[0]), text)
    lines: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in text.splitlines(keepends=True):
        if fence_len:
            lines.append(_blank_line(line))
            if _is_closing_fence(line, fence_char, fence_len):
                fence_len = 0
        elif line and line[0] in "`~ " and (marker := _FENCE_OPEN.match(line)):
            fence = marker[1]
            fence_char = fence[0]
            fence_len = len(fence)
            lines.append(_blank_line(line))
        else:
            lines.append(line)
    joined = "".join(lines)
    if "<!--" not in joined:
        return joined
    return _COMMENT.sub(lambda match: _blank(match[0]), joined)


def _anchors_from_prose(text: str) -> set[str]:
    anchors: set[str] = set()
    for match in _HEADING.finditer(text):
        raw_heading = match[1]
        if "[" in raw_heading:
            raw_heading = _HEADING_LINK.sub(r"\1", raw_heading)
        if "<" in raw_heading:
            raw_heading = _HTML_TAG.sub("", raw_heading)
        if "&" in raw_heading:
            raw_heading = html.unescape(raw_heading)
        slug = _SLUG_STRIP.sub("", raw_heading.lower()).replace(" ", "-")
        candidate = slug
        suffix = 0
        while candidate in anchors:
            suffix += 1
            candidate = f"{slug}-{suffix}"
        anchors.add(candidate)
    if "id=" in text or "name=" in text:
        anchors.update(_HTML_ANCHOR.findall(text))
    return anchors


def _anchors(text: str) -> set[str]:
    return _anchors_from_prose(_prose(text))


def documentation_paths(repository: Path) -> list[Path]:
    """Include root guides, documentation, config guides, and bundled skills."""
    return sorted({
        *repository.glob("*.md"),
        *(repository / "docs").rglob("*.md"),
        *(repository / "web" / "config").glob("*.md"),
        *(p for p in (repository / "common" / "agent_skills").rglob("*") if p.suffix.lower() == ".md" and p.is_file()),
    })


def _markdown_links_from_prose(prose: str) -> Iterator[tuple[int, str]]:
    text = _INLINE_CODE.sub(lambda match: _blank(match[0]), prose) if "`" in prose else prose
    for pattern in (_LINK, _REFERENCE):
        line_number = 1
        pos = 0
        for match in pattern.finditer(text):
            start = match.start()
            line_number += text.count("\n", pos, start)
            pos = start
            yield line_number, match[1] or match[2]


def markdown_links(text: str) -> Iterator[tuple[int, str]]:
    """Yield source lines and link targets outside examples and comments."""
    yield from _markdown_links_from_prose(_prose(text))


def _check_links_in_paths(repository: Path, docs: list[Path]) -> list[str]:
    repository = repository.resolve()
    repo_str = str(repository)
    repo_prefix = repo_str if repo_str.endswith(os.sep) else repo_str + os.sep
    norm_repo = os.path.normcase(repo_str) if os.name == "nt" else repo_str
    norm_prefix = os.path.normcase(repo_prefix) if os.name == "nt" else repo_prefix
    errors: list[str] = []
    prose_cache: dict[str, str] = {}
    anchor_cache: dict[str, set[str]] = {}
    target_cache: dict[str, tuple[str, bool, bool, bool]] = {}

    for source in docs:
        source_real = os.path.realpath(str(source))
        prose = prose_cache.get(source_real)
        if prose is None:
            prose = _prose(source.read_text(encoding="utf-8"))
            prose_cache[source_real] = prose
        source_rel = os.path.relpath(source_real, repo_str).replace(os.sep, "/")
        source_parent = os.path.dirname(source_real)
        for line_number, original in _markdown_links_from_prose(prose):
            target = original
            base_dir = source_parent
            if target.startswith(REPOSITORY_DOC_URL):
                target = target[len(REPOSITORY_DOC_URL):]
                base_dir = repo_str
            parsed = urlsplit(target)
            if parsed.scheme or parsed.netloc or parsed.path.startswith("/"):
                continue  # External URLs and illustrative absolute artifact paths.
            if parsed.path:
                norm_target = os.path.normpath(os.path.join(base_dir, unquote(parsed.path)))
                cached = target_cache.get(norm_target)
                if cached is None:
                    dest_real = os.path.realpath(norm_target)
                    dest_key = os.path.normcase(dest_real) if os.name == "nt" else dest_real
                    within = dest_key == norm_repo or dest_key.startswith(norm_prefix)
                    exists = within and os.path.exists(dest_real)
                    is_file = exists and os.path.isfile(dest_real)
                    cached = (dest_real, within, exists, is_file)
                    target_cache[norm_target] = cached
                dest_real, within, exists, is_file = cached
            else:
                dest_real = source_real
                within = True
                exists = True
                is_file = True
            if not within or not exists:
                errors.append(f"{source_rel}:{line_number}: missing local path: {original}")
            elif parsed.fragment and is_file and os.path.splitext(dest_real)[1].lower() in {".md", ".html"}:
                anchors = anchor_cache.get(dest_real)
                if anchors is None:
                    dest_prose = prose_cache.get(dest_real)
                    if dest_prose is None:
                        with open(dest_real, encoding="utf-8") as stream:
                            dest_prose = _prose(stream.read())
                        prose_cache[dest_real] = dest_prose
                    anchors = _anchors_from_prose(dest_prose)
                    anchor_cache[dest_real] = anchors
                if unquote(parsed.fragment) not in anchors:
                    errors.append(f"{source_rel}:{line_number}: missing heading or anchor: {original}")
    return errors


def check_links(repository: Path) -> list[str]:
    """Return source locations for broken files or heading anchors in local links."""
    repository = repository.resolve()
    return _check_links_in_paths(repository, documentation_paths(repository))


def main() -> int:
    repository = ROOT.resolve()
    docs = documentation_paths(repository)
    errors = _check_links_in_paths(repository, docs)
    if errors:
        print("Documentation link check failed:\n" + "\n".join(errors))
        return 1
    print(f"Documentation link check passed ({len(docs)} Markdown files)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
