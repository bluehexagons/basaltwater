"""Describe finished commands in messages for an operator."""

from __future__ import annotations

import subprocess


def command_error(result: subprocess.CompletedProcess[str], default: str = "unknown error") -> str:
    """Return what a failed command reported: its error output, else its output."""
    return (result.stderr or "").strip() or (result.stdout or "").strip() or default
