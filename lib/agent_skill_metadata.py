"""Opening skill metadata shared by the installer and portable docs check."""

from __future__ import annotations

import re


# Also installed by windows/agent-skills.json. Keep platform-only guidance
# outside the set that can link freely across bundles.
UNIVERSAL_SKILLS = (
    "basaltwater-project-development",
    "basaltwater-frontend-design",
    "basaltwater-subagents",
    "basaltwater-pull-requests",
    "basaltwater-code-review",
    "basaltwater-catch-up",
    "basaltwater-docs",
)


def skill_front_matter(text: str) -> tuple[str, str]:
    """Return the opening header and body, or empty strings for an invalid header."""
    text = text.replace("\r\n", "\n")
    if not text.startswith("---\n"):
        return "", ""
    # Stop at the first boundary, even for an empty header. Never search past
    # a YAML document end or a fenced example for a later Markdown divider.
    rest = text[4:]
    boundary = re.search(r"(?m)^[ \t]*(?:---|\.\.\.|```|~~~).*", rest)
    if boundary is None or boundary.group().rstrip(" \t") != "---":
        return "", ""
    return rest[:boundary.start()], rest[boundary.end():].removeprefix("\n")


def has_managed_metadata(header: str) -> bool:
    """Recognize only the nested marker in the shipped metadata format."""
    return bool(re.search(r"(?m)^metadata:\n(?:  .*\n)*?  managed-by: basaltwater$", header))
