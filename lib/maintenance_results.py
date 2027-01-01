"""Keep each maintenance job's last result, so a reboot does not lose it.

systemd forgets how a service ended when the machine restarts. A recorder that
runs after every maintenance service saves the outcome. The job itself adds what
it freed and what it left for later, as its own account.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import os
import pwd
import re
import stat
import sys

from lib.atomic_io import read_json_file, write_json_atomic
from lib.validation import validate_filesystem_path


RESULTS_DIRECTORY = "/var/lib/basaltwater-maintenance-results"
RECORDER = "/opt/basaltwater/common/service_tools/record_maintenance_result.py"
USER_RESULTS_DIRECTORY = ".local/state/basaltwater/maintenance"
UNIT_VARIABLE = "BASALTWATER_MAINTENANCE_UNIT"
RESTART_UNIT = "auto-restart-if-needed"
RESTART_DECISIONS = {
    "not_required": "no reboot required",
    "kernel_review": "newer kernel without a reboot marker, review boot selection",
    "deferred": "restart check or reboot deferred",
    "scheduled": "reboot scheduled",
    "forced": "reboot scheduled after the force deadline",
    "schedule_failed": "reboot scheduling failed",
    "build_recovery_required": "build capacity needs administrator recovery",
    "state_unavailable": "saved state could not be read safely",
    "check_failed": "reboot check failed",
}
_MAX_BYTES = 16384
_MAX_DEFERRED = 24
_UNIT = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_RUN_ID = re.compile(r"[0-9a-f]{32}")
_WORD = re.compile(r"[A-Za-z0-9-]{1,32}")
_COMPLETED = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_report: ContextVar[dict | None] = ContextVar("maintenance_report", default=None)


def _unit(value: str) -> str:
    if not _UNIT.fullmatch(value):
        raise ValueError("Invalid maintenance unit")
    return value


def recorder_lines(unit: str) -> str:
    """Return the [Service] lines that save a unit's result after every run."""
    # "+" keeps root and the state directory available to services that run as
    # another user or in a sandbox. "-" keeps a failed save from failing the job.
    return (f"Environment={UNIT_VARIABLE}={_unit(unit)}\n"
            f"ExecStopPost=-+/usr/bin/python3 -I {RECORDER} {unit}\n")


def record_outcome(unit: str, environment: Mapping[str, str]) -> None:
    """Save how systemd says a service ended. Runs as root from ExecStopPost."""
    result, run_id = environment.get("SERVICE_RESULT", ""), environment.get("INVOCATION_ID", "")
    if not _WORD.fullmatch(result) or not _RUN_ID.fullmatch(run_id):
        raise ValueError("Maintenance outcome is unavailable")
    status = environment.get("EXIT_STATUS", "")
    # A failed start has no exit code. A killed job reports its signal instead.
    exited = environment.get("EXIT_CODE") == "exited" and re.fullmatch(r"[0-9]{1,3}", status)
    directory = validate_results_directory(create=True)
    write_json_atomic(os.path.join(directory, f"{_unit(unit)}.json"), {
        "run_id": run_id,
        "completed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "result": result,
        "exit_status": int(status) if exited else None,
        "signal": status if not exited and _WORD.fullmatch(status) else None,
    }, mode=0o644, max_bytes=_MAX_BYTES)


def validate_results_directory(*, create: bool = False) -> str:
    """Return the shared directory once only root can change it."""
    validate_filesystem_path(RESULTS_DIRECTORY)
    if create:
        try:
            os.mkdir(RESULTS_DIRECTORY)
            os.chmod(RESULTS_DIRECTORY, 0o755)  # The service's umask can be stricter.
        except FileExistsError:
            pass
    info = os.lstat(RESULTS_DIRECTORY)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError("Maintenance results directory is not controlled by root")
    return RESULTS_DIRECTORY


@contextmanager
def maintenance_report(unit: str, *, reclaims: bool = False) -> Iterator[None]:
    """Collect details while this unit's own service runs. Do nothing for setup or manual runs."""
    run_id = os.environ.get("INVOCATION_ID", "")
    if os.environ.get(UNIT_VARIABLE) != unit or not _RUN_ID.fullmatch(run_id):
        yield
        return
    report = {"run_id": run_id, "reclaimed_bytes": 0 if reclaims else None, "deferred": []}
    token = _report.set(report)
    try:
        yield
    finally:
        _report.reset(token)
        try:
            _save_report(_unit(unit), report)
        except (OSError, ValueError) as exc:
            print(f"Maintenance details were not saved: {exc}", file=sys.stderr)


