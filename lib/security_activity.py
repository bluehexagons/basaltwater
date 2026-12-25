"""Track managed setup and maintenance windows and filter routine audit noise."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
import json
import os
import re
import secrets
from datetime import datetime, timedelta, timezone

from lib.atomic_io import write_json_atomic
from lib.concurrency import ResourceLockSafetyError, resource_lock
from lib.machine_state import STATE_DIR
from lib.operation_state import OperationRecord
from lib.types import JSONDict
from lib.validation import validate_filesystem_path


SETUP_ACTIVITY_FILE = os.path.join(STATE_DIR, "security-setup-activity.json")
MAINTENANCE_ACTIVITY_FILE = os.path.join(
    STATE_DIR, "security-maintenance-activity.json"
)
_ACTIVITY_SCHEMA_VERSION = 1
_MAX_ACTIVE_WINDOW = timedelta(hours=24)
_MAX_MAINTENANCE_WINDOW = timedelta(hours=4)
_HISTORY_RETENTION = timedelta(days=7)
_MAX_HISTORY = 63  # Together with the current attempt, retain at most 64 windows.
_MAINTENANCE_OPERATION_TYPES = frozenset({"apt_update", "apt_cleanup", "apt_install"})
_UNSET_AUIDS = frozenset({"unset", "4294967295", "-1"})
_KMOD_EXECUTABLES = frozenset({"/usr/bin/kmod", "/bin/kmod"})
_AUDIT_LINE_TYPE = re.compile(r"^(?:node=\S+\s+)?type=(\w+)\s")
_MODULE_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
# Standard in-tree Linux kernel modules commonly autoloaded on demand by
# networking diagnostics, firewall/netfilter rules, mounts, SMB, or crypto APIs.
# Tunnel, BPF, and unrecognized/out-of-tree modules remain alerted.
_ROUTINE_AUTOLOAD_MODULES = frozenset({
    # Network socket diagnostics (ss, ip, monitoring)
    "inet_diag", "tcp_diag", "udp_diag", "raw_diag",
    "unix_diag", "netlink_diag", "af_packet_diag", "sock_diag",
    # Loopback devices, mounts, and filesystems
    "loop", "overlay", "fuse", "squashfs", "ext4", "btrfs", "xfs",
    "vfat", "fat", "msdos", "cifs", "smb3", "cifs_arc4", "cifs_md4",
    "utf8data", "binfmt_misc", "efivarfs", "autofs4",
    "nfs", "nfsv3", "nfsv4", "nfsd", "rpcsec_gss_krb5", "sunrpc", "lockd", "grace",
    # Netfilter, firewall, bridge, and container networking
    "ip_tables", "ip6_tables", "x_tables", "arp_tables", "ebtables",
    "br_netfilter", "bridge", "stp", "llc", "veth", "sch_fq_codel", "sch_fq",
    # Kernel crypto API autoloads (SMB, TLS, systemd, LUKS)
    "cmac", "hmac", "md4", "md5", "sha1_generic", "sha256_generic",
    "sha512_generic", "sha256_ssse3", "sha512_ssse3", "aesni_intel",
    "aes_generic", "gcm", "ccm", "ctr", "cbc", "ecb", "xts", "authenc",
    "echainiv", "seqiv", "drbg", "jitterentropy_rng", "ansi_cprng",
    "crc32c_intel", "crc32c_generic", "xxhash_generic", "blake2b_generic",
    "ghash_clmulni_intel", "cryptd", "crypto_simd",
})
_ROUTINE_AUTOLOAD_PREFIXES = (
    "nft_", "nf_", "xt_", "ipt_", "ip6t_", "iptable_", "ip6table_",
    "ebt_", "ebtable_", "arpt_", "arptable_", "nls_",
)


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _record_activity(
    path: str,
    operation_id: str,
    operation_type: str,
    status: str,
    *,
    allowed_types: frozenset[str],
    max_window: timedelta,
    history_retention: timedelta = _HISTORY_RETENTION,
) -> None:
    """Persist one bounded activity record alongside its recent history."""
    if status not in {"in_progress", "succeeded", "failed"}:
        raise ValueError(f"Unsupported activity status: {status}")
    if operation_type not in allowed_types:
        raise ValueError(f"Unsupported activity operation type: {operation_type}")
    timestamp = _timestamp()
    started_at = timestamp
    try:
        with open(path, encoding="utf-8") as file_obj:
            existing = json.load(file_obj)
    except (OSError, json.JSONDecodeError):
        existing = None
    history = []
    if isinstance(existing, dict):
        prior_history = existing.get("history", [])
        if isinstance(prior_history, list):
            history = [entry for entry in prior_history if isinstance(entry, dict)]
        history.append({key: value for key, value in existing.items() if key != "history"})
    if status != "in_progress":
        # Another job may have moved this attempt into history before it finished.
        for index in range(len(history) - 1, -1, -1):
            entry = history[index]
            if entry.get("operation_id") != operation_id or entry.get("operation_type") != operation_type:
                continue
            previous_start = entry.get("started_at")
            if isinstance(previous_start, str):
                started_at = previous_start
            history.pop(index)
            break
    local_now = _parse_local_timestamp(timestamp)
    assert local_now is not None
    retention = max(max_window, history_retention)
    history = [
        entry for entry in history
        if _activity_window(
            entry,
            local_now - retention,
            local_now,
            allowed_types=allowed_types,
            max_window=max_window,
        ) is not None
    ][-_MAX_HISTORY:]
    payload: JSONDict = {
        "schema_version": _ACTIVITY_SCHEMA_VERSION,
        "operation_id": operation_id,
        "operation_type": operation_type,
        "status": status,
        "started_at": started_at,
        "updated_at": timestamp,
        "history": history,
    }
    if status != "in_progress":
        payload["finished_at"] = payload["updated_at"]
    validate_filesystem_path(path, must_exist=False)
    write_json_atomic(path, payload, mode=0o600, sort_keys=True)


def record_setup_activity(record: OperationRecord, status: str) -> None:
    """Keep bounded recent setup attempts, including repeated runs and failures."""
    if status not in {"in_progress", "succeeded", "failed"}:
        raise ValueError(f"Unsupported setup activity status: {status}")
    _record_activity(
        SETUP_ACTIVITY_FILE,
        record.operation_id,
        record.operation_type,
        status,
        allowed_types=frozenset({record.operation_type}),
        max_window=_MAX_ACTIVE_WINDOW,
    )


def record_maintenance_activity(
    operation_id: str,
    operation_type: str,
    status: str,
) -> None:
    """Keep bounded recent managed maintenance attempts such as APT updates."""
    # Lock only the state update. Package jobs may overlap or wait for APT.
    with resource_lock("audit-maintenance", os.path.realpath(MAINTENANCE_ACTIVITY_FILE), wait=True):
        _record_activity(
            MAINTENANCE_ACTIVITY_FILE,
            operation_id,
            operation_type,
            status,
            allowed_types=_MAINTENANCE_OPERATION_TYPES,
            max_window=_MAX_MAINTENANCE_WINDOW,
        )


@contextmanager
def managed_maintenance_activity(
    operation_type: str = "apt_update",
    *,
    operation_id: str | None = None,
) -> Iterator[None]:
    """Record a bounded maintenance audit window without changing job outcomes."""
    job_id = operation_id or f"{operation_type}-{secrets.token_hex(8)}"
    recorded = False
    try:
        record_maintenance_activity(job_id, operation_type, "in_progress")
        recorded = True
    except (OSError, ResourceLockSafetyError, ValueError):
        pass
    succeeded = False
    try:
        yield
        succeeded = True
    finally:
        if recorded:
            try:
                record_maintenance_activity(
                    job_id, operation_type, "succeeded" if succeeded else "failed"
                )
            except (OSError, ResourceLockSafetyError, ValueError):
                pass


def _parse_local_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def _load_activity_windows(
    path: str,
    since: datetime,
    now: datetime,
    *,
    allowed_types: frozenset[str],
    max_window: timedelta,
) -> list[tuple[datetime, datetime]]:
    try:
        if os.path.islink(path):
            return []
        with open(path, encoding="utf-8") as file_obj:
            payload = json.load(file_obj)
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(payload, dict):
        return []
    history = payload.get("history", [])
    entries = history[-_MAX_HISTORY:] if isinstance(history, list) else []
    return [
        window for entry in [*entries, payload]
        if isinstance(entry, dict)
        and (window := _activity_window(
            entry, since, now, allowed_types=allowed_types, max_window=max_window
        )) is not None
    ]


def managed_setup_audit_windows(
    since: datetime,
    now: datetime,
) -> list[tuple[datetime, datetime]]:
    """Return separate recent setup windows without suppressing gaps between runs."""
    return _load_activity_windows(
        SETUP_ACTIVITY_FILE,
        since,
        now,
        allowed_types=frozenset({"target_setup"}),
        max_window=_MAX_ACTIVE_WINDOW,
    )


def managed_maintenance_audit_windows(
    since: datetime,
    now: datetime,
) -> list[tuple[datetime, datetime]]:
    """Return bounded windows for managed non-interactive maintenance (e.g. APT)."""
    return _load_activity_windows(
        MAINTENANCE_ACTIVITY_FILE,
        since,
        now,
        allowed_types=_MAINTENANCE_OPERATION_TYPES,
        max_window=_MAX_MAINTENANCE_WINDOW,
    )


def _activity_window(
    payload: dict[str, object],
    since: datetime,
    now: datetime,
    *,
    allowed_types: frozenset[str] = frozenset({"target_setup"}),
    max_window: timedelta = _MAX_ACTIVE_WINDOW,
) -> tuple[datetime, datetime] | None:
    """Validate one attempt and account for ausearch's second precision."""
    if payload.get("schema_version") != _ACTIVITY_SCHEMA_VERSION:
        return None
    if payload.get("operation_type") not in allowed_types:
        return None

    started_at = _parse_local_timestamp(payload.get("started_at"))
    if (
        started_at is None
        or started_at > now + timedelta(seconds=5)
        or started_at < since - max_window
    ):
        return None
    status = payload.get("status")
    if status == "in_progress":
        cutoff = min(now, started_at + max_window)
    elif status in {"succeeded", "failed"}:
        cutoff = _parse_local_timestamp(payload.get("finished_at"))
        if cutoff is None or cutoff > now + timedelta(seconds=5):
            return None
    else:
        return None
    if cutoff < since or cutoff < started_at or cutoff - started_at > max_window:
        return None
    return started_at.replace(microsecond=0), cutoff.replace(microsecond=0) + timedelta(seconds=1)


