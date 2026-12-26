"""Schedule certificate renewal on a control server, and collection on its machines."""

from __future__ import annotations

import shutil

from lib.config import SetupConfig
from lib.headscale import machine_certificate
from lib.headscale.certificate_issuer import DIRECTORY
from lib.headscale.server import private_directory
from lib.maintenance_systemd import configure_maintenance_timer
from lib.remote_utils import is_dry_run
from lib.unit_transaction import remove_units, snapshot_unit_file

ISSUER = "basaltwater-headscale-certificates"
COLLECTOR = "basaltwater-machine-certificate"


def _remove_timer(name: str) -> None:
    units = (f"{name}.timer", f"{name}.service")
    if any(snapshot_unit_file(f"/etc/systemd/system/{unit}") is not None for unit in units):
        remove_units(units)


def configure_issuer(config: SetupConfig) -> None:
    """Certify enrolled machines through the server's managed DNS."""
    if config.headscale_certificates is None or config.dry_run or is_dry_run():
        return
    if not (config.headscale and config.headscale_certificates):
        _remove_timer(ISSUER)
        if config.headscale_certificates is False:
            shutil.rmtree(DIRECTORY, ignore_errors=True)
        return
    private_directory(DIRECTORY, mode=0o755)
    if not configure_maintenance_timer(
        service_name=ISSUER, service_desc="Renew certificates of enrolled machines",
        timer_desc="Renew certificates of enrolled machines every day",
        script_path="/opt/basaltwater/common/service_tools/headscale_certificates.py", isolated_python=True,
        schedule="daily", randomized_delay="4h", timeout="2h", check_name="Machine certificates", purpose="renewal",
    ):
        raise RuntimeError("Certificate renewal for enrolled machines was not scheduled")


def configure_collector(config: SetupConfig) -> None:
    """Keep an installed public certificate current; other machines need no timer."""
    if config.tailscale is None or config.dry_run or is_dry_run():
        return
    if not config.tailscale or machine_certificate.installed() is None:
        _remove_timer(COLLECTOR)
        return
    if not configure_maintenance_timer(
        service_name=COLLECTOR, service_desc="Collect this machine's renewed certificate",
        timer_desc="Collect this machine's renewed certificate every day",
        script_path="/opt/basaltwater/common/service_tools/machine_certificate.py", isolated_python=True,
        schedule="daily", randomized_delay="6h", timeout="5min", check_name="Machine certificate", purpose="renewal",
    ):
        raise RuntimeError("Certificate renewal for this machine was not scheduled")
