#!/usr/bin/env python3
"""Collect this machine's renewed certificate from its control server."""

from __future__ import annotations

import argparse
import sys
import time

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, "/opt/basaltwater")

from lib.headscale.machine_certificate import collect


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments so --help and unexpected flags never collect certificates."""
    parser = argparse.ArgumentParser(
        description="Collect this machine's renewed certificate from its control server.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    if argv is not None:
        parse_args(argv)
    try:
        print(collect(now=time.time()))
    except (OSError, RuntimeError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
