#!/usr/bin/env python3
"""Update the protected GitHub Actions runner application outside workflow jobs."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from lib.maintenance_lock import maintenance_lock
from web.github_runner_steps import update_github_runners


def main() -> int:
    with maintenance_lock() as acquired:
        if acquired:
            update_github_runners()
        else:
            print("GitHub runner update deferred while setup or maintenance is running")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
