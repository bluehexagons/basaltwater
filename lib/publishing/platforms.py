"""Conservative platform suggestions for operator-reviewed release archives."""

from __future__ import annotations

import re


_PLATFORMS = {
    "web": {"web", "html5", "wasm"},
    "windows": {"windows", "win", "win32", "win64"},
    "linux": {"linux"},
    "mac": {"mac", "macos", "osx", "darwin"},
    "android": {"android"},
}
_SPECIAL_PACKAGES = {"debug", "dedicated", "pdb", "sdk", "server", "source", "sources", "steam", "symbols"}


def _tokens(label: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", label.casefold()))


def _platforms(tokens: set[str]) -> set[str]:
    return {platform for platform, aliases in _PLATFORMS.items() if tokens & aliases}


def itch_browser_channel(destination: str) -> bool:
    return _platforms(_tokens(destination.partition(":")[2])) == {"web"}


def archive_role(name: str) -> str:
    """Recognize a conventional release filename without guessing an architecture."""
    tokens = _tokens(name)
    platforms = _platforms(tokens)
    if tokens & _SPECIAL_PACKAGES or len(platforms) != 1:
        return ""
    return ("demo-" if "demo" in tokens else "") + next(iter(platforms))


def archive_platforms(archives: list[str]) -> dict[str, list[str]]:
    results = {}
    for name in archives:
        if role := archive_role(name):
            results.setdefault(role, []).append(name)
    return results


def suggest_itch_archive(destination: str, archives: list[str], *, edition: str) -> str:
    """Preselect only an unambiguous filename that agrees with channel and edition."""
    _, _, channel = destination.partition(":")
    platforms = _platforms(_tokens(channel))
    if len(platforms) != 1:
        return ""
    demo = edition == "demo" or "demo" in _tokens(channel)
    role = ("demo-" if demo else "") + next(iter(platforms))
    matches = archive_platforms(archives).get(role, [])
    return matches[0] if len(matches) == 1 else ""
