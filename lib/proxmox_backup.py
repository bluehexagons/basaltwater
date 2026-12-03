"""Proxmox backup management: list and trigger vzdump backups for guests."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Optional

from lib.proxmox_guest import _proxmox_ssh_command, _ssh_opts, _ssh_run
from lib.proxmox_hosts import ProxmoxHost
from lib.proxmox_tasks import parse_guest_task_id, read_task_exit_status
from lib.validation import validate_network_ip, validate_positive_integer, validate_proxmox_storage_name
from lib.validators import validate_host


class ProxmoxBackupError(Exception):
    """Raised when a backup operation fails."""


@dataclass
class BackupInfo:
    """One backup entry from Proxmox storage content."""

    volid: str
    vmid: int
    size: int           # bytes
    ctime: Optional[int] = None
    format: str = ""
    notes: str = ""
    verification: str | None = None
    verification_node: str | None = None

    @property
    def storage(self) -> str:
        return self.volid.split(":", 1)[0] if ":" in self.volid else ""

    @property
    def filename(self) -> str:
        return self.volid.split(":", 1)[1] if ":" in self.volid else self.volid

    @property
    def guest_type(self) -> str | None:
        prefix = self.filename.removeprefix("backup/")
        if prefix.startswith((f"vzdump-qemu-{self.vmid}-", f"vm/{self.vmid}/")):
            return "qemu"
        if prefix.startswith((f"vzdump-lxc-{self.vmid}-", f"vzdump-openvz-{self.vmid}-", f"ct/{self.vmid}/")):
            return "lxc"
        return None


_VALID_MODES = ("snapshot", "suspend", "stop")
_VALID_COMPRESS = ("zstd", "gzip", "lzo", "0")
# PBS task IDs have an extra task counter between process and task start times.
_PBS_VERIFY_UPID = re.compile(
    r"UPID:([a-zA-Z0-9-]+):[0-9A-Fa-f]{8}:[0-9A-Fa-f]{8,9}:"
    r"[0-9A-Fa-f]{8,16}:[0-9A-Fa-f]{8}:"
    r"(?:verify|verify_group|verify_snapshot|verificationjob):[^:\s]*:[^:\s]+:"
)
DEFAULT_BACKUP_TIMEOUT = 86400
MAX_BACKUP_TIMEOUT = 604800


def _run(
    host: ProxmoxHost,
    cmd: str,
    *,
    dry_run: bool = False,
) -> subprocess.CompletedProcess[str]:
    try:
        return _ssh_run(host.address, host.user, _ssh_opts(host.ssh_key), cmd, dry_run=dry_run)
    except subprocess.TimeoutExpired as exc:
        raise ProxmoxBackupError(f"Backup inspection timed out on {host.address}") from exc
    except OSError as exc:
        raise ProxmoxBackupError(f"Backup SSH failed on {host.address}: {exc}") from exc


def _backup_storages(host: ProxmoxHost) -> list[str]:
    """Return active storage names that support the backup content type."""
    result = _run(
        host,
        "pvesh get /nodes/$(hostname -s)/storage --enabled 1 --output-format json",
    )
    data = _inventory(result, f"storage on {host.address}")
    pools: list[str] = []
    seen: set[str] = set()
    for entry in data:
        content = entry.get("content")
        storage = entry.get("storage")
        if not isinstance(content, str) or not isinstance(storage, str) or not storage:
            raise ProxmoxBackupError(f"Invalid backup storage inventory on {host.address}")
        try:
            validate_proxmox_storage_name(storage, "storage")
        except ValueError as exc:
            raise ProxmoxBackupError(f"Invalid backup storage inventory on {host.address}") from exc
        if storage in seen or any(
            type(entry[flag]) not in (int, bool) or entry[flag] not in (0, 1)
            for flag in ("active", "enabled") if flag in entry
        ):
            raise ProxmoxBackupError(f"Invalid backup storage inventory on {host.address}")
        seen.add(storage)
        if ("backup" in content.split(",") and entry.get("active", 0)
                and entry.get("enabled", 1)):
            pools.append(storage)
    return pools


def _inventory(result: subprocess.CompletedProcess[str], label: str) -> list[dict]:
    """Require a complete JSON inventory instead of reporting errors as empty."""
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip() or "unknown error"
        raise ProxmoxBackupError(f"Could not list {label}: {detail}")
    try:
        data = json.loads(result.stdout)
    except (TypeError, ValueError) as exc:
        raise ProxmoxBackupError(f"Invalid inventory for {label}") from exc
    if not isinstance(data, list) or any(not isinstance(entry, dict) for entry in data):
        raise ProxmoxBackupError(f"Invalid inventory for {label}")
    return data


def _storage_backups(host: ProxmoxHost, storage: str, vmid: int) -> list[BackupInfo]:
    """Read one storage's archive inventory, failing closed on incomplete data."""
    backups: list[BackupInfo] = []
    cmd = (
        f"pvesh get /nodes/$(hostname -s)/storage/{shlex.quote(storage)}/content"
        f" --content backup --vmid {vmid} --output-format json"
    )
    entries = _inventory(_run(host, cmd), f"backups in {storage} on {host.address}")
    seen: set[str] = set()
    for entry in entries:
        try:
            entry_vmid = validate_positive_integer(str(entry["vmid"]), "VMID")
            size = entry["size"]
            ctime = entry.get("ctime")
            volid = entry["volid"]
            if (type(size) is not int or size < 0
                    or ctime is not None and (type(ctime) is not int or ctime < 0)
                    or not isinstance(volid, str) or volid in seen
                    or not volid.startswith(f"{storage}:") or not volid.split(":", 1)[1]):
                raise ValueError("invalid backup fields")
        except (KeyError, TypeError, ValueError) as exc:
            raise ProxmoxBackupError(f"Invalid backup entry in {storage}") from exc
        seen.add(volid)
        if entry_vmid != vmid:
            continue
        verification = entry.get("verification")
        state = verification.get("state") if isinstance(verification, dict) else None
        upid = verification.get("upid") if isinstance(verification, dict) else None
        task = _PBS_VERIFY_UPID.fullmatch(upid) if isinstance(upid, str) else None
        node = task[1] if task and validate_host(task[1]) else None
        backups.append(BackupInfo(
            volid=volid,
            vmid=vmid,
            size=size,
            ctime=ctime,
            format=str(entry.get("format", "")),
            notes=str(entry.get("notes", "")),
            verification=state if state in ("ok", "failed") else None,
            verification_node=node.lower() if node else None,
        ))
    return backups


