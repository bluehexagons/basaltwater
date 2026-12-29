"""Build CachyOS maintenance events for saved desktop notification targets.

This module is called only after the maintenance worker has dropped privilege.
It deliberately accepts a bounded result object from its caller instead of
reading a privileged result file or following a user supplied path as root.
"""

from __future__ import annotations

import json
import hashlib
import os
import sys
import stat
import time
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../.."))

from lib.logging_utils import get_service_logger
from lib.notification_delivery import saved_targets
from lib.notifications import send_notification_safe


logger = get_service_logger("cachyos_maintenance_notifications", "common", use_syslog=True)
JOB = "cachyos_cleanup"


def _desktop_targets():
    """Load targets in the current desktop account; never run as root."""
    if os.geteuid() == 0:
        raise PermissionError("CachyOS maintenance notifications require the desktop account")
    return saved_targets()


def _bounded_items(value: Any, *, limit: int = 32) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    return [str(item)[:1000] for item in value[:limit]]


def notify_weekly_summary(summary: Mapping[str, Any]) -> bool:
    """Send the weekly outcome, including cleanup, space, warnings and pressure."""
    targets = _desktop_targets()
    if not targets:
        return True
    failures = _bounded_items(summary.get("failures"))
    warnings = _bounded_items(summary.get("warnings"))
    reclaimed = summary.get("reclaimed_bytes", 0)
    archives = summary.get("archive_count", 0)
    free_bytes = summary.get("free_bytes")
    user_reclaimed = summary.get("user_reclaimed_bytes", 0)
    evidence_archives = summary.get("development_archive_count", 0)
    evidence_bytes = summary.get("development_archive_bytes", 0)
    evidence_files = summary.get("development_evidence_files", 0)
    remaining_home = summary.get("remaining_home_free_bytes")
    pressure = summary.get("disk_pressure", False) is True
    reclaimed = reclaimed if isinstance(reclaimed, int) and reclaimed >= 0 else 0
    archives = archives if isinstance(archives, int) and archives >= 0 else 0
    user_reclaimed = user_reclaimed if isinstance(user_reclaimed, int) and user_reclaimed >= 0 else 0
    evidence_archives = evidence_archives if isinstance(evidence_archives, int) and evidence_archives >= 0 else 0
    evidence_bytes = evidence_bytes if isinstance(evidence_bytes, int) and evidence_bytes >= 0 else 0
    evidence_files = evidence_files if isinstance(evidence_files, int) and evidence_files >= 0 else 0
    remaining_home = remaining_home if isinstance(remaining_home, int) and remaining_home >= 0 else None
    free_bytes = free_bytes if isinstance(free_bytes, int) and free_bytes >= 0 else None
    status = "error" if failures else "warning" if warnings or pressure else "info"
    subject = {"error": "Error: CachyOS weekly maintenance failed",
               "warning": "Warning: CachyOS weekly maintenance needs attention",
               "info": "CachyOS weekly maintenance completed"}[status]
    message = f"Removed {reclaimed:,} bytes of package downloads, including {archives:,} package archives."
    if free_bytes is not None:
        message += f" Package-cache filesystem has {free_bytes:,} bytes free."
    if "user_reclaimed_bytes" in summary:
        message += (f" Estimated user-cache savings were {user_reclaimed:,} bytes."
                    f" Verified {evidence_files:,} evidence files in {evidence_archives:,} development archives "
                    f"({evidence_bytes:,} bytes) from the past seven days.")
    if remaining_home is not None:
        message += f" Remaining home-filesystem space: {remaining_home:,} bytes."
    details = "\n".join([*(f"Warning: {item}" for item in warnings),
                         *(f"Failure: {item}" for item in failures),
                         *(["Disk pressure remains after cleanup."] if pressure else [])]) or None
    return send_notification_safe(
        targets, subject=subject, job=JOB, status=status, message=message,
        details=details, logger=logger, event_type="maintenance.cachyos.cleanup",
        state="firing" if status != "info" else "resolved",
        dedup_key="cachyos:weekly-cleanup",
        actions=["Review the maintenance journal and free space if disk pressure remains."] if status != "info" else None,
        data={"schema_version": 1, "reclaimed_bytes": reclaimed, "archive_count": archives,
              "free_bytes": free_bytes, "disk_pressure": pressure,
              "user_reclaimed_bytes": user_reclaimed,
              "development_archive_count": evidence_archives,
              "development_archive_bytes": evidence_bytes,
              "development_evidence_files": evidence_files,
              "remaining_home_free_bytes": remaining_home,
              "user_space_measurement": summary.get("user_space_measurement"),
              "warnings": warnings, "failures": failures},
    )


