"""Storage operations service and timer generation.

This module creates a unified systemd service and timer for all storage
operations (sync and scrub), replacing the previous model of individual
services per task.
"""

from __future__ import annotations

import os
import time
import shlex
from typing import Any

from lib.config import SetupConfig
from lib.setup_common import REMOTE_INSTALL_DIR
from lib.storage_routines import BACKGROUND_PROPERTIES
from lib.remote_utils import run, is_dry_run
from lib.unit_transaction import replace_units


SERVICE_NAME = "storage-ops"
SERVICE_FILE = f"/etc/systemd/system/{SERVICE_NAME}.service"
TIMER_FILE = f"/etc/systemd/system/{SERVICE_NAME}.timer"


def schedule_storage_ops_update(delay_minutes: int = 2) -> None:
    """Schedule a near-term storage operations run via systemd-run."""
    transient_unit_name = f"storage-ops-initial-update-{os.getpid()}-{int(time.time())}"
    result = run(
        [
            "systemd-run",
            "--collect",
            f"--unit={transient_unit_name}",
            "--on-active",
            f"{delay_minutes}m",
            "--property=Type=oneshot",
            "/usr/bin/systemctl",
            "start",
            f"{SERVICE_NAME}.service",
        ],
        check=False,
    )
    if result.returncode == 0:
        print(f"    ✓ Scheduled initial storage-ops run in ~{delay_minutes} minute(s)")
    else:
        print("    ⚠ Failed to schedule initial storage-ops run (hourly timer remains active)")
    print(f"    ℹ To trigger manually: systemctl start {SERVICE_NAME}.service")


def create_storage_ops_service(config: SetupConfig, **_kwargs: Any) -> None:
    """Create unified storage operations service and timer.

    This function creates a single systemd service and timer that will
    orchestrate all sync and scrub operations defined in the config.
    The service reads specs from machine state and executes them in order.
    """
    if not config.sync_specs and not config.backup_specs and not config.scrub_specs:
        print("  No storage operations configured, skipping unified service creation")
        return
    if is_dry_run():
        print("  [DRY-RUN] Skipping unified storage operations service creation")
        return

    print("\n  Creating unified storage operations service...")

    
    # Lock files are automatically cleaned up on reboot (stored in /run/lock tmpfs)
    # Don't remove them during service creation as they may belong to running operations

    # Create required directories
    os.makedirs("/var/lib/storage-ops", exist_ok=True)
    os.makedirs("/var/log/storage-ops", exist_ok=True)

    # Paths
    orchestrator_script = f"{REMOTE_INSTALL_DIR}/sync/service_tools/storage_ops.py"

    # Build service file content
    background = "\n".join(BACKGROUND_PROPERTIES)
    service_content = f"""[Unit]
Description=Unified storage operations (sync, scrub, parity)
After=local-fs.target network.target
Documentation=https://github.com/bluehexagons/basaltwater/blob/main/docs/storage/storage-operations.md

[Service]
Type=oneshot
User=root
Group=root
# The orchestrator validates mounts separately for each operation.
ExecStart=/usr/bin/python3 {shlex.quote(orchestrator_script)}
StandardOutput=journal
StandardError=journal
SyslogIdentifier=storage-ops
TimeoutStartSec=infinity
# Each rsync/PAR2 subprocess has its own deadline; later jobs must still run.
{background}

[Install]
WantedBy=multi-user.target
"""

    # Build timer file content - run hourly at :00
    timer_content = f"""[Unit]
Description=Timer for unified storage operations

[Timer]
OnCalendar=*-*-* *:00:00
Persistent=true
AccuracySec=1m
RandomizedDelaySec=30

[Install]
WantedBy=timers.target
"""

    replace_units(
        {os.path.basename(SERVICE_FILE): service_content, os.path.basename(TIMER_FILE): timer_content},
        activate=(f"{SERVICE_NAME}.timer",), unit_dir=os.path.dirname(SERVICE_FILE),
        preserve_unchanged=True,
    )

    print(f"    ✓ Storage operations timer started")
    print(f"    ℹ Run 'systemctl status {SERVICE_NAME}.timer' to check status")
