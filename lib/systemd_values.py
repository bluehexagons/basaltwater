"""Quote literal text for systemd unit files."""

from __future__ import annotations

from lib.validation import validate_no_control_characters


def quote_unit_value(value: str) -> str:
    """Quote one word so that systemd expands no specifiers in it."""
    validate_no_control_characters(value, "Systemd value")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'"{escaped}"'


def quote_exec_argument(value: str) -> str:
    """Quote one command argument, which systemd also searches for variables."""
    return quote_unit_value(value).replace("$", "$$")
