"""Parse the two OpenCode CLI version formats used by managed setup."""

from __future__ import annotations

import re


MINIMUM_V2 = (2, 5, 1)


def opencode_version(output: str) -> tuple[int, int, int] | None:
    match = re.fullmatch(r"(?:opencode v)?([0-9]+)\.([0-9]+)\.([0-9]+)", output.strip())
    if not match:
        return None
    return int(match[1]), int(match[2]), int(match[3])
