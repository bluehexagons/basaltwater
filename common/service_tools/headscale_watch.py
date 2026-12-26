#!/usr/bin/env python3
"""Report problems with this Headscale server before devices lose access."""

from __future__ import annotations

import argparse
from dataclasses import asdict
from pathlib import Path
import sys
import time

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, "/opt/basaltwater")

from lib.atomic_io import write_json_atomic
from lib.headscale.server import ServerPaths
from lib.headscale.watch import REPORT, Problem, inspect, read_report
from lib.notifications import load_notification_configs_from_state, send_notification_safe
from lib.validators import validate_host

# A backup, upgrade or restart stops the server briefly. Look again before reporting.
CONFIRM_SECONDS = 90
# Services and the first address update need a moment after a boot.
SETTLE_SECONDS = 5 * 60
REMIND_SECONDS = 24 * 3600


def notify(problems: list[Problem], names: list[str]) -> bool:
    """Send the current state; report whether a configured target took it."""
    targets = load_notification_configs_from_state()
    return bool(targets) and send_notification_safe(
        targets, subject=f"Remote access needs attention: {names[0]}" if problems else f"Remote access recovered: {names[0]}",
        job="headscale-watch",
        status="error" if any(problem.severity == "error" for problem in problems) else "warning" if problems else "good",
        message="; ".join(problem.message for problem in problems) if problems else "Every check of the Headscale server passes again",
        event_type="network.headscale", state="firing" if problems else "resolved", dedup_key="headscale:server",
        delivery_policy="signal",
    )


def watch(names: list[str], *, managed_dns: bool, paths: ServerPaths = ServerPaths()) -> list[Problem]:
    problems = inspect(names, managed_dns=managed_dns, now=time.time(), paths=paths)
    if problems:
        time.sleep(CONFIRM_SECONDS)
        problems = inspect(names, managed_dns=managed_dns, now=time.time(), paths=paths)
    now = time.time()
    previous = read_report(paths)
    report = {"checked": now, "problems": [asdict(problem) for problem in problems],
              "notified": previous.get("notified", []), "notified_at": previous.get("notified_at", 0)}
    keys = [f"{problem.severity}:{problem.key}" for problem in problems]
    if (keys != report["notified"] or problems and now - report["notified_at"] >= REMIND_SECONDS) and notify(problems, names):
        report.update(notified=keys, notified_at=now)
    write_json_atomic(str(paths.private / REPORT), report, mode=0o600)
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--managed-dns", action="store_true")
    parser.add_argument("names", nargs="+", help="Public names, starting with the control name")
    args = parser.parse_args()
    if not all(map(validate_host, args.names)):
        parser.error("Invalid public name")
    if float(Path("/proc/uptime").read_text().split()[0]) < SETTLE_SECONDS:
        return 0
    for problem in watch(args.names, managed_dns=args.managed_dns):
        print(f"{problem.severity}: {problem.message}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
