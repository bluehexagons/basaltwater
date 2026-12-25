#!/usr/bin/env python3
"""Export a sanitized, bounded auditd snapshot for the web panel."""

from __future__ import annotations

import argparse
import os
import re
import resource
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any


SOURCE_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
)
if SOURCE_ROOT not in sys.path:
    sys.path.insert(0, SOURCE_ROOT)

from common.web_panel_events import WEB_PANEL_AUDIT_SNAPSHOT
from lib.atomic_io import _fsync_directory, write_json_atomic
from lib.machine_state import can_manage_auditd
from lib.security_activity import (
    audit_record_has_unset_auid,
    is_routine_kernel_module_autoload,
    managed_maintenance_audit_windows,
    managed_setup_audit_windows,
)
from lib.types import JSONDict
from lib.validation import validate_filesystem_path


_AUDIT_KEYS = ("identity", "sudoers", "sshd_config", "modules", "privileged")
_CRITICAL_KEYS = frozenset(("identity", "sudoers", "sshd_config", "modules"))
_KEY_LABELS = {
    "identity": "Account database changed",
    "sudoers": "Administrator access policy changed",
    "sshd_config": "SSH server configuration changed",
    "modules": "Kernel module activity",
    "privileged": "Privileged command execution",
}
_MAX_COMMAND_OUTPUT_BYTES = 2 * 1024 * 1024
_MAX_COMMAND_ERROR_BYTES = 64 * 1024
_MAX_EVENTS = 100
_MAX_PRIVILEGED_EVENTS = 25
_MAX_VALUES = 10
_AUDIT_PATH = "/usr/sbin:/sbin:/usr/bin:/bin"
_AUDIT_LINE_TYPE = re.compile(r"^(?:node=\S+\s+)?type=(\w+)\s")
_CONFIG_CHANGE_RE = re.compile(r"\btype=CONFIG_CHANGE\b")
_AUDIT_STATUS_LINE_RE = re.compile(r"^([a-z_]+)\s+(\S+)$")
_AUDIT_RULE_KEY_RE = re.compile(r"(?:^|\s)(?:-k\s+|-F\s+key=)([A-Za-z0-9_.:-]+)")
_AUDIT_TS_EPOCH_RE = re.compile(r"\bmsg=audit\((\d+(?:\.\d+)?):")
_AUDIT_TS_LOCAL_RE = re.compile(
    r"\bmsg=audit\((\d{2}/\d{2}/\d{2}(?:\d{2})? \d{2}:\d{2}:\d{2})(?:\.\d+)?:\d+\)"
)


@lru_cache(maxsize=32)
def _field_pattern(field_name: str) -> re.Pattern[str]:
    return re.compile(rf'\b{re.escape(field_name)}=(?:"([^"]*)"|(\S+))')


def _audit_tool(name: str) -> str | None:
    """Find packaged audit commands even when the service PATH omits sbin."""

    return shutil.which(name, path=_AUDIT_PATH)


def _limit_output_file_size(limit: int = _MAX_COMMAND_OUTPUT_BYTES + 1) -> None:
    resource.setrlimit(
        resource.RLIMIT_FSIZE,
        (limit, limit),
    )


def _audit_applicable() -> bool:
    """Resolve whether this host's managed setup policy expects auditd."""

    policy = os.environ.get("BASALTWATER_AUDIT_APPLICABLE")
    if policy == "0":
        return False
    if policy == "1":
        return True
    return can_manage_auditd()


def _run_bounded(command: list[str], *, timeout: int, file_size_limit: int = _MAX_COMMAND_OUTPUT_BYTES + 1,
                 output_size_limit: int = _MAX_COMMAND_OUTPUT_BYTES,
                 env: dict[str, str] | None = None) -> tuple[int, str] | None:
    """Run a local audit command without allowing unbounded captured output."""

    try:
        with tempfile.TemporaryFile() as output_file:
            result = subprocess.run(
                command,
                check=False,
                stdin=subprocess.DEVNULL,
                stdout=output_file,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                env=env,
                preexec_fn=lambda: _limit_output_file_size(file_size_limit),
            )
            output_size = output_file.tell()
            output_file.seek(0)
            output = output_file.read(output_size_limit + 1).decode(
                "utf-8", errors="replace"
            )
    except (OSError, subprocess.SubprocessError):
        return None
    if output_size > output_size_limit:
        return None
    return result.returncode, output


