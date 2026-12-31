#!/usr/bin/env python3
"""Run the due live checks of the repositories that setup selected or this machine has."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, "/opt/basaltwater")

from lib.live_checks import AUTO, ScheduledChecks, default_root
from lib.notifications import load_notification_configs_from_state, send_notification_safe
from lib.setup_rules.agent_git import validate_live_check_repositories

# Networks and address updates need a moment after a boot.
SETTLE_SECONDS = 5 * 60


def notify(*, subject: str, message: str, failing: bool, dedup_key: str) -> bool:
    """Send one change; report whether a configured target took it."""
    targets = load_notification_configs_from_state()
    return bool(targets) and send_notification_safe(
        targets, subject=subject, job="live-checks", status="error" if failing else "good", message=message,
        event_type="service.live_check", state="firing" if failing else "resolved", dedup_key=dedup_key,
        delivery_policy="signal",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repositories", nargs="+", metavar="GIT_URL|auto")
    parser.add_argument("--workspace", type=Path, default=Path.home() / "repos", help="Where auto looks for checkouts")
    args = parser.parse_args()
    try:
        validate_live_check_repositories(args.repositories)
    except ValueError as exc:
        parser.error(str(exc))
    if float(Path("/proc/uptime").read_text().split()[0]) < SETTLE_SECONDS:
        return 0
    # A failed check is a report about the project, not a failure of this job.
    urls = [url for url in args.repositories if url != AUTO]
    workspace = args.workspace if AUTO in args.repositories else None
    for line in ScheduledChecks(default_root(), notify).run(urls, workspace):
        print(line, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
