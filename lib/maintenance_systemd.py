"""Shared systemd provisioning for recurring maintenance jobs."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import os
import re
from typing import Optional

from lib.maintenance_results import recorder_lines
from lib.remote_utils import is_dry_run
from lib.unit_transaction import replace_units
from lib.systemd_service import SYSTEMD_DIR
from lib.systemd_values import quote_exec_argument, quote_unit_value
from lib.validation import validate_filesystem_path, validate_service_name_uniqueness
from lib.validators import validate_username


_ENVIRONMENT_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class _PendingMaintenanceTimer:
    service_name: str
    service_content: str
    timer_content: str
    check_name: str
    purpose: str
    trigger_summary: str
    unit_dir: str

    def exists(self) -> bool:
        return any(
            os.path.lexists(os.path.join(self.unit_dir, f"{self.service_name}.{kind}"))
            for kind in ("service", "timer")
        )


_PENDING_TIMER_BATCH: ContextVar[list[_PendingMaintenanceTimer] | None] = ContextVar(
    "_PENDING_TIMER_BATCH",
    default=None,
)


def _apply_single_timer(entry: _PendingMaintenanceTimer) -> bool:
    try:
        replace_units(
            {
                f"{entry.service_name}.service": entry.service_content,
                f"{entry.service_name}.timer": entry.timer_content,
            },
            activate=(f"{entry.service_name}.timer",),
            unit_dir=entry.unit_dir,
            preserve_unchanged=True,
        )
    except Exception as exc:
        print(f"  ⚠ {entry.check_name} {entry.purpose} replacement failed: {exc}")
        return False

    print(f"  ✓ {entry.check_name} {entry.purpose} configured ({entry.trigger_summary})")
    return True


def flush_maintenance_timers() -> None:
    """Apply all queued maintenance timers, batching brand-new units together.

    Timers whose unit files do not yet exist on disk (initial setup) are
    installed in one recoverable ``replace_units`` transaction so systemd runs
    one ``systemd-analyze verify`` and one ``systemctl daemon-reload`` instead
    of one per timer. Recheck whether any files appeared since queueing and
    reconcile those units individually to preserve healthy schedules.
    """
    pending = _PENDING_TIMER_BATCH.get()
    if not pending:
        return
    queued = list(pending)
    pending.clear()

    by_dir: dict[str, list[_PendingMaintenanceTimer]] = {}
    for entry in queued:
        by_dir.setdefault(entry.unit_dir, []).append(entry)

    for unit_dir, entries in by_dir.items():
        new_entries: list[_PendingMaintenanceTimer] = []
        existing_entries: list[_PendingMaintenanceTimer] = []
        for entry in entries:
            if entry.exists():
                existing_entries.append(entry)
            else:
                new_entries.append(entry)

        if len(new_entries) >= 2:
            units: dict[str, str] = {}
            activate: list[str] = []
            for entry in new_entries:
                units[f"{entry.service_name}.service"] = entry.service_content
                units[f"{entry.service_name}.timer"] = entry.timer_content
                activate.append(f"{entry.service_name}.timer")
            print(
                f"  Installing {len(new_entries)} maintenance timers in one systemd transaction...",
                flush=True,
            )
            try:
                replace_units(
                    units,
                    activate=tuple(activate),
                    unit_dir=unit_dir,
                    preserve_unchanged=True,
                )
            except Exception as exc:
                names = ", ".join(entry.service_name for entry in new_entries)
                print(f"  ⚠ Batched maintenance timer replacement failed ({names}): {exc}")
                raise RuntimeError(
                    f"Maintenance timer batch failed verification ({names})"
                ) from exc
            for entry in new_entries:
                print(f"  ✓ {entry.check_name} {entry.purpose} configured ({entry.trigger_summary})")
        elif len(new_entries) == 1:
            entry = new_entries[0]
            if not _apply_single_timer(entry):
                raise RuntimeError(f"{entry.check_name} {entry.purpose} timer failed verification")

        for entry in existing_entries:
            if not _apply_single_timer(entry):
                raise RuntimeError(f"{entry.check_name} {entry.purpose} timer failed verification")


@contextmanager
def batch_maintenance_timers() -> Iterator[None]:
    """Coalesce brand-new maintenance timer installations within one scope.

    Nested scopes join the active outer batch so callers such as
    ``configure_cleanup_maintenance`` batch cleanly both standalone and inside a
    full ``remote_setup`` run. Exceptions discard queued units without flushing.
    """
    if _PENDING_TIMER_BATCH.get() is not None:
        yield
        return
    pending: list[_PendingMaintenanceTimer] = []
    token = _PENDING_TIMER_BATCH.set(pending)
    succeeded = False
    try:
        yield
        succeeded = True
    finally:
        try:
            if succeeded:
                flush_maintenance_timers()
        finally:
            pending.clear()
            _PENDING_TIMER_BATCH.reset(token)


def _validate_unit_value(value: str, name: str) -> None:
    """Reject values that could add unintended systemd directives."""
    if not value or any(character in value for character in ("\n", "\r", "\0")):
        raise ValueError(f"{name} must be non-empty and contain no control characters")


def configure_maintenance_timer(
    *,
    service_name: str,
    service_desc: str,
    timer_desc: str,
    script_path: str,
    script_args: tuple[str, ...] = (),
    isolated_python: bool = False,
    schedule: Optional[str],
    check_name: str,
    check_path: Optional[str] = None,
    user: Optional[str] = None,
    environment: Optional[dict[str, str]] = None,
    sandbox_user_service: bool = False,
    writable_paths: Optional[tuple[str, ...]] = None,
    randomized_delay: str = "30min",
    timeout: str = "4h",
    on_boot_sec: Optional[str] = None,
    persistent: bool = True,
    network_online: bool = True,
    purpose: str = "maintenance",
    batch: bool = True,
) -> bool:
    """Install, enable, and verify a systemd timer for a maintenance script.

    Existing units are replaced atomically and remain enabled while their new
    definitions are staged. This avoids the maintenance gap caused by deleting
    working units before replacements have been written and loaded. Healthy,
    unchanged loaded groups retain their timer schedule without writes/restarts.
    In a batch scope, new units may be verified at flush time. Pass
    ``batch=False`` when the caller handles installation failures locally.
    """
    validate_service_name_uniqueness(service_name, [])
    validate_filesystem_path(script_path, must_exist=False)
    if not os.path.isabs(script_path):
        raise ValueError(f"Maintenance script path must be absolute: {script_path}")
    if not isinstance(script_args, tuple):
        raise ValueError("Maintenance script arguments must be a tuple of strings")
    for argument in script_args:
        if (not isinstance(argument, str) or not argument
                or any(ord(character) < 32 or ord(character) == 127 for character in argument)):
            raise ValueError("Maintenance script arguments must be non-empty strings without control characters")
    if type(isolated_python) is not bool:
        raise ValueError("Isolated Python selection must be a boolean")

    for value, name in (
        (service_desc, "service description"),
        (timer_desc, "timer description"),
        (check_name, "maintenance name"),
        (randomized_delay, "randomized delay"),
        (timeout, "service timeout"),
        (purpose, "maintenance purpose"),
    ):
        _validate_unit_value(value, name)
    if schedule:
        _validate_unit_value(schedule, "timer schedule")
    if on_boot_sec:
        _validate_unit_value(on_boot_sec, "boot delay")
    if not schedule and not on_boot_sec:
        raise ValueError("Maintenance timer requires a calendar or boot trigger")

    if check_path:
        validate_filesystem_path(check_path, must_exist=False)
        if not os.path.isabs(check_path):
            raise ValueError(f"Maintenance prerequisite path must be absolute: {check_path}")
        if not os.path.exists(check_path):
            print(f"  ℹ {check_name} not installed, skipping {purpose} configuration")
            return True

    user_line = ""
    if user:
        if not validate_username(user):
            raise ValueError(f"Invalid service username: {user}")
        user_line = f"User={user}\n"

    if writable_paths and not sandbox_user_service:
        raise ValueError("Writable paths require a sandboxed user service")
    if sandbox_user_service and not user:
        raise ValueError("A sandboxed user service requires a service username")
    sandbox_lines = ""
    if sandbox_user_service:
        rendered_paths: list[str] = []
        for path in writable_paths or ():
            validate_filesystem_path(path, must_exist=False)
            if (
                not os.path.isabs(path)
                or os.path.normpath(path) != path
                or path == os.path.sep
            ):
                raise ValueError(
                    f"Sandbox writable path must be absolute and normalized: {path}"
                )
            rendered_paths.append(f"ReadWritePaths={quote_unit_value('-' + path)}")
        sandbox_lines = "\n".join(
            (
                "UMask=0077",
                "NoNewPrivileges=true",
                "PrivateTmp=true",
                "PrivateDevices=true",
                "ProtectSystem=strict",
                "ProtectHome=read-only",
                "ProtectControlGroups=true",
                "ProtectKernelModules=true",
                "ProtectKernelTunables=true",
                "LockPersonality=true",
                "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
                "RestrictSUIDSGID=true",
                *rendered_paths,
                "",
            )
        )

    environment_lines = ""
    for name, value in sorted((environment or {}).items()):
        if not _ENVIRONMENT_NAME_RE.fullmatch(name):
            raise ValueError(f"Invalid environment variable name: {name}")
        _validate_unit_value(value, f"environment variable {name}")
        environment_lines += f"Environment={quote_unit_value(f'{name}={value}')}\n"

    script_arguments = " ".join(
        quote_exec_argument(argument)
        for argument in (script_path, *script_args)
    )
    python_command = "/usr/bin/python3 -I" if isolated_python else "/usr/bin/python3"

    network_lines = "Wants=network-online.target\nAfter=network-online.target\n" if network_online else ""
    service_content = f"""[Unit]
