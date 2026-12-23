#!/usr/bin/env python3
"""Independent Debian T3 completion entry point; never print application data."""

from __future__ import annotations

import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from common.t3code_completion import CompletionError, complete


def record_readiness(tools: list[str]) -> int:
    """Run only in the service account after the final T3 invocation is ready."""
    from lib.agent.cli import AGENT_DOCTOR_TOOLS, inspect_agent_tools, inspect_host_readiness
    from lib.agent.readiness import record_agent_readiness
    from lib.t3code_readiness import inspect_t3code

    if not os.geteuid() or not tools or any(tool not in AGENT_DOCTOR_TOOLS for tool in tools):
        raise ValueError("Invalid readiness invocation")
    record = record_agent_readiness(
        inspect_agent_tools(tools), [inspect_host_readiness(), inspect_t3code()], trigger="t3_setup",
    )
    return 0 if record["healthy"] else 3


if __name__ == "__main__":
    try:
        if sys.argv[1:2] == ["--record-readiness"]:
            sys.exit(record_readiness(sys.argv[2:]))
        if len(sys.argv) != 4:
            raise ValueError("Invalid completion arguments")
        outcome = complete(sys.argv[1], int(sys.argv[2]), sys.argv[3])
    except Exception as exc:
        issue = exc.issue if isinstance(exc, CompletionError) else "completion_failed"
        print(f"T3 completion failed ({issue}); inspect the private receipt and managed user service.", file=sys.stderr)
        sys.exit(1)
    else:
        print(f"T3 completion {outcome}.", file=sys.stderr)
