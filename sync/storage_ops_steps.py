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

from lib.backup_views import BACKUP_SOCKET
from lib.config import SetupConfig
from lib.setup_common import REMOTE_INSTALL_DIR
from lib.storage_routines import BACKGROUND_PROPERTIES
from lib.remote_utils import run, is_dry_run
from lib.unit_transaction import replace_units


SERVICE_NAME = "storage-ops"
SERVICE_FILE = f"/etc/systemd/system/{SERVICE_NAME}.service"
TIMER_FILE = f"/etc/systemd/system/{SERVICE_NAME}.timer"
BACKUP_ACCESS_NAME = "basaltwater-backups"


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


def _configure_backup_access() -> None:
    """Let the login user read and restore its backups without sudo."""
    socket_unit, service_unit = f"{BACKUP_ACCESS_NAME}.socket", f"{BACKUP_ACCESS_NAME}.service"
    documentation = "Documentation=https://github.com/bluehexagons/basaltwater/blob/main/docs/storage/backups.md"
    # Restarting the socket also stops a service that still runs the previous code.
    replace_units({
        socket_unit: f"""[Unit]
Description=Read-only access to backups
{documentation}

[Socket]
ListenStream={BACKUP_SOCKET}
# The service checks which account connects.
SocketMode=0666
RemoveOnStop=true

[Install]
WantedBy=sockets.target
""",
        service_unit: f"""[Unit]
Description=Read-only access to backups
PartOf={socket_unit}
{documentation}

[Service]
# Runs as root. With User=root, systemd would drop CAP_SETUID, which checking the login user's access needs.
ExecStart=/usr/bin/python3 -I {REMOTE_INSTALL_DIR}/sync/service_tools/backup_views.py
RuntimeDirectory={BACKUP_ACCESS_NAME}
RuntimeDirectoryMode=0700
UMask=0077
# Backups are mounted read-only where other processes cannot see them.
PrivateMounts=true
CapabilityBoundingSet=CAP_SYS_ADMIN CAP_DAC_READ_SEARCH CAP_SETUID CAP_SETGID
NoNewPrivileges=true
PrivateDevices=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=read-only
RestrictAddressFamilies=AF_UNIX
LimitCORE=0
""",
    }, activate=(socket_unit,), deactivate=(socket_unit,), unit_dir=os.path.dirname(SERVICE_FILE))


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
    if config.backup_specs:
        _configure_backup_access()

    print(f"    ✓ Storage operations timer started")
    print(f"    ℹ Run 'systemctl status {SERVICE_NAME}.timer' to check status")
