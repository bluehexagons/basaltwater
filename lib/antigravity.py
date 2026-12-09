"""Read the Antigravity CLI version without starting a provider session."""

from __future__ import annotations

import re


DISABLE_AUTO_UPDATE = "AGY_CLI_DISABLE_AUTO_UPDATE"
_VERSION_LINE = re.compile(
    r"(?:(?:agy|antigravity(?: cli)?)\s+)?v?"
    r"([0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?)",
    re.IGNORECASE | re.ASCII,
)


def parse_version(*streams: str | None) -> str | None:
    """Return the version line, ignoring shell banners and CLI warnings."""
    for stream in streams:
        for line in reversed((stream or "").splitlines()):
            if match := _VERSION_LINE.fullmatch(line.strip()):
                return match[1]
    return None
