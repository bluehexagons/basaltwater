"""Reconcile a bounded retry worker for each account that sends events."""

from __future__ import annotations

import os
from pathlib import Path
import pwd
import stat

from lib.atomic_io import write_text_atomic
from lib.config import SetupConfig
from lib.machine_state import can_manage_system_services
from lib.remote_utils import is_dry_run, run
from lib.setup_directories import directory_fd
from lib.unit_transaction import replace_units
from lib.validators import validate_username

_NAME = "basaltwater-notify-retry"
_MARKER = "# Managed by Basaltwater notification delivery"


def units(*, desktop: bool, username: str) -> dict[str, str]:
    if not validate_username(username):
        raise ValueError("Invalid retry account")
    command = ("%h/.local/share/basaltwater/basaltwater.py" if desktop else "/opt/basaltwater/basaltwater.py")
    workers = {_NAME: ""}
    if not desktop and username != "root":
        workers[_NAME + "-user"] = f"User={username}\n"
    result = {}
    for name, user in workers.items():
        result[name + ".service"] = f"""{_MARKER}
[Unit]
Description=Retry pending Basaltwater notifications
ConditionPathExists={command}

[Service]
Type=oneshot
{user}ExecStart=/usr/bin/python3 -I {command} notify flush
UMask=0077
NoNewPrivileges=yes
TimeoutStartSec=8min
"""
        result[name + ".timer"] = f"""{_MARKER}
[Unit]
Description=Check pending Basaltwater notifications every five minutes

[Timer]
OnStartupSec=5min
OnUnitInactiveSec=5min
RandomizedDelaySec=30s

[Install]
WantedBy=timers.target
"""
    return result


def configure_notification_retry(config: SetupConfig) -> None:
    if is_dry_run() or config.dry_run or not can_manage_system_services(config.machine_type):
        return
    desktop = config.system_type == "agent_cachyos"
    files = units(desktop=desktop, username=config.username)
    timers = tuple(name for name in files if name.endswith(".timer"))
    if not desktop:
        replace_units(files, activate=timers, preserve_unchanged=True)
        return
    account = pwd.getpwuid(os.geteuid())
    if not account.pw_uid or account.pw_name != config.username:
        raise ValueError("Install the notification timer as the desktop account")
    path = Path(account.pw_dir) / ".config/systemd/user"
    with directory_fd(str(path), create=True, mode=0o700) as descriptor:
        info = os.fstat(descriptor)
        if info.st_uid != account.pw_uid or info.st_mode & 0o022:
            raise ValueError("Unsafe desktop systemd directory")
        for name in files:
            target = path / name
            if os.path.lexists(target):
                info = target.lstat()
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != account.pw_uid
                        or not target.read_text().startswith(_MARKER + "\n")):
                    raise ValueError("Refusing to overwrite unmanaged notification unit")
        for name, content in files.items():
            write_text_atomic(str(path / name), content, mode=0o644)
    run(["systemctl", "--user", "daemon-reload"])
    run(["systemctl", "--user", "enable", "--now", *timers])