def _run_bounded_with_stderr(
    command: list[str],
    *,
    timeout: int,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str] | None:
    """Run a local audit query with bounded stdout and stderr capture."""

    try:
        with (
            tempfile.TemporaryFile() as output_file,
            tempfile.TemporaryFile() as error_file,
        ):
            result = subprocess.run(
                command,
                check=False,
                stdin=subprocess.DEVNULL,
                stdout=output_file,
                stderr=error_file,
                timeout=timeout,
                env=env,
                preexec_fn=lambda: _limit_output_file_size(_MAX_COMMAND_OUTPUT_BYTES + 1),
            )
            output_size = output_file.tell()
            error_size = error_file.tell()
            output_file.seek(0)
            error_file.seek(0)
            output = output_file.read(_MAX_COMMAND_OUTPUT_BYTES + 1).decode(
                "utf-8", errors="replace"
            )
            error = error_file.read(_MAX_COMMAND_ERROR_BYTES + 1).decode(
                "utf-8", errors="replace"
            )
    except (OSError, subprocess.SubprocessError):
        return None
    if output_size > _MAX_COMMAND_OUTPUT_BYTES or error_size > _MAX_COMMAND_ERROR_BYTES:
        return None
    return result.returncode, output, error


def _audit_health() -> tuple[str, list[str]]:
    """Verify that auditd and every rule used by the panel are active."""

    auditctl = _audit_tool("auditctl")
    if not auditctl:
        return (
            "unavailable",
            ["auditctl is unavailable, so kernel audit coverage cannot be verified."],
        )
    audit_env = {**os.environ, "LC_ALL": "C"}
    status_result = _run_bounded([auditctl, "-s"], timeout=10, env=audit_env)
    if status_result is None or status_result[0] != 0:
        return (
            "unavailable",
            ["The kernel audit status could not be read."],
        )
    status_values = {
        match.group(1): match.group(2)
        for line in status_result[1].splitlines()
        if (match := _AUDIT_STATUS_LINE_RE.match(line.strip()))
    }
    if status_values.get("enabled") not in {"1", "2"}:
        return "unavailable", ["Kernel auditing is disabled."]
    try:
        daemon_pid = int(status_values.get("pid", "0"))
    except ValueError:
        daemon_pid = 0
    if daemon_pid <= 0:
        return "unavailable", ["auditd is not running."]

    rules_result = _run_bounded([auditctl, "-l"], timeout=10, env=audit_env)
    if rules_result is None or rules_result[0] != 0:
        return "degraded", ["The loaded audit rules could not be verified."]
    loaded_keys = set(_AUDIT_RULE_KEY_RE.findall(rules_result[1]))
    missing_keys = [key for key in _AUDIT_KEYS if key not in loaded_keys]
    if missing_keys:
        return (
            "degraded",
            ["Expected audit rules are not loaded: " + ", ".join(missing_keys) + "."],
        )
    return "ok", []


def _safe_values(record: str, field_name: str) -> list[str]:
    pattern = _field_pattern(field_name)
    values: list[str] = []
    for match in pattern.finditer(record):
        value = (match.group(1) or match.group(2) or "").strip()
        if (
            value
            and len(value) <= 512
            and not any(ord(character) < 32 for character in value)
            and value not in values
        ):
            values.append(value)
        if len(values) >= _MAX_VALUES:
            break
    return values


def _record_timestamp(record: str) -> datetime | None:
    match = _AUDIT_TS_EPOCH_RE.search(record)
    if match:
        try:
            return datetime.fromtimestamp(float(match.group(1)), timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    interpreted = _AUDIT_TS_LOCAL_RE.search(record)
    if not interpreted:
        return None
    try:
        value = interpreted.group(1)
        date_format = "%m/%d/%Y" if len(value) == 19 else "%m/%d/%y"
        local_time = datetime.strptime(
            value, f"{date_format} %H:%M:%S"
        ).astimezone()
    except ValueError:
        return None
    return local_time.astimezone(timezone.utc)


def _local_naive(value: datetime) -> datetime:
    """Return a datetime in the host timezone without timezone metadata."""

    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=None)
    return value.astimezone().replace(tzinfo=None)


def _timestamp_in_window(
    timestamp: datetime,
    windows: list[tuple[datetime, datetime]],
) -> bool:
    """Return whether an audit event occurred during managed setup."""

    local_timestamp = _local_naive(timestamp)
    return any(start <= local_timestamp <= end for start, end in windows)


