#!/usr/bin/env python3
"""Renew the certificates of enrolled machines and forget machines that left."""

from __future__ import annotations

import argparse
import sys
import time

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, "/opt/basaltwater")

from lib.headscale import certificate_issuer as issuer
from lib.headscale.admin import NativeAdmin


def enrolled_names() -> set[str] | None:
    """MagicDNS names of the enrolled machines; None while Headscale cannot tell."""
    adapter = NativeAdmin()
    try:
        adapter.verify()
        nodes = adapter.nodes()
    except (OSError, RuntimeError, ValueError):
        return None
    names = set()
    for node in nodes:
        try:
            names.add(issuer.machine_name(node, adapter.config["dns"]["base_domain"]))
        except issuer.IssueError:
            continue
    return names


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments so --help and unexpected flags never renew certificates."""
    parser = argparse.ArgumentParser(
        description="Renew the certificates of enrolled machines and forget machines that left.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    if argv is not None:
        parse_args(argv)
    outcomes = issuer.renew(enrolled_names(), now=time.time())
    for name, outcome in outcomes.items():
        print(f"{name}: {outcome}")
    return int(any(outcome.startswith("failed") for outcome in outcomes.values()))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
