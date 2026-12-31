"""Schedule VM-local certificate renewal for managed HTTPS listeners."""

from __future__ import annotations

import os
import re

from common import godot_web_steps as web, web_panel_steps as panel
from common.service_tools import basaltwater_web as gateway
from lib.atomic_io import read_regular_file
from lib.config import SetupConfig
from lib.machine_state import can_manage_system_services
from lib.maintenance_systemd import configure_maintenance_timer
from lib.remote_utils import is_dry_run
from lib.unit_transaction import remove_units, snapshot_unit_file
from lib.validation import validate_network_port


UNIT = "basaltwater-web-certificate"


def managed_https_ports() -> list[int]:
    """Only consider enabled, generated server blocks using the local pair."""
    ports = set()
    for link, site, marker in (
        (web.GODOT_WEB_NGINX_LINK, web.GODOT_WEB_NGINX_SITE, web._NGINX_MARKER),
        (panel.WEB_PANEL_NGINX_LINK, panel.WEB_PANEL_NGINX_SITE, panel._NGINX_MARKER),
        (gateway.FORWARD_NGINX_LINK, gateway.FORWARD_NGINX_SITE, gateway._FORWARD_MARKER),
    ):
        if not os.path.islink(link) or os.path.realpath(link) != site:
            continue
        content = read_regular_file(site, max_bytes=4 * 1024 * 1024).decode()
        if not content.startswith(marker + "\n"):
            continue
        for block in content.split("\nserver {")[1:]:
            lines = {line.strip() for line in block.splitlines()}
            if f"ssl_certificate {web.GODOT_WEB_CERT};" not in lines:
                continue
            match = re.search(r"^ +listen ([0-9]+) ssl;$", block, re.MULTILINE)
            if not match or f"ssl_certificate_key {web.GODOT_WEB_KEY};" not in lines:
                raise RuntimeError(f"Unexpected managed HTTPS listener in {site}")
            ports.add(validate_network_port(int(match[1]), "HTTPS port"))
    return sorted(ports)


def configure_web_certificate_renewal(config: SetupConfig) -> None:
    """Reconcile the timer after setup has chosen the active certificate paths."""
    if config.dry_run or is_dry_run() or not can_manage_system_services(config.machine_type):
        return
    if not managed_https_ports():
        units = (f"{UNIT}.timer", f"{UNIT}.service")
        if any(snapshot_unit_file(f"/etc/systemd/system/{unit}") is not None for unit in units):
            remove_units(units)
        return
    if not configure_maintenance_timer(
        service_name=UNIT, service_desc="Renew the Basaltwater internal HTTPS certificate",
        timer_desc="Check the Basaltwater internal HTTPS certificate daily",
        script_path="/opt/basaltwater/common/service_tools/web_certificate_renewal.py",
        isolated_python=True, schedule="daily", randomized_delay="1h", timeout="5min",
        check_name="Internal HTTPS certificate", purpose="renewal",
    ):
        raise RuntimeError("Internal HTTPS certificate renewal was not scheduled")
