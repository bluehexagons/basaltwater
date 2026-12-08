"""Install the storage-side publishing inbox receiver after Samba setup."""

from __future__ import annotations

import grp
import os
from pathlib import Path

from common.storage_steps import assert_declared_storage_mount
from lib.config import SetupConfig
from lib.machine_state import can_manage_system_services
from lib.orchestrator_bootstrap import SYSTEM_LAUNCHER_DIR, install_launcher
from lib.publishing_archive import _archive_destination
from lib.publishing_handoff_config import STATE_DIR, inbox_paths
from lib.remote_utils import is_dry_run, run
from lib.setup_directories import directory_fd
from lib.unit_transaction import replace_units, snapshot_unit_file
from lib.vm_storage import storage_mounts


SERVICE = "basaltwater-publishing-inbox.service"
TIMER = "basaltwater-publishing-inbox.timer"
_MARKER = "# Managed by Basaltwater publishing inbox\n"
_MANAGED_SCRIPT = "/opt/basaltwater/basaltwater.py"


def install_publishing_client(config: SetupConfig) -> None:
    """Expose the managed runtime to an ordinary build recipe."""
    if is_dry_run():
        return
    launcher = install_launcher(_MANAGED_SCRIPT, target_dir=SYSTEM_LAUNCHER_DIR)
    for command in ("submit", "build"):
        run([launcher, "publish", command, "--help"], capture_output=True, timeout=30)
    print(f"  ✓ Verified the publishing client for {config.username}")


def configure_publishing_inbox(config: SetupConfig) -> None:
    incoming, releases, group = config.publishing_inbox
    source, destination = inbox_paths(incoming, releases)
    state = source.parent / STATE_DIR
    if is_dry_run():
        print(f"  [DRY-RUN] Receive finished game builds into {releases}")
        return
    if not can_manage_system_services(config.machine_type):
        raise RuntimeError("The publishing inbox requires managed systemd services")
    for path in (*reversed(source.parent.parents), source.parent):
        with directory_fd(str(path)) as fd:
            info = os.fstat(fd)
            if info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError("Publishing storage requires root-owned ancestors writable only by root")
    mounts = storage_mounts(config)
    candidates = [mount.path for mount in mounts if source.parent.is_relative_to(mount.path)]
    if any(Path(mount.path).is_relative_to(source) or Path(mount.path).is_relative_to(destination)
           or Path(mount.path).is_relative_to(state) for mount in mounts):
        raise ValueError("Keep the inbox, release and state directories on the same VM data disk")
    mount = max(candidates, key=len, default="/")
    assert_declared_storage_mount(config, incoming)
    assert_declared_storage_mount(config, releases)
    gid = grp.getgrnam(group).gr_gid
    if gid == 0:
        raise ValueError("Select a non-root read group for retained builds")
    for name in (SERVICE, TIMER):
        previous = snapshot_unit_file("/etc/systemd/system/" + name)
        if previous is not None and not previous["content"].startswith(_MARKER):
            raise ValueError(f"Refusing unmanaged publishing inbox unit: {name}")
    with _archive_destination(releases, gid), _archive_destination(str(state), -1, private=True):
        pass

    disk_condition = f"ConditionPathIsMountPoint={mount}\n" if mount != "/" else ""
    service = f"""{_MARKER}[Unit]
Description=Receive completed Basaltwater game builds
RequiresMountsFor={source.parent}
{disk_condition}
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I -B {_MANAGED_SCRIPT} publish inbox-receive {incoming} {releases} {group} --mount {mount}
WorkingDirectory=/opt/basaltwater
UMask=0077
TimeoutStartSec=15min
NoNewPrivileges=true
PrivateTmp=true
PrivateDevices=true
ProtectHome=true
ProtectSystem=strict
ReadWritePaths={source.parent}
ProtectControlGroups=true
ProtectKernelModules=true
ProtectKernelTunables=true
RestrictAddressFamilies=AF_UNIX
"""
    timer = f"""{_MARKER}[Unit]
Description=Check for completed game builds

[Timer]
OnActiveSec=5s
OnCalendar=*-*-* *:*:00,30
AccuracySec=1s

[Install]
WantedBy=timers.target
"""
    replace_units({SERVICE: service, TIMER: timer}, activate=(TIMER,), deactivate=(TIMER, SERVICE))
