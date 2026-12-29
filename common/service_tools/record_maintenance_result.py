#!/usr/bin/env python3
"""Save how a maintenance service ended. systemd runs this after the service stops."""

from __future__ import annotations

import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from lib.maintenance_results import record_outcome


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("Usage: record_maintenance_result.py UNIT", file=sys.stderr)
        return 2
    try:
        record_outcome(argv[0], os.environ)
    except (OSError, ValueError) as exc:
        print(f"Maintenance result was not saved: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
