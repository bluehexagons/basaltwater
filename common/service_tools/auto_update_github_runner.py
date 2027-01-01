#!/usr/bin/env python3
"""Update the protected GitHub Actions runner application outside workflow jobs."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from lib.maintenance_lock import maintenance_lock, recover_reboot_drain
from web.github_runner_steps import update_github_runners


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments so --help and unexpected flags never update runners."""
    parser = argparse.ArgumentParser(
        description="Update the protected GitHub Actions runner application outside workflow jobs.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    if argv is not None:
        parse_args(argv)
    # The updater acquires the build slot at activation, after downloading.
    # A second flock on the same slot would make an idle runner look busy.
    with maintenance_lock(build_slot=False) as acquired:
        if acquired:
            # Boot recovery may have raced another setup lock owner.
            recover_reboot_drain()
            update_github_runners()
        else:
            print("GitHub runner update deferred while setup or maintenance is running")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
