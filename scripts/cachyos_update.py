#!/usr/bin/env python3
"""Standalone CachyOS updater with zero-edit pacman mirror verification and fallback.

Run directly from a repository checkout without installing or setting up Basaltwater:
    python3 scripts/cachyos_update.py --check-only
    python3 scripts/cachyos_update.py --dry-run
    python3 scripts/cachyos_update.py
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib.cachyos_pacman_fallback import run_standalone_cachyos_update


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cachyos_update.py",
        description=(
            "Check configured CachyOS pacman mirrors without modifying /etc/pacman.conf "
            "or /etc/pacman.d/*, bypass unhealthy mirrors via a temporary --config when "
            "needed, and run a full system upgrade."
        ),
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Verify configured mirrors and signed sync databases without running pacman",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Verify configured mirrors and show the pacman command without changing the system",
    )
    parser.add_argument(
        "--noconfirm",
        action="store_true",
        help="Pass --noconfirm to pacman for a non-interactive upgrade",
    )
    parser.add_argument(
        "--no-fallback",
        action="store_true",
        help="Skip temporary mirror fallback (with --check-only, check only each repo's primary mirror)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return run_standalone_cachyos_update(
        dry_run=args.dry_run,
        check_only=args.check_only,
        noconfirm=args.noconfirm,
        no_fallback=args.no_fallback,
    )


if __name__ == "__main__":
    raise SystemExit(main())