Description={service_desc}
Documentation=man:systemd.service(5)
{network_lines}

[Service]
Type=oneshot
{user_line}{environment_lines}{sandbox_lines}ExecStart={python_command} {script_arguments}
{recorder_lines(service_name)}TimeoutStartSec={timeout}
StandardOutput=journal
StandardError=journal
"""
    trigger_lines = ""
    if on_boot_sec:
        trigger_lines += f"OnBootSec={on_boot_sec}\n"
    if schedule:
        trigger_lines += f"OnCalendar={schedule}\n"
    if persistent and schedule:
        trigger_lines += "Persistent=true\n"
    timer_content = f"""[Unit]
Description={timer_desc}
Documentation=man:systemd.timer(5)

[Timer]
{trigger_lines}AccuracySec=1min
RandomizedDelaySec={randomized_delay}

[Install]
WantedBy=timers.target
"""

    if is_dry_run():
        print(f"  [DRY-RUN] Would configure {check_name} {purpose} timer")
        return True

    trigger_summary = schedule or f"after boot: {on_boot_sec}"
    entry = _PendingMaintenanceTimer(
        service_name=service_name,
        service_content=service_content,
        timer_content=timer_content,
        check_name=check_name,
        purpose=purpose,
        trigger_summary=trigger_summary,
        unit_dir=SYSTEMD_DIR,
    )
    pending = _PENDING_TIMER_BATCH.get()
    if pending is None:
        return _apply_single_timer(entry)

    for index, existing in enumerate(pending):
        if existing.service_name == service_name and existing.unit_dir == SYSTEMD_DIR:
            del pending[index]
            break
    if not batch or entry.exists():
        return _apply_single_timer(entry)

    pending.append(entry)
    print(f"  ✓ Queued {check_name} {purpose} timer ({trigger_summary})")
    return True