def _parse_record(
    key: str,
    record: str,
    *,
    timestamp: datetime | None = None,
    config_change_checked: bool = False,
) -> JSONDict | None:
    if not config_change_checked and _CONFIG_CHANGE_RE.search(record):
        return None
    if timestamp is None:
        timestamp = _record_timestamp(record)
        if timestamp is None:
            return None
    event: JSONDict = {
        "key": key,
        "meaning": _KEY_LABELS[key],
        "severity": "warning" if key in _CRITICAL_KEYS else "info",
        "timestamp": timestamp.isoformat(timespec="seconds"),
    }
    path_source = record
    syscall_source = record
    if key == "modules":
        grouped: dict[str, list[str]] = {"PATH": [], "KERN_MODULE": [], "SYSCALL": []}
        for line in record.splitlines():
            match = _AUDIT_LINE_TYPE.match(line)
            if match and match[1] in grouped:
                grouped[match[1]].append(line)
        path_source = "\n".join(grouped["PATH"])
        syscall_source = "\n".join(grouped["SYSCALL"]) or record
        module_names = _safe_values("\n".join(grouped["KERN_MODULE"]), "name")
        if module_names:
            event["module_names"] = module_names
        outcomes_map = {"yes": "succeeded", "no": "failed"}
        outcomes = [
            outcomes_map[value]
            for value in _safe_values(syscall_source, "success")
            if value in outcomes_map
        ]
        if outcomes:
            event["outcomes"] = outcomes
        login_context = [
            "No audit login identity" if value in {"unset", "4294967295", "-1"} else value
            for value in _safe_values(syscall_source, "auid")
        ]
        if login_context:
            event["login_context"] = login_context
    for output_name, source, field_name in (
        ("paths", path_source, "name"),
        ("operations", syscall_source, "syscall"),
        ("executables", syscall_source, "exe"),
    ):
        values = _safe_values(source, field_name)
        if output_name == "paths":
            values = [value for value in values if value != "(null)"]
        if values:
            event[output_name] = values
    actors: list[str] = []
    for field_name in ("acct", "auid", "uid"):
        for value in _safe_values(syscall_source, field_name):
            if value not in actors:
                actors.append(value)
            if len(actors) >= _MAX_VALUES:
                break
    if actors:
        event["actors"] = actors
    return event