def desktop_snapshot(*, capacity_only: bool = False) -> dict[str, int]:
    """Measure user-home free space and verified development evidence archives."""
    if os.geteuid() == 0:
        raise PermissionError("CachyOS maintenance snapshots require the desktop account")
    home = Path.home()
    capacity = os.statvfs(home)
    free_bytes = capacity.f_bavail * capacity.f_frsize
    if capacity_only:
        return {"home_free_bytes": free_bytes}
    root = home / "Archives" / "development"
    count = archive_bytes = evidence_files = 0
    inventory_deadline = time.monotonic() + 15
    try:
        root_info = root.lstat()
    except FileNotFoundError:
        return {"home_free_bytes": free_bytes, "development_archive_count": 0,
                "development_archive_bytes": 0, "development_evidence_files": 0}
    if not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid != os.getuid() or root_info.st_mode & 0o077:
        return {"home_free_bytes": free_bytes, "development_archive_count": 0,
                "development_archive_bytes": 0, "development_evidence_files": 0}
    for index, path in enumerate(root.iterdir(), 1):
        if index > 5000 or time.monotonic() >= inventory_deadline:
            break
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if (path.suffix != ".zip" or info.st_mtime < time.time() - 7 * 86400
                or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()):
            continue
        try:
            with zipfile.ZipFile(path) as archive:
                members = archive.infolist()
                if (len(members) > 25000 or len({member.filename for member in members}) != len(members)
                        or archive.getinfo("README.md").file_size > 1024**2
                        or archive.getinfo("manifest.json").file_size > 16 * 1024**2):
                    continue
                archive.read("README.md")
                manifest = json.loads(archive.read("manifest.json"))
                if not isinstance(manifest, dict):
                    continue
                evidence = 0
                valid = True
                expected_members = {"README.md", "manifest.json"}
                for name, record in manifest.items():
                    if not isinstance(name, str) or not isinstance(record, dict):
                        valid = False
                        break
                    action = record.get("action")
                    if action == "discard":
                        continue
                    digest = record.get("sha256")
                    if action not in {"highlight", "archive"} or not isinstance(digest, str) or len(digest) != 64:
                        valid = False
                        break
                    try:
                        member_name = f"{action}/{name}"
                        member = archive.open(member_name)
                    except KeyError:
                        valid = False
                        break
                    expected_members.add(member_name)
                    hasher = hashlib.sha256()
                    with member:
                        while block := member.read(1024 * 1024):
                            hasher.update(block)
                            if time.monotonic() >= inventory_deadline:
                                valid = False
                                break
                    if not valid:
                        break
                    if hasher.hexdigest() != digest:
                        valid = False
                        break
                    if (name.startswith((".local/state/game-testing/evidence/", "Pictures/basaltwater/desktop-"))
                            or name.startswith("repos/") and "/local-artifacts/projects/" in name):
                        evidence += 1
                if not valid:
                    continue
                if {member.filename for member in members} != expected_members:
                    continue
                if not evidence:
                    continue
        except (OSError, ValueError, KeyError, RuntimeError, zipfile.BadZipFile):
            continue
        count += 1
        archive_bytes += info.st_size
        evidence_files += evidence
    return {"home_free_bytes": free_bytes, "development_archive_count": count,
            "development_archive_bytes": archive_bytes, "development_evidence_files": evidence_files}


def main() -> int:
    """Read one JSON summary from stdin and deliver it as the desktop user."""
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", action="store_true", help="Print aggregate desktop measurements")
    parser.add_argument("--capacity-only", action="store_true", help="Measure free space without opening archives")
    args = parser.parse_args()
    try:
        if args.snapshot or args.capacity_only:
            print(json.dumps(desktop_snapshot(capacity_only=args.capacity_only), sort_keys=True))
            return 0
        summary = json.load(sys.stdin)
        if not isinstance(summary, dict):
            raise ValueError("maintenance summary must be an object")
        return 0 if notify_weekly_summary(summary) else 1
    except (OSError, ValueError, RuntimeError):
        logger.warning("CachyOS maintenance notification unavailable")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
