"""Fail2ban setup for managed authentication jails."""

from __future__ import annotations

import os
import re
import time

from lib.atomic_io import write_text_atomic
from lib.remote_utils import install_package, run
from lib.validation import validate_filesystem_path, validate_network_port


FAIL2BAN_FILTER_PATH = "/etc/fail2ban/filter.d/basaltwater-nginx-auth.conf"
FAIL2BAN_JAIL_DIR = "/etc/fail2ban/jail.d"
_JAIL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_JAIL_LIST_RE = re.compile(r"^(?:`-|\|-)[ \t]+Jail list:[ \t]*(.*)$", re.MULTILINE)
_STATUS_TIMEOUT_SECONDS = 2
_JAIL_START_TIMEOUT_SECONDS = 10


def _file_matches(path: str, expected: str) -> bool:
    try:
        with open(path, encoding="utf-8") as file_obj:
            return file_obj.read() == expected
    except OSError:
        return False


def _jails_loaded(jails: tuple[str, ...], *, timeout: float = _STATUS_TIMEOUT_SECONDS) -> bool:
    try:
        status = run("fail2ban-client status", check=False, capture_output=True, timeout=timeout)
    except TimeoutError:
        return False
    if status.returncode != 0:
        return False
    listed = _JAIL_LIST_RE.search(status.stdout or "")
    return listed is not None and set(jails).issubset(name.strip() for name in listed[1].split(","))


def reconcile_fail2ban_jails(jails: tuple[str, ...], *, config_changed: bool) -> None:
    """Keep healthy jails running and verify managed jails after a restart."""
    restart = config_changed
    if not restart:
        active = run("systemctl is-active fail2ban", check=False, capture_output=True)
        restart = active.returncode != 0 or (active.stdout or "").strip() != "active" or not _jails_loaded(jails)

    if restart:
        # Validate log sources and jail configuration before stopping the daemon.
        run("fail2ban-client -t")
    enabled = run("systemctl is-enabled fail2ban", check=False, capture_output=True)
    if enabled.returncode != 0 or (enabled.stdout or "").strip() != "enabled":
        run("systemctl enable fail2ban")
    if not restart:
        return

    run("systemctl restart fail2ban")
    # Type=simple can return from restart before the daemon loads its jails.
    deadline = time.monotonic() + _JAIL_START_TIMEOUT_SECONDS
    while (remaining := deadline - time.monotonic()) > 0:
        if _jails_loaded(jails, timeout=min(_STATUS_TIMEOUT_SECONDS, remaining)):
            return
        time.sleep(min(0.2, max(0, deadline - time.monotonic())))
    raise RuntimeError(
        f"Could not verify Fail2ban jails after restart: {', '.join(jails)}. "
        "Inspect fail2ban-client status and journalctl -u fail2ban."
    )


def configure_nginx_auth_failure_ban(
    jail_name: str, log_path: str, *, port: int | None = None
) -> None:
    """Ban clients that repeatedly reach an Nginx-managed auth failure log."""

    if not _JAIL_NAME_RE.fullmatch(jail_name):
        raise ValueError(f"Invalid authentication jail name: {jail_name}")
    validate_filesystem_path(log_path, must_exist=False)
    if os.path.dirname(log_path) != "/var/log/nginx":
        raise ValueError("Authentication failure logs must be under /var/log/nginx")
    if port is not None:
        validate_network_port(port, "Authentication listener port")
    if not install_package(
        "Fail2ban",
        "fail2ban",
        "apt-get install -y -qq fail2ban",
    ):
        raise RuntimeError("Fail2ban is required for authentication failure bans")

    filter_content = r"""# Managed by basaltwater
[Definition]
datepattern = {NONE}
failregex = ^<HOST> \[[^]]+\] basaltwater-auth-failure$
ignoreregex =
"""
    managed_jail = f"basaltwater-{jail_name}"
    jail_path = os.path.join(FAIL2BAN_JAIL_DIR, f"{managed_jail}.local")
    port_setting = f"port = {port}\n" if port is not None else ""
    jail_content = f"""# Managed by basaltwater
[{managed_jail}]
enabled = true
filter = basaltwater-nginx-auth
logpath = {log_path}
{port_setting}maxretry = 5
findtime = 10m
bantime = 1h
"""
    changed = False
    if not _file_matches(FAIL2BAN_FILTER_PATH, filter_content):
        write_text_atomic(FAIL2BAN_FILTER_PATH, filter_content, mode=0o644)
        changed = True
    if not _file_matches(jail_path, jail_content):
        write_text_atomic(jail_path, jail_content, mode=0o644)
        changed = True

    reconcile_fail2ban_jails((managed_jail,), config_changed=changed)
    print(f"  ✓ Fail2ban protects {jail_name} authentication (5 failures per 10 minutes)")


def remove_nginx_auth_failure_ban(jail_name: str) -> None:
    """Remove one managed jail and reload Fail2ban when it was installed."""

    if not _JAIL_NAME_RE.fullmatch(jail_name):
        raise ValueError(f"Invalid authentication jail name: {jail_name}")
    jail_path = os.path.join(FAIL2BAN_JAIL_DIR, f"basaltwater-{jail_name}.local")
    try:
        os.remove(jail_path)
    except FileNotFoundError:
        return
    reload_result = run(
        "fail2ban-client reload",
        check=False,
        capture_output=True,
    )
    if reload_result.returncode != 0:
        raise RuntimeError(f"Could not remove the {jail_name} authentication jail")


__all__ = [
    "configure_nginx_auth_failure_ban",
    "reconcile_fail2ban_jails",
    "remove_nginx_auth_failure_ban",
]
