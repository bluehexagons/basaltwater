#!/usr/bin/env python3
"""Recover a reboot drain, or settle and release interrupted build work."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

if not sys.flags.isolated or os.geteuid() != 0:
    raise SystemExit("Build capacity recovery requires isolated root Python")
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from lib.maintenance_lock import maintenance_lock, recover_reboot_drain
from lib.builds.coordinator import arm_interrupted_lease_recovery, settle_interrupted_build


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--arm-interrupted-lease", action="store_true",
                       help="authorize the next setup to recover a drained lease after reboot")
    modes.add_argument("--settle-interrupted-build", metavar="REQUEST_ID",
                       help="record a build whose worker died as uncertain and delete its scratch")
    args = parser.parse_args()
    try:
        with maintenance_lock(build_slot=False) as acquired:
            if (args.arm_interrupted_lease or args.settle_interrupted_build is not None) and not acquired:
                raise RuntimeError("Setup or maintenance still owns the setup lock")
            if args.settle_interrupted_build is not None:
                job = settle_interrupted_build(args.settle_interrupted_build)
                print(f"Build {job['request_id']} is recorded as {job['state']} and its scratch is gone. "
                      "It will not be retried. Next, use --arm-interrupted-lease.")
            elif args.arm_interrupted_lease:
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
