"""Small advisory build reports carried by the publishing inbox."""

from __future__ import annotations

from contextlib import suppress
import os
from pathlib import Path
import re
import stat
import time

from lib.atomic_io import read_json_file, write_json_atomic
from lib.publishing_archive import _archive_destination
from lib.publishing_store import identifier
from lib.release_management import validate_release_tag

REPORT = ".publishing-build-status.json"
STALE_AFTER = 120
ACTIVE = {"building", "packaging", "recording"}
INBOX_STATES = {"building", "packaging", "submitted", "failed", "cancelled"}
RECEIVER_STATES = {"received", "rejected"}
ALL_STATES = INBOX_STATES | RECEIVER_STATES | {"completed", "recording"}
INBOX_REPORT = re.compile(r"build-status-([0-9a-f]{32})\.json")
OUTCOME_REPORT = re.compile(r"build-outcome-([0-9a-f]{32})\.json")
_FIELDS = {"schema", "job", "stream", "version", "state", "started", "updated"}


def validate_report(report: object, *, incoming: bool = False) -> dict:
    if (not isinstance(report, dict) or set(report) != _FIELDS
            or type(report["schema"]) is not int or report["schema"] != 1
            or not isinstance(report["job"], str) or not re.fullmatch(r"[0-9a-f]{32}", report["job"])
            or not isinstance(report["state"], str)
            or report["state"] not in (INBOX_STATES if incoming else ALL_STATES)
            or type(report["started"]) not in (int, float) or type(report["updated"]) not in (int, float)
            or not 0 < report["started"] <= report["updated"] <= time.time() + STALE_AFTER):
        raise ValueError("Invalid publishing build report")
    identifier(report["stream"])
    validate_release_tag(report["version"])
    return report


def read_report(fd: int, name: str = REPORT, *, incoming: bool = False) -> dict | None:
    try:
        return validate_report(read_json_file(name, dir_fd=fd, max_bytes=1024), incoming=incoming)
    except FileNotFoundError:
        return None


def store_report(report: dict, destination: Path, gid: int, disk: int) -> None:
    from lib.publishing_handoff import mount_id

    with _archive_destination(str(destination / report["stream"]), gid) as target_fd:
        if mount_id(target_fd) != disk:
            return
        write_latest_report(target_fd, REPORT, report, gid=gid)


def queue_outcome(state_fd: int, report: dict, state: str, destination: Path, gid: int, disk: int) -> None:
    """Keep the verified outcome in private state until it reaches the stream."""
    name = f"build-outcome-{report['job']}.json"
    outcome = report | {"state": state, "updated": max(time.time(), report["started"])}
    write_json_atomic(f"/proc/self/fd/{state_fd}/{name}", outcome)
    try:
        store_report(outcome, destination, gid, disk)
    except (OSError, RuntimeError):
        return
    except ValueError:
        pass
    with suppress(OSError):
        os.unlink(name, dir_fd=state_fd)


def write_latest_report(fd: int, name: str, report: dict, *, gid: int = -1) -> None:
    """Publish a report while the caller owns the destination directory lock."""
    try:
        previous = read_report(fd, name)
    except ValueError:
        previous = None
    if previous:
        key = (report["started"], report["job"])
        prior = (previous["started"], previous["job"])
        if key < prior:
            return
        if key == prior and report["state"] not in RECEIVER_STATES:
            if report["updated"] < previous["updated"] or previous["state"] not in ACTIVE:
                return
    write_json_atomic(f"/proc/self/fd/{fd}/{name}", report, mode=0o600 if gid == -1 else 0o640, gid=gid)


def _report_names(fd: int, *, claimed: bool = False) -> list[str]:
    # Only ordinary protocol files, with a per-pass bound on processed reports.
    names = []
    with os.scandir(fd) as entries:
        for entry in entries:
            if (claimed and OUTCOME_REPORT.fullmatch(entry.name)
                    or INBOX_REPORT.fullmatch(entry.name) and (claimed or entry.is_file(follow_symlinks=False))):
                names.append(entry.name)
                if len(names) == 128:
                    break
    return names


def receive_reports(inbox_fd: int, state_fd: int, destination: Path, gid: int, disk: int) -> None:
    """Claim each complete report before reading it and keep the latest job per stream."""
    failed = False
    for name in _report_names(inbox_fd):
        try:
            # Same receiver lock as ZIPs. Keep an unprocessed claim on restart.
            try:
                os.stat(name, dir_fd=state_fd, follow_symlinks=False)
            except FileNotFoundError:
                os.rename(name, name, src_dir_fd=inbox_fd, dst_dir_fd=state_fd)
                os.fsync(state_fd)
                os.fsync(inbox_fd)
        except FileNotFoundError:
            continue
        except OSError:
            failed = True
    for name in _report_names(state_fd, claimed=True):
        try:
            info = os.stat(name, dir_fd=state_fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                # A replaced inbox entry must not block the job's next report.
                os.rename(name, ".rejected-" + name, src_dir_fd=state_fd, dst_dir_fd=state_fd)
                continue
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                outcome = OUTCOME_REPORT.fullmatch(name)
                identity = outcome or INBOX_REPORT.fullmatch(name)
                report = read_report(state_fd, name, incoming=not outcome)
                if (report and identity and identity[1] == report["job"]
                        and (not outcome or report["state"] in RECEIVER_STATES)):
                    store_report(report, destination, gid, disk)
        except (FileNotFoundError, ValueError):
            # A nonconforming report cannot recover when retried.
            pass
        except (OSError, RuntimeError):
            # A failed or cancelled recipe has no later heartbeat to restore its report.
            failed = True
            continue
        with suppress(OSError):
            os.unlink(name, dir_fd=state_fd)
    if failed:
        raise OSError("Some publishing build reports could not be saved")
