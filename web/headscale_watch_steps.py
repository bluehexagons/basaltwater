"""Install or remove the recurring check of a managed Headscale server."""

from __future__ import annotations

from lib.config import SetupConfig
from lib.headscale.public_dns import public_names
from lib.maintenance_systemd import configure_maintenance_timer
from lib.remote_utils import is_dry_run
from lib.unit_transaction import remove_units, snapshot_unit_file

NAME = "basaltwater-headscale-watch"
SCRIPT = "/opt/basaltwater/common/service_tools/headscale_watch.py"


def configure_headscale_watch(config: SetupConfig) -> None:
    """A stopped server needs no check, and a failed install must be visible."""
    if config.headscale is None:
        return
    if not config.headscale:
        units = (f"{NAME}.timer", f"{NAME}.service")
        if not (config.dry_run or is_dry_run()) and any(snapshot_unit_file(f"/etc/systemd/system/{unit}") is not None for unit in units):
            remove_units(units)
        return
    if not configure_maintenance_timer(
        service_name=NAME, service_desc="Check the Headscale server", timer_desc="Check the Headscale server regularly",
        script_path=SCRIPT, script_args=(*(("--managed-dns",) if config.headscale_dns else ()), *public_names(config)),
        isolated_python=True, schedule="*:0/15", randomized_delay="2min", timeout="10min", persistent=False,
        check_name="Headscale", purpose="check",
    ):
        raise RuntimeError("The recurring Headscale check was not installed")
