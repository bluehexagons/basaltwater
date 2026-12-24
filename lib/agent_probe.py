"""Compatibility alias for in-flight pre-lib.agent Debian refreshes."""

from __future__ import annotations

from lib.agent.probe import (
    AGENT_SYSTEM_PATH,
    ProbeResult,
    run_check,
    run_probe,
    tool_path,
    tool_version,
)

__all__ = [
    "AGENT_SYSTEM_PATH",
    "ProbeResult",
    "run_check",
    "run_probe",
    "tool_path",
    "tool_version",
]