def reporting() -> bool:
    """Return whether this run saves its details, so callers can skip extra measurements."""
    return _report.get() is not None


def note_reclaimed(size: int) -> None:
    """Add bytes that this run freed."""
    report = _report.get()
    if report is not None and size > 0:
        report["reclaimed_bytes"] = (report["reclaimed_bytes"] or 0) + size


def note_deferred(item: str, reason: str) -> None:
    """Record work left for a later run. Pass fixed words: support reports include them."""
    report = _report.get()
    entry = {"item": item[:80], "reason": " ".join(reason.split())[:200]}
    if report is not None and entry not in report["deferred"] and len(report["deferred"]) < _MAX_DEFERRED:
        report["deferred"].append(entry)


def note_restart_decision(decision: str) -> None:
    """Save only fixed restart outcomes in the public service report."""
    report = _report.get()
    if report is not None and decision in RESTART_DECISIONS:
        report["restart_decision"] = decision


def _report_path(unit: str, home: str | None) -> str:
    directory = RESULTS_DIRECTORY if home is None else os.path.join(home, USER_RESULTS_DIRECTORY)
    return os.path.join(directory, f"{unit}.report.json")


def _save_report(unit: str, report: dict) -> None:
    if os.geteuid() == 0:
        validate_results_directory(create=True)
        path, mode = _report_path(unit, None), 0o644
    else:
        path, mode = _report_path(unit, pwd.getpwuid(os.geteuid()).pw_dir), 0o600
    earlier = _read_report(path)
    if earlier is not None and earlier["run_id"] == report["run_id"]:
        # User cache maintenance runs Podman cleanup as a second process.
        sizes = [row["reclaimed_bytes"] for row in (earlier, report) if row["reclaimed_bytes"] is not None]
        deferred = [*earlier["deferred"], *(row for row in report["deferred"] if row not in earlier["deferred"])]
        report = {**report, "reclaimed_bytes": sum(sizes) if sizes else None, "deferred": deferred[:_MAX_DEFERRED]}
    write_json_atomic(path, report, mode=mode, max_bytes=_MAX_BYTES)


def _read(path: str) -> dict | None:
    try:
        record = read_json_file(path, max_bytes=_MAX_BYTES)
    except (OSError, ValueError):
        return None
    if (not isinstance(record, dict) or not isinstance(record.get("run_id"), str)
            or not _RUN_ID.fullmatch(record["run_id"])):
        return None
    return record


def _read_report(path: str) -> dict | None:
    record = _read(path)
    if record is None:
        return None
    size, deferred = record.get("reclaimed_bytes"), record.get("deferred")
    if size is not None and (type(size) is not int or size < 0) or not isinstance(deferred, list):
        return None
    rows = [{"item": row["item"][:80], "reason": row["reason"][:200]} for row in deferred[:_MAX_DEFERRED]
            if isinstance(row, dict) and isinstance(row.get("item"), str) and isinstance(row.get("reason"), str)]
    report = {"run_id": record["run_id"], "reclaimed_bytes": size, "deferred": rows}
    decision = record.get("restart_decision")
    if isinstance(decision, str) and decision in RESTART_DECISIONS:
        report["restart_decision"] = decision
    return report


def saved_result(unit: str, home: str) -> dict | None:
    """Return a job's last saved outcome with the details from the same run, if any."""
    try:
        path = os.path.join(validate_results_directory(), f"{_unit(unit)}.json")
    except (OSError, ValueError):
        return None
    record = _read(path)
    if (record is None or not isinstance(record.get("result"), str) or not _WORD.fullmatch(record["result"])
            or not isinstance(record.get("completed_at"), str) or not _COMPLETED.fullmatch(record["completed_at"])):
        return None
    status = record.get("exit_status")
    signal = record.get("signal")
    saved = {
        "run_id": record["run_id"], "completed_at": record["completed_at"], "result": record["result"],
        "exit_status": status if type(status) is int else None,
        "signal": signal if isinstance(signal, str) and _WORD.fullmatch(signal) else None,
        "reclaimed_bytes": None, "deferred": [],
    }
    # Only the root service can report a host reboot decision.
    locations = (None,) if unit == RESTART_UNIT else (None, home)
    for location in locations:
        report = _read_report(_report_path(unit, location))
        if report is not None and report["run_id"] == saved["run_id"]:
            return {**saved, **report}
    return saved
