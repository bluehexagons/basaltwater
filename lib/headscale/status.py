"""Summarize a managed Headscale server for its panel and its controller."""

from __future__ import annotations

from datetime import datetime

from lib.atomic_io import read_json_file
from lib.headscale.access import inspect_access
from lib.headscale.admin import NativeAdmin
from lib.headscale.certificate_issuer import DIRECTORY, registered
from lib.headscale.server import INSTALL_VERSION
from lib.headscale.watch import read_report
from lib.notifications import load_notification_configs_from_state


def _last_backup(path: str) -> int | None:
    try:
        return int(datetime.fromisoformat(read_json_file(path)["time"]).timestamp())
    except (OSError, ValueError, KeyError, TypeError):
        return None


def server_status(admin: NativeAdmin) -> dict:
    """Return display values only; times are Unix seconds, None when unknown."""
    report = read_report(admin.paths)
    return {
        "endpoint": admin.endpoint,
        "version": admin.version,
        "newest": INSTALL_VERSION,
        "access": inspect_access(admin)["mode"],
        "checked": int(report["checked"]) if "checked" in report else None,
        "problems": [{"severity": problem["severity"], "message": problem["message"]} for problem in report.get("problems", [])],
        "backup": _last_backup(str(admin.paths.private / "last-backup.json")),
        # None while the server issues none; otherwise the machines that have one.
        "certificates": len(registered()) if DIRECTORY.is_dir() else None,
        "alerts": bool(load_notification_configs_from_state()),
    }
