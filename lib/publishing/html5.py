"""Check itch.io's default HTML5 limits and static entry point dependencies."""

from __future__ import annotations

import posixpath
import re
from urllib.parse import unquote

from lib.web_resources import PageFiles


INDEX_LIMIT = 2 * 1024 * 1024


def _local_path(url: str | None) -> str:
    value = (url or "").strip().replace("\\", "/")
    if value.startswith("//") or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", value):
        return ""
    return unquote(value.partition("#")[0].partition("?")[0])


def size_issues(sizes: dict[str, int]) -> list[str]:
    """Paths are relative to the prepared root, after any unwrapping."""
    problems = []
    if len(sizes) > 1000:
        problems.append(f"{len(sizes)} files exceed the 1,000 file limit")
    if sum(sizes.values()) > 500_000_000:
        problems.append("unpacked build exceeds 500 MB")
    if large := next((path for path, size in sizes.items() if size > 200_000_000), None):
        problems.append(f"{large!r} exceeds 200 MB")
    if long := next((path for path in sizes if len(path) > 240), None):
        problems.append(f"{long!r} exceeds 240 characters")

    return problems


def browser_issues(sizes: dict[str, int], index: bytes) -> list[str]:
    problems = size_issues(sizes)
    try:
        page = PageFiles(index.decode("utf-8-sig", errors="replace"), include_embeds=True)
    except (AssertionError, ValueError):
        return problems + ["cannot parse index.html"]
    base = _local_path(page.base)
    if page.base and not base and not page.base.startswith(("#", "?")):
        return problems  # External base. No local dependencies to resolve.
    if base.startswith("/"):
        return problems + ["use a relative base href in index.html"]
    directory = posixpath.dirname(base)
    folded = {name.casefold(): name for name in sizes}
    for url in dict.fromkeys(url for url, _ in page.links):
        path = _local_path(url)
        if not path:
            continue
        target = posixpath.normpath(posixpath.join(directory, path))
        if target.startswith("/") or target == ".." or target.startswith("../"):
            problems.append(f"use a relative path inside the build for {path[:240]!r}")
        elif target not in sizes or path.endswith("/"):
            match = folded.get(target.casefold())
            hint = f"wrong case, use {match!r}" if match else "missing from build"
            problems.append(f"index.html references {path[:240]!r} ({hint})")
        if len(problems) >= 10:
            break
    return problems
