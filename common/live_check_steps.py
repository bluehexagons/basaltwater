"""Install or remove the scheduled live checks of selected repositories."""

from __future__ import annotations

from lib.config import SetupConfig
from lib.maintenance_systemd import configure_maintenance_timer
from lib.remote_utils import is_dry_run
from lib.unit_transaction import remove_units, snapshot_unit_file

NAME = "basaltwater-live-checks"
SCRIPT = "/opt/basaltwater/common/service_tools/live_checks.py"


def configure_live_checks(config: SetupConfig) -> None:
    """Each project's manifest holds its checks and intervals, so this rarely changes."""
    if config.live_checks is None:
        return
    if not config.live_checks:
        units = (f"{NAME}.timer", f"{NAME}.service")
        if not (config.dry_run or is_dry_run()) and any(
                snapshot_unit_file(f"/etc/systemd/system/{unit}") is not None for unit in units):
            remove_units(units)
            print("  ✓ Scheduled live checks removed")
        return
    from common.agent_steps import install_git_for_agent_repositories

    install_git_for_agent_repositories(config)
    workspace = ("--workspace", config.agent_workspace) if config.agent_workspace else ()
    if not configure_maintenance_timer(
        service_name=NAME, service_desc="Check the live services of selected projects",
        timer_desc="Check the live services of selected projects regularly",
        script_path=SCRIPT, script_args=(*config.live_checks, *workspace), isolated_python=True, user=config.username,
        schedule="*:0/15", randomized_delay="2min", timeout="6h", persistent=False,
        check_name="Live", purpose="checks",
    ):
        raise RuntimeError("The scheduled live checks were not installed")
