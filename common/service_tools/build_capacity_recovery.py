#!/usr/bin/env python3
"""Recover a reboot drain or authorize recovery of an interrupted build lease."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

if not sys.flags.isolated or os.geteuid() != 0:
    raise SystemExit("Build capacity recovery requires isolated root Python")
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from lib.maintenance_lock import maintenance_lock, recover_reboot_drain
from lib.builds.coordinator import arm_interrupted_lease_recovery


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arm-interrupted-lease", action="store_true",
                        help="authorize the next setup to recover a drained lease after reboot")
    args = parser.parse_args()
    try:
        with maintenance_lock(build_slot=False) as acquired:
            if args.arm_interrupted_lease:
                if not acquired:
                    raise RuntimeError("Setup or maintenance still owns the setup lock")
                arm_interrupted_lease_recovery()
                print("Recovery armed. Reboot this builder, then rerun setup from the updated checkout.")
            elif acquired:
                recover_reboot_drain()
        return 0
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        print(f"Build capacity recovery stopped: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