@lru_cache(maxsize=32)
def _field_pattern(field_name: str) -> re.Pattern[str]:
    return re.compile(rf'\b{re.escape(field_name)}=(?:"([^"]*)"|(\S+))')


def _record_field_values(text: str, field_name: str) -> list[str]:
    pattern = _field_pattern(field_name)
    values: list[str] = []
    for match in pattern.finditer(text):
        value = match.group(1) or match.group(2)
        if value and value not in values:
            values.append(value)
    return values


def _records_by_type(record: str, types: tuple[str, ...]) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {name: [] for name in types}
    for line in record.splitlines():
        match = _AUDIT_LINE_TYPE.match(line)
        if match and match[1] in grouped:
            grouped[match[1]].append(line)
    return grouped


def audit_record_has_unset_auid(record: str) -> bool:
    """Return True only when SYSCALL lines prove no interactive login identity."""
    syscalls = "\n".join(_records_by_type(record, ("SYSCALL",))["SYSCALL"])
    if not syscalls:
        return False
    auids = _record_field_values(syscalls, "auid")
    return bool(auids) and all(value in _UNSET_AUIDS for value in auids)


def _is_routine_autoload_module(name: str) -> bool:
    normalized = name.replace("-", "_")
    if not _MODULE_NAME_RE.fullmatch(normalized):
        return False
    lower = normalized.lower()
    if lower in _ROUTINE_AUTOLOAD_MODULES:
        return True
    return lower.startswith(_ROUTINE_AUTOLOAD_PREFIXES)


