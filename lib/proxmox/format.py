"""Render Proxmox sizes, times and checks for people."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional


def format_bytes(size: int) -> str:
    if size >= 1024 ** 3:
        return f"{size / 1024 ** 3:.1f} GiB"
    if size >= 1024 ** 2:
        return f"{size / 1024 ** 2:.0f} MiB"
    return f"{size / 1024:.0f} KiB"


def format_time(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def format_check(passed: Optional[bool]) -> str:
    """Describe a check whose result is None when it did not run."""
    if passed is None:
        return "skipped"
    return "ok" if passed else "fail"