def list_backups(host: ProxmoxHost, vmid: int) -> list[BackupInfo]:
    """Return all backups for ``vmid`` across every backup-capable storage pool."""
    vmid = validate_positive_integer(str(vmid), "VMID")
    backups = [backup for storage in _backup_storages(host)
               for backup in _storage_backups(host, storage, vmid)]
    return sorted(backups, key=lambda b: b.ctime or 0)


def _backup_pool_config(host: ProxmoxHost, storage: str) -> dict:
    result = _run(host, shlex.join(["pvesh", "get", f"/storage/{storage}", "--output-format", "json"]))
    try:
        data = json.loads(result.stdout)
        if result.returncode or not isinstance(data, dict) or not isinstance(data.get("type"), str):
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise ProxmoxBackupError(f"Could not read configuration for backup storage {storage}") from exc
    return data


def _check_offsite_storage(primary: dict, offsite: dict) -> None:
    servers = []
    fingerprints = []
    for pool in (primary, offsite):
        server = pool.get("server")
        if pool.get("type") != "pbs" or not isinstance(server, str):
            raise ProxmoxBackupError("Off-site copy checks require two PBS storage endpoints")
        try:
            servers.append(server.lower().rstrip(".") if validate_host(server) else validate_network_ip(server))
        except ValueError as exc:
            raise ProxmoxBackupError("Invalid server in PBS storage configuration") from exc
        fingerprint = pool.get("fingerprint", "")
        if not isinstance(fingerprint, str):
            raise ProxmoxBackupError("Invalid fingerprint in PBS storage configuration")
        fingerprints.append(fingerprint.lower())
    if servers[0] == servers[1] or fingerprints[0] and fingerprints[0] == fingerprints[1]:
        raise ProxmoxBackupError("Off-site storage must identify a different PBS server")