def is_routine_kernel_module_autoload(record: str) -> bool:
    """Match non-interactive kernel autoloads of standard in-tree modules only.

    Interactive loads (set auid), failed loads, init_module/delete_module,
    non-kmod executables, and unrecognized modules always return False.
    """
    grouped = _records_by_type(record, ("SYSCALL", "KERN_MODULE"))
    if not grouped["SYSCALL"] or not grouped["KERN_MODULE"]:
        return False
    syscall_text = "\n".join(grouped["SYSCALL"])
    module_text = "\n".join(grouped["KERN_MODULE"])
    syscalls = _record_field_values(syscall_text, "syscall")
    successes = _record_field_values(syscall_text, "success")
    auids = _record_field_values(syscall_text, "auid")
    uids = _record_field_values(syscall_text, "uid")
    executables = _record_field_values(syscall_text, "exe")
    modules = _record_field_values(module_text, "name")
    return (
        bool(syscalls)
        and set(syscalls) == {"finit_module"}
        and bool(successes)
        and set(successes) == {"yes"}
        and bool(auids)
        and all(value in _UNSET_AUIDS for value in auids)
        and bool(uids)
        and all(value in {"root", "0"} for value in uids)
        and bool(executables)
        and all(value in _KMOD_EXECUTABLES for value in executables)
        and bool(modules)
        and all(_is_routine_autoload_module(name) for name in modules)
    )
