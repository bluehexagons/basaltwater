"""Steam branch names, the previous-release branch and opt-in version-line branches."""

from __future__ import annotations

import re

VERSION_BRANCHES = ("v{major}.{minor}.x", "{major}.{minor}.x")
PREVIOUS_BRANCH = "previous"
_NUMBER = r"(?:0|[1-9][0-9]{0,8})"
_LINE = rf"{_NUMBER}\.{_NUMBER}"
_VERSION = re.compile(rf"v?(?P<line>{_LINE})\.{_NUMBER}")
_BRANCH = re.compile(r"[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+)*")


def valid_branch(value: object) -> bool:
    return isinstance(value, str) and len(value) <= 64 and bool(_BRANCH.fullmatch(value))


def previous_branch(track: dict) -> str:
    """Return the branch that keeps the release before Default, or an empty string when it is off."""
    return track.get("previous_branch", PREVIOUS_BRANCH) if track.get("branch") == "default" else ""


def previous_policy(branch: str) -> dict:
    """Store only a departure from the standard branch, so saved tracks gain it without a change."""
    if branch and (not valid_branch(branch) or branch.lower() in {"default", "public"}):
        raise ValueError("Enter a branch for the previous release, such as previous.")
    return {} if branch == PREVIOUS_BRANCH else {"previous_branch": branch}


def version_policy(pattern: str, stable: str) -> dict:
    if pattern not in VERSION_BRANCHES:
        raise ValueError("Choose a supported version branch format, such as v{major}.{minor}.x.")
    if not isinstance(stable, str) or stable and not re.fullmatch(_LINE, stable):
        raise ValueError("Enter a stable version line like 1.10, without a patch number or prefix.")
    return {"version_branch": pattern, **({"stable_line": stable} if stable else {})}


def owns_version_branch(config: dict, branch: str) -> bool:
    pattern = config.get("version_branch")
    if not pattern:
        return False
    prefix = "v" if pattern.startswith("v") else ""
    return bool(re.fullmatch(rf"{prefix}{_LINE}\.x", branch, re.IGNORECASE))


def version_lines(config: dict, names) -> list[str]:
    """Sort recognized branches by numeric version, newest first."""
    return sorted((name for name in names if owns_version_branch(config, name)),
                  key=lambda name: tuple(map(int, name.lower().removeprefix("v").split(".")[:2])), reverse=True)


def version_target(config: dict, tag: str) -> str:
    if not config.get("version_branch"):
        return ""
    match = _VERSION.fullmatch(tag)
    if not match:
        raise ValueError("Steam version branches need a release tag like v1.2.3 or 1.2.3.")
    line = match["line"]
    if config.get("stable_line") and config["stable_line"] != line:
        raise ValueError(f"Default is limited to {config['stable_line']}.x. {tag} is outside that line.")
    major, minor = line.split(".")
    return config["version_branch"].format(major=major, minor=minor)
