#!/usr/bin/env python3
"""Keep the official Blender release current."""

from __future__ import annotations

import os
import sys
from logging import ERROR

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../.."))

from desktop.blender_steps import active_blender_release, install_or_update_blender_release
from lib.logging_utils import get_service_logger, log_event
from lib.notifications import load_notification_configs_from_state, send_notification_safe


logger = get_service_logger("auto_update_blender", "common", use_syslog=True)


def main() -> int:
    """Update an installed Blender. Leave a host without one alone."""
    notification_configs = load_notification_configs_from_state(logger)
    try:
        if active_blender_release() is None:
            log_event(logger, "Blender not installed, skipping update")
            return 0
        version, changed = install_or_update_blender_release()
    except Exception as exc:
        details = str(exc)
        log_event(logger, "Blender update failed", level=ERROR, stderr=details)
        send_notification_safe(
            notification_configs,
            subject="Error: Blender update failed",
            job="auto_update_blender",
            status="error",
            message="Failed to update Blender",
            details=details,
            logger=logger,
        )
        return 1

    if not changed:
        log_event(logger, "Blender already up to date", target_version=version)
        return 0

    log_event(logger, "Blender updated successfully", target_version=version)
    send_notification_safe(
        notification_configs,
        subject="Success: Blender updated",
        job="auto_update_blender",
        status="good",
        message=f"Blender updated to {version}",
        logger=logger,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
