"""Read the Antigravity CLI version without starting a provider session."""

from __future__ import annotations

import re


DISABLE_AUTO_UPDATE = "AGY_CLI_DISABLE_AUTO_UPDATE"
_VERSION_LINE = re.compile(
    r"(?P<label>(?:agy|antigravity(?: cli)?)\s+)?v?"
    r"(?P<version>[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?)",
    re.IGNORECASE | re.ASCII,
)


def parse_version(*streams: str | None) -> str | None:
    """Prefer labelled versions, breaking ties by stream order then last line."""
    bare_fallback: str | None = None
    for stream in streams:
        for line in reversed((stream or "").splitlines()):
            if match := _VERSION_LINE.fullmatch(line.strip()):
                if match["label"] is not None:
                    return match["version"]
                if bare_fallback is None:
                    bare_fallback = match["version"]
    return bare_fallback