def collect_audit_snapshot(*, now: datetime | None = None) -> dict[str, Any]:
    """Collect the latest day of configured audit events without raw records."""

    generated = now or datetime.now(timezone.utc)
    snapshot: dict[str, Any] = {
        "version": 1,
        "generated_at": generated.isoformat(timespec="seconds"),
        "status": "ok",
        "issues": [],
        "events": [],
        "suppressed_setup_events": 0,
        "suppressed_maintenance_events": 0,
        "suppressed_routine_module_events": 0,
    }
    if not _audit_applicable():
        snapshot["status"] = "not_applicable"
        return snapshot
    ausearch = _audit_tool("ausearch")
    if not ausearch:
        snapshot["status"] = "unavailable"
        snapshot["issues"] = [
            "ausearch is unavailable, so audit events cannot be queried."
        ]
        return snapshot

    health_status, issues = _audit_health()
    snapshot["status"] = health_status
    snapshot["issues"] = issues
    if health_status == "unavailable":
        return snapshot

    local_generated = _local_naive(generated)
    since = local_generated - timedelta(hours=24)
    setup_windows = managed_setup_audit_windows(since, local_generated)
    maintenance_windows = managed_maintenance_audit_windows(since, local_generated)
    suppressed_setup_events = 0
    suppressed_maintenance_events = 0
    suppressed_routine_module_events = 0
    events: list[JSONDict] = []
    query_env = {**os.environ, "LC_ALL": "C"}
    for key in _AUDIT_KEYS:
        query_result = _run_bounded_with_stderr(
            [
                # ausearch parses dates using LC_TIME. C is always installed
                # and uses MM/DD/YY regardless of the host or service locale.
                ausearch,
                "--input-logs",
                "--start",
                since.strftime("%m/%d/%y"),
                since.strftime("%H:%M:%S"),
                "-k",
                key,
                "-i",
            ],
            timeout=20,
            env=query_env,
        )
        if query_result is not None and query_result[0] == 1:
            stderr_lines = [line.strip() for line in query_result[2].splitlines() if line.strip()]
            if stderr_lines == ["<no matches>"]:
                continue
            snapshot["status"] = "degraded"
            snapshot["issues"].append(
                f'The "{_KEY_LABELS[key]}" event query failed.'
            )
            continue
        if query_result is None or query_result[0] != 0:
            snapshot["status"] = "degraded"
            snapshot["issues"].append(
                f'The "{_KEY_LABELS[key]}" event query failed.'
            )
            continue
        output = query_result[1]
        for record in output.split("----"):
            if "type=" not in record:
                continue
            # ausearch -k also matches rule keys inside CONFIG_CHANGE records.
            # Those describe audit-rule edits, not execution of the keyed rule.
            if _CONFIG_CHANGE_RE.search(record):
                continue
            timestamp = _record_timestamp(record)
            if timestamp is None:
                continue
            if _timestamp_in_window(timestamp, setup_windows):
                suppressed_setup_events += 1
                continue
            if (
                maintenance_windows
                and audit_record_has_unset_auid(record)
                and _timestamp_in_window(timestamp, maintenance_windows)
            ):
                suppressed_maintenance_events += 1
                continue
            if key == "modules" and is_routine_kernel_module_autoload(record):
                suppressed_routine_module_events += 1
                continue
            event = _parse_record(key, record, timestamp=timestamp, config_change_checked=True)
            if event is not None:
                events.append(event)

    events.sort(key=lambda event: str(event.get("timestamp", "")), reverse=True)
    critical_events = [event for event in events if event.get("key") != "privileged"]
    privileged_events = [
        event for event in events if event.get("key") == "privileged"
    ][:_MAX_PRIVILEGED_EVENTS]
    retained_events = [*critical_events, *privileged_events]
    retained_events.sort(
        key=lambda event: str(event.get("timestamp", "")), reverse=True
    )
    snapshot["events"] = retained_events[:_MAX_EVENTS]
    snapshot["suppressed_setup_events"] = suppressed_setup_events
    snapshot["suppressed_maintenance_events"] = suppressed_maintenance_events
    snapshot["suppressed_routine_module_events"] = suppressed_routine_module_events
    return snapshot


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Export a sanitized auditd snapshot for the basaltwater web panel"
    )
    parser.add_argument("--output", default=WEB_PANEL_AUDIT_SNAPSHOT)
    return parser


def main() -> int:
    args = _parser().parse_args()
    validate_filesystem_path(args.output, must_exist=False)
    # Isolate mount/report reads from the audit collector with a deadline and
    # output cap. Failure replaces an old healthy snapshot with unavailable.
    from common.service_tools.web_panel_findings import MAX_CATALOG_BYTES
    from common.service_tools.web_panel_storage import MAX_BYTES
    import json
    output_dir = os.path.dirname(args.output) or "."
    os.makedirs(output_dir, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".storage-export-", dir=output_dir) as temporary:
        catalog_path = os.path.join(temporary, "findings.sqlite3")
        storage = _run_bounded([
            sys.executable, os.path.join(SOURCE_ROOT, "common/service_tools/web_panel_storage.py"),
            "--export", "--catalog", catalog_path,
        ], timeout=20, file_size_limit=MAX_CATALOG_BYTES, output_size_limit=MAX_BYTES)
        try:
            storage_snapshot = json.loads(storage[1]) if storage and storage[0] == 0 else {"available": False}
            if not isinstance(storage_snapshot, dict):
                raise ValueError("Invalid storage export")
            if storage_snapshot.get("catalog"):
                # Publish the immutable catalog first. Readers reject mismatched
                # generations during this short window or after interruption.
                os.chmod(catalog_path, 0o640)
                os.chown(catalog_path, -1, os.stat(output_dir).st_gid)
                with open(catalog_path, "rb") as stream:
                    os.fsync(stream.fileno())
                os.replace(catalog_path, os.path.join(output_dir, "storage-findings.sqlite3"))
                _fsync_directory(output_dir)
        except (OSError, ValueError):
            storage_snapshot = {"available": False}
        write_json_atomic(os.path.join(output_dir, "storage.json"), storage_snapshot, mode=0o640)
    write_json_atomic(
        args.output,
        collect_audit_snapshot(),
        mode=0o640,
        sort_keys=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