def audit_backups(
    host: ProxmoxHost, vmid: int, storage: str, *, max_age_hours: int = 24,
    offsite_storage: str | None = None, guest_type: str | None = None,
) -> dict:
    """Read evidence for the newest backup and its optional configured PBS copy."""
    vmid = validate_positive_integer(str(vmid), "VMID")
    max_age_hours = validate_positive_integer(str(max_age_hours), "--max-age-hours")
    if guest_type not in (None, "qemu", "lxc"):
        raise ValueError("--guest-type must be qemu or lxc")
    validate_proxmox_storage_name(storage, "--storage")
    if offsite_storage is not None:
        validate_proxmox_storage_name(offsite_storage, "--offsite-storage")
    pools = _backup_storages(host)
    if storage not in pools or (offsite_storage is not None and offsite_storage not in pools):
        raise ProxmoxBackupError("Selected backup storage is disabled, inaccessible, or lacks backup content")
    primary = _backup_pool_config(host, storage)
    replicas = []
    if offsite_storage is not None:
        _check_offsite_storage(primary, _backup_pool_config(host, offsite_storage))
        replicas = _storage_backups(host, offsite_storage, vmid)
    archives = _storage_backups(host, storage, vmid)
    kinds = {archive.guest_type for archive in archives} - {None}
    if guest_type is None and len(kinds) > 1:
        raise ProxmoxBackupError("Both QEMU and LXC backups use this VMID. Select one with --guest-type")
    if guest_type:
        archives = [archive for archive in archives if archive.guest_type == guest_type]
    latest = max((item for item in archives if item.ctime), key=lambda item: item.ctime, default=None)
    now = int(time.time())
    age = now - latest.ctime if latest else None
    issues = []
    if latest is None:
        issues.append("No backup with a creation time")
    elif age < 0:
        issues.append("Newest backup timestamp is in the future")
    elif age > max_age_hours * 3600:
        issues.append("Newest backup exceeds the maximum allowed age")
    if latest and not latest.size:
        issues.append("Newest backup is empty")
    if latest and primary["type"] == "pbs":
        if latest.verification != "ok":
            issues.append("Newest backup has failed verification" if latest.verification == "failed"
                          else "Newest backup has no successful PBS verification record")
        elif not latest.verification_node:
            issues.append("Newest backup has no valid PBS verification task ID")
    copy = None
    if offsite_storage is not None:
        matches = [
            item for item in replicas if latest and latest.size and item.filename == latest.filename
            and item.ctime == latest.ctime and item.size == latest.size and item.format == latest.format
        ]
        if len(matches) == 1:
            copy = matches[0]
            if copy.verification != "ok":
                issues.append("Off-site copy has no successful PBS verification record")
            elif not copy.verification_node:
                issues.append("Off-site copy has no valid PBS verification task ID")
            elif copy.verification_node == latest.verification_node:
                issues.append("Off-site verification names the primary verification node. "
                              "Run verification on the destination PBS with a distinct node name")
        else:
            issues.append("No matching snapshot on the selected off-site PBS storage")
    return {
        "id": str(vmid),
        "guest_type": latest.guest_type if latest else guest_type,
        "storage": storage,
        "storage_type": primary["type"],
        "volume": latest.volid if latest else None,
        "created": latest.ctime if latest else None,
        "age_seconds": age,
        "verification": latest.verification if latest else None,
        "offsite_storage": offsite_storage,
        "offsite_volume": copy.volid if copy else None,
        "offsite_verification": copy.verification if copy else None,
        "healthy": not issues,
        "issues": issues,
    }


def _require_local_guest(host: ProxmoxHost, vmid: int) -> None:
    """vzdump can silently skip a guest owned by another cluster node."""
    matches = 0
    for kind in ("qemu", "lxc"):
        entries = _inventory(_run(
            host, f"pvesh get /nodes/$(hostname -s)/{kind} --output-format json",
        ), f"local {kind} guests on {host.address}")
        for entry in entries:
            try:
                guest_vmid = validate_positive_integer(str(entry["vmid"]), "VMID")
            except (KeyError, ValueError) as exc:
                raise ProxmoxBackupError(f"Invalid local guest inventory on {host.address}") from exc
            matches += guest_vmid == vmid
    if matches != 1:
        raise ProxmoxBackupError(
            f"Guest {vmid} is not uniquely owned by the local node on {host.address}. "
            "Select the guest's owning host before backing up."
        )


