"""Static asset references shared by web builds, HTTP checks and browser archives."""

from __future__ import annotations

from collections.abc import Iterator
from html.parser import HTMLParser
import json
import re


# Consume comments and unrelated strings whole, including embedded SVGs.
_CSS_FILES = re.compile(r"""/\*.*?\*/|(?:@import\s+)?(?<![\w-])url\(\s*(?:"([^"]*)"|'([^']*)'|([^\s"')]+))\s*\)
    |@import\s+(?:"([^"]*)"|'([^']*)')|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'""",
    re.IGNORECASE | re.DOTALL | re.VERBOSE)
# A URL token can contain commas (including a data URI). A trailing comma or a
# comma after the descriptor separates candidates.
_SRCSET_URL = re.compile(r"([^\t\n\f\r ,][^\t\n\f\r ]*)(?:(?<=,)|[^,]*(?:,|$))")


def css_files(text: str) -> Iterator[tuple[str, str]]:
    """Yield URLs and preserve the stylesheet requirement on nested imports."""
    for match in _CSS_FILES.finditer(text):
        if match.lastindex:
            yield match[match.lastindex], "stylesheet" if match[0].lower().startswith("@import") else "asset"


def godot_files(text: str) -> Iterator[tuple[str, int]]:
    """Yield the engine and game files, with their sizes, that a Godot web page loads from its script."""
    # A custom page can rename the configuration, but the engine needs this key.
    if match := re.search(r'"fileSizes"\s*:\s*(?=\{)', text):
        try:
            sizes = json.JSONDecoder().raw_decode(text, match.end())[0]
        except (ValueError, RecursionError):
            return
        for name, size in sizes.items():
            if type(size) is int:
                yield name, size


class PageFiles(HTMLParser):
    """Extract references without fetching anything or executing page code."""

    def __init__(self, text: str, *, include_embeds: bool = False):
        super().__init__()
        self.base: str | None = None
        self.links: list[tuple[str, str]] = []
        self.include_embeds = include_embeds
        self._in_style = False
        self.feed(text)
        self.close()

    def handle_starttag(self, tag, attrs):
        values = {key: value for key, value in attrs if value is not None}
        if tag == "style":
            self._in_style = True
        elif tag == "base" and self.base is None:
            self.base = values.get("href")
        elif tag == "link":
            rel = set(values.get("rel", "").lower().split())
            kind = values.get("as", "").lower()
            if "stylesheet" in rel or ("preload" in rel and kind == "style"):
                self.links.append((values.get("href", ""), "stylesheet"))
            elif "modulepreload" in rel:
                self.links.append((values.get("href", ""), "module"))
            elif rel & {"icon", "preload", "apple-touch-icon", "manifest"} and (
                    self.include_embeds or kind not in ("fetch", "document")):
                self.links.append((values.get("href", ""), "asset"))
        elif tag in ("script", "img"):
            module = tag == "script" and values.get("type", "").strip().lower() == "module"
            self.links.append((values.get("src", ""), "module" if module else "asset"))
        if tag == "video":
            self.links.append((values.get("poster", ""), "asset"))
        if self.include_embeds and tag in {"audio", "video", "source", "track", "iframe", "embed", "input", "object"}:
            kind = "page" if tag == "iframe" else "embed"
            self.links.append((values.get("data" if tag == "object" else "src", ""), kind))
        if tag in ("img", "source", "link"):
            srcset = values.get("srcset", values.get("imagesrcset", ""))
            self.links.extend((match[1].rstrip(","), "asset") for match in _SRCSET_URL.finditer(srcset))
        if "style" in values:
            self.links.extend(css_files(values["style"]))

    def handle_endtag(self, tag):
        if tag == "style":
            self._in_style = False

    def handle_data(self, data):
        if self._in_style:
            self.links.extend(css_files(data))