def create_backup(
    host: ProxmoxHost,
    vmid: int,
    *,
    storage: Optional[str] = None,
    mode: str = "snapshot",
    compress: str = "zstd",
    timeout: int = DEFAULT_BACKUP_TIMEOUT,
    dry_run: bool = False,
) -> None:
    """Trigger an immediate vzdump backup for ``vmid``.

    mode: snapshot (no downtime for VMs, default), suspend, or stop.
    compress: zstd (default), gzip, lzo, or 0 (none).
    storage: target pool; auto-selects the first backup-capable pool if omitted.
    timeout: bounded SSH wait in seconds, including interactive sessions.
    """
    vmid = validate_positive_integer(str(vmid), "VMID")
    timeout = validate_positive_integer(str(timeout), "--timeout")
    if timeout > MAX_BACKUP_TIMEOUT:
        raise ValueError(f"--timeout must be at most {MAX_BACKUP_TIMEOUT} seconds")
    if storage is not None:
        validate_proxmox_storage_name(storage, "--storage")
    if mode not in _VALID_MODES:
        raise ValueError(
            f"Invalid backup mode {mode!r}. Use one of: {', '.join(_VALID_MODES)}."
        )
    if compress not in _VALID_COMPRESS:
        raise ValueError(
            f"Invalid compress value {compress!r}. Use one of: {', '.join(_VALID_COMPRESS)}."
        )

    _require_local_guest(host, vmid)
    pools = _backup_storages(host)
    if not pools:
        raise ProxmoxBackupError(
            f"No backup-capable storage found on {host.address}. "
            "Add a storage pool with 'backup' content type in Proxmox."
        )
    target_storage = storage if storage is not None else pools[0]
    if target_storage not in pools:
        raise ProxmoxBackupError(f"Storage {target_storage!r} is not active backup storage on {host.address}")
    before = {backup.volid for backup in _storage_backups(host, target_storage, vmid)}

    # Use the real node name because the backup handler compares it directly
    # to the local hostname. pvesh returns the task ID even when CLI logs precede it.
    cmd = 'pvesh create "/nodes/$(hostname -s)/vzdump" ' + shlex.join([
        "--vmid", str(vmid),
        "--storage", target_storage,
        "--mode", mode,
        "--compress", compress,
        "--remove", "0",   # never auto-remove via retention; let the user manage that
        "--output-format", "json",
    ])
    if dry_run:
        _run(host, cmd, dry_run=True)
        return
    ssh_opts = _ssh_opts(host.ssh_key)

    def run_remote(command: str, *, timeout: int) -> subprocess.CompletedProcess[str]:
        ssh_cmd = _proxmox_ssh_command(host.address, host.user, ssh_opts, command)
        return subprocess.run(ssh_cmd, capture_output=True, text=True, timeout=timeout)

    recovery = "Inspect Proxmox tasks and target storage before retrying."
    print(f"  $ {cmd}")
    try:
        # Unlike the general SSH helper, backup waits stay bounded in terminals too.
        result = run_remote(cmd, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise ProxmoxBackupError(
            f"vzdump {vmid} timed out after {timeout}s on {host.address}; remote completion "
            "is uncertain. Inspect Proxmox tasks and target storage before retrying; "
            "no retry or cleanup was attempted."
        ) from exc
    except OSError as exc:
        raise ProxmoxBackupError(f"Could not run vzdump {vmid} on {host.address}: {exc}") from exc
    if result.returncode != 0:
        raise ProxmoxBackupError(
            f"vzdump {vmid} failed on {host.address}: "
            f"{(result.stderr or result.stdout or '').strip() or 'unknown error'}"
        )
    try:
        upid = parse_guest_task_id(result.stdout or "", "vzdump", vmid)
    except ValueError as exc:
        # A guest that moved to another node may be skipped with a zero exit.
        raise ProxmoxBackupError(
            f"Could not verify vzdump {vmid} completion on {host.address}: no valid native task ID. {recovery}"
        ) from exc
    try:
        exit_status = read_task_exit_status(upid, run_remote)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise ProxmoxBackupError(
            f"Could not verify vzdump {vmid} completion for task {upid}: {exc}. {recovery}"
        ) from exc
    if exit_status != "OK" and not re.fullmatch(r"WARNINGS: [0-9]+", exit_status):
        raise ProxmoxBackupError(f"vzdump {vmid} failed: task {upid}: {exit_status}. {recovery}")
    try:
        after = _storage_backups(host, target_storage, vmid)
    except ProxmoxBackupError as exc:
        raise ProxmoxBackupError(
            f"Could not verify vzdump {vmid} completion on {host.address}: {exc}. "
            f"{recovery}"
        ) from exc
    if not any(backup.volid not in before and backup.size > 0 for backup in after):
        raise ProxmoxBackupError(
            f"vzdump {vmid} task {upid} finished but no new nonempty backup archive "
            f"was found in {target_storage} on {host.address}. {recovery}"
        )
    if exit_status != "OK":
        print(f"vzdump {vmid} task {upid} completed with {exit_status}", file=sys.stderr)


__all__ = [
    "BackupInfo",
    "DEFAULT_BACKUP_TIMEOUT",
    "ProxmoxBackupError",
    "audit_backups",
    "create_backup",
    "list_backups",
]
