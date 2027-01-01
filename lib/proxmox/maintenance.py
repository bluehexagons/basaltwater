"""Read-only Proxmox node maintenance and reboot preflight checks."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Optional

from lib.command_results import command_error
from lib.proxmox.backup import BackupCoverage, collect_backup_coverage
from lib.proxmox.hosts import ProxmoxHost
from lib.proxmox.manage import ContainerInfo
from lib.proxmox.memory import (
    SWAPON_STATUS_COMMAND,
    HostSwapDevice,
    parse_swapon_output,
)
from lib.proxmox.storage_health import CommandRunner, SMARTD_JOURNAL_LIMIT, read_smartd_sample
from lib.ssh_utils import build_ssh_command, get_ssh_control_path, ssh_batch_mode
from lib.remote_utils import run
from lib.validation import validate_no_control_characters, validate_positive_integer, validate_proxmox_storage_name


MIN_ROOT_FREE_BYTES = 4 * 1024 ** 3
MIN_BOOT_FREE_BYTES = 256 * 1024 ** 2
MIN_ROOT_FREE_INODES = 1024
MIN_BOOT_FREE_INODES = 128
THIN_POOL_WARNING_PERCENT = 80
THIN_POOL_CRITICAL_PERCENT = 95
_KERNEL_JOURNAL_LIMIT = 1000
_KERNEL_JOURNAL_COMMAND = (
    "timeout 5s journalctl --no-pager --quiet --dmesg --since='24 hours ago' "
    f"--lines={_KERNEL_JOURNAL_LIMIT} --output=json --output-fields=MESSAGE"
)
_STORAGE_FAULT = re.compile(
    r"\bI/O errors?\b|\buas_eh_(?:abort|device_reset)_handler\b|"
    r"\bEXT4-fs error\b|\baborting journal on device\b|"
    r"\bremounting filesystem read-only\b",
    re.IGNORECASE,
)
CORE_SERVICES = (
    "pve-cluster",
    "pvedaemon",
    "pveproxy",
    "pvestatd",
    "pvescheduler",
)
_PREVIOUS_BOOT_PATTERN = re.compile(
    r"\boom-kill\b|\bout of memory\b|\bkilled process\b|blocked for more than|"
    r"(?:soft|hard) lockup|watchdog.*(?:BUG:|lockup)|\bNETDEV WATCHDOG\b|"
    r"kernel panic|\bOops:|\bBUG:|\bi/o error\b|"
    r"\bnvme\w*\b.*(?:I/O.*(?:timeout|timed out)|resetting controller|"
    r"controller is down|device not ready; aborting)|"
    r"\bata[0-9]+(?:\.[0-9]+)?:.*(?:error|failed|reset|timed out)|"
    r"\bzfs\b.*(?:error|fault)|\b(?:mce|edac)\b.*(?:error|[1-9][0-9]* [uc]e\b)|"
    r"hardware error|(?:thermal|temperature).*(?:critical|trip|throttl)",
    re.IGNORECASE,
)


@dataclass
class ThinPoolState:
    """Read-only capacity and monitoring observations for an active thin pool."""

    volume_group: str
    name: str
    data_percent: Optional[float]
    metadata_percent: Optional[float]
    monitored: Optional[bool]


@dataclass
class ProxmoxMaintenanceReport:
    """Observed node state used by audits and rolling-update safety gates."""

    host_name: str
    address: str
    node_name: str = ""
    clustered: Optional[bool] = None
    quorate: Optional[bool] = None
    service_states: dict[str, str] = field(default_factory=dict)
    active_tasks: list[str] = field(default_factory=list)
    running_guests: list[ContainerInfo] = field(default_factory=list)
    locked_guests: list[ContainerInfo] = field(default_factory=list)
    storage_states: dict[str, str] = field(default_factory=dict)
    thin_pools: list[ThinPoolState] = field(default_factory=list)
    root_free_bytes: Optional[int] = None
    boot_free_bytes: Optional[int] = None
    root_total_inodes: Optional[int] = None
    root_free_inodes: Optional[int] = None
    boot_total_inodes: Optional[int] = None
    boot_free_inodes: Optional[int] = None
    reboot_required: Optional[bool] = None
    memory_used_bytes: Optional[int] = None
    memory_total_bytes: Optional[int] = None
    swap_used_bytes: Optional[int] = None
    swap_total_bytes: Optional[int] = None
    swap_devices: list[HostSwapDevice] = field(default_factory=list)
    swappiness: Optional[int] = None
    previous_boot_available: Optional[bool] = None
    previous_boot_findings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    smartd_warning_count: Optional[int] = None
    kernel_storage_warning_count: Optional[int] = None
    kernel_storage_last_seen: str | None = None
    backup_coverage: BackupCoverage | None = None

    @property
    def healthy(self) -> bool:
        """Return whether all required maintenance checks passed."""
        return not self.errors

    @property
    def reboot_safe(self) -> bool:
        """Return whether the node is healthy and has no active guests."""
        return self.healthy and not self.running_guests and not self.locked_guests

    def reboot_blockers(self) -> list[str]:
        """Return concise reasons an automatic node reboot must not proceed."""
        blockers = list(self.errors)
        if self.running_guests:
            guest_ids = ", ".join(str(guest.vmid) for guest in self.running_guests)
            blockers.append(f"running guests: {guest_ids}")
        if self.locked_guests:
            locked_ids = ", ".join(str(guest.vmid) for guest in self.locked_guests)
            blockers.append(f"locked guests: {locked_ids}")
        return blockers

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-serializable maintenance report."""
        return {
            "host_name": self.host_name,
            "address": self.address,
            "node_name": self.node_name,
            "healthy": self.healthy,
            "reboot_safe": self.reboot_safe,
            "clustered": self.clustered,
            "quorate": self.quorate,
            "service_states": dict(self.service_states),
            "active_tasks": list(self.active_tasks),
            "running_guests": [asdict(guest) for guest in self.running_guests],
            "locked_guests": [asdict(guest) for guest in self.locked_guests],
            "storage_states": dict(self.storage_states),
            "thin_pools": [asdict(pool) for pool in self.thin_pools],
            "smartd_warning_count": self.smartd_warning_count,
            "kernel_storage_warning_count": self.kernel_storage_warning_count,
            "kernel_storage_last_seen": self.kernel_storage_last_seen,
            "backup_coverage": asdict(self.backup_coverage) if self.backup_coverage else None,
            "root_free_bytes": self.root_free_bytes,
            "boot_free_bytes": self.boot_free_bytes,
            "root_total_inodes": self.root_total_inodes,
            "root_free_inodes": self.root_free_inodes,
            "boot_total_inodes": self.boot_total_inodes,
            "boot_free_inodes": self.boot_free_inodes,
            "reboot_required": self.reboot_required,
            "memory_used_bytes": self.memory_used_bytes,
            "memory_total_bytes": self.memory_total_bytes,
            "swap_used_bytes": self.swap_used_bytes,
            "swap_total_bytes": self.swap_total_bytes,
            "swap_devices": [asdict(device) for device in self.swap_devices],
            "swappiness": self.swappiness,
            "previous_boot_available": self.previous_boot_available,
            "previous_boot_findings": list(self.previous_boot_findings),
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }


def _run(host: ProxmoxHost, command: str) -> subprocess.CompletedProcess[str]:
    """Run a read-only command on a registered Proxmox host."""
    return subprocess.run(
        build_ssh_command(
            host.address,
            host.user,
            host.ssh_key,
            remote_command=command,
            batch_mode=ssh_batch_mode(),
            connect_timeout=10,
            server_alive_interval=10,
            control_path=get_ssh_control_path(
                host.address, host.user, host.ssh_key
            ),
        ),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _failure_detail(result: subprocess.CompletedProcess[str]) -> str:
    return command_error(result, f"exit {result.returncode}")


def _format_task(task: dict[str, object]) -> str:
    task_type = str(task.get("type") or "task")
    task_id = str(task.get("id") or "").strip()
    user = str(task.get("user") or "").strip()
    label = f"{task_type}:{task_id}" if task_id else task_type
    return f"{label} ({user})" if user else label


def _parse_storage_status(stdout: str) -> tuple[dict[str, str], list[dict]]:
    """Validate the complete node storage API response before trusting it."""
    payload = json.loads(stdout)
    if not isinstance(payload, list):
        raise ValueError("Storage response was not a JSON list")
    states: dict[str, str] = {}
    for entry in payload:
        if not isinstance(entry, dict):
            raise ValueError("Storage response contains an invalid entry")
        name = entry.get("storage")
        if not isinstance(name, str):
            raise ValueError("Storage response contains an invalid name")
        validate_proxmox_storage_name(name)
        if name in states:
            raise ValueError(f"Storage response repeats {name}")
        for flag in ("enabled", "active"):
            value = entry.get(flag)
            if type(value) not in (int, bool) or value not in (0, 1):
                raise ValueError(f"Storage {name} has invalid {flag} data")
        states[name] = (
            "disabled" if not entry["enabled"]
            else "active" if entry["active"] else "inactive"
        )
    return states, payload


def _parse_guest_inventory(stdout: str, guest_type: str) -> list[ContainerInfo]:
    """Read the current node API inventory, including locks omitted by qm list."""
    payload = json.loads(stdout)
    if not isinstance(payload, list):
        raise ValueError("Guest inventory was not a JSON list")
    guests = []
    seen = set()
    for entry in payload:
        if not isinstance(entry, dict):
            raise ValueError("Guest inventory contains an invalid entry")
        vmid = entry.get("vmid")
        status = entry.get("status")
        lock = entry.get("lock")
        name = entry.get("name", "")
        if type(vmid) is not int or not 100 <= vmid <= 999999999 or vmid in seen:
            raise ValueError("Guest inventory contains an invalid or duplicate VMID")
        if status not in ("running", "stopped"):
            raise ValueError(f"Guest {vmid} has an unknown status")
        if not isinstance(name, str) or (lock is not None and not isinstance(lock, str)):
            raise ValueError(f"Guest {vmid} has invalid name or lock data")
        seen.add(vmid)
        guests.append(ContainerInfo(vmid=vmid, status=status, name=name, guest_type=guest_type, lock=lock))
    return guests


def _parse_thin_pools(stdout: str) -> tuple[list[ThinPoolState], list[str]]:
    """Preserve known readings even when neighboring LVM fields are missing."""
    payload = json.loads(stdout)
    if not isinstance(payload, dict) or not isinstance(payload.get("report"), list):
        raise ValueError("LVM response has no report list")
    pools = []
    warnings = []
    seen = set()
    for section in payload["report"]:
        if not isinstance(section, dict) or not isinstance(section.get("lv"), list):
            warnings.append("LVM response has no logical volume list")
            continue
        for entry in section["lv"]:
            if not isinstance(entry, dict) or not isinstance(entry.get("lv_attr"), str):
                warnings.append("LVM response contains an invalid logical volume")
                continue
            attributes = entry["lv_attr"].strip()
            if not attributes.startswith("t"):
                continue
            if len(attributes) < 5:
                warnings.append("LVM response contains incomplete thin pool attributes")
                continue
            if attributes[4] != "a":
                continue
            names = []
            try:
                for key in ("vg_name", "lv_name"):
                    value = entry.get(key)
                    if not isinstance(value, str) or not value.strip():
                        raise ValueError("LVM response contains an unnamed thin pool")
                    value = value.strip()
                    validate_no_control_characters(value, key)
                    names.append(value)
            except ValueError as exc:
                warnings.append(str(exc))
                continue
            identity = tuple(names)
            if identity in seen:
                warnings.append("LVM response repeats a thin pool")
            seen.add(identity)
            label = "/".join(names)
            percentages = []
            for key in ("data_percent", "metadata_percent"):
                value = entry.get(key)
                if not isinstance(value, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value.strip()):
                    warnings.append(f"Thin pool {label} has invalid {key}")
                    percentages.append(None)
                    continue
                percent = float(value)
                if not 0 <= percent <= 100:
                    warnings.append(f"Thin pool {label} has out-of-range {key}")
                    percentages.append(None)
                    continue
                percentages.append(percent)
            monitor = entry.get("seg_monitor")
            if not isinstance(monitor, str) or monitor.strip() not in ("monitored", "not monitored", ""):
                warnings.append(f"Thin pool {label} has invalid monitoring data")
                monitored = None
            else:
                monitored = monitor.strip() == "monitored"
            pools.append(ThinPoolState(*names, *percentages, monitored))
    if not pools:
        warnings.append("No active thin pools were reported for active LVM-thin storage")
    return sorted(pools, key=lambda pool: (pool.volume_group, pool.name)), warnings


def _collect_thin_pool_diagnostics(
    host: ProxmoxHost,
    report: ProxmoxMaintenanceReport,
    run_command: CommandRunner,
) -> None:
    """Inspect active host thin pools without extending or repairing them."""
    try:
        result = run_command(
            host,
            "LC_ALL=C lvs --reportformat json "
            "-o vg_name,lv_name,lv_attr,data_percent,metadata_percent,seg_monitor",
        )
    except (OSError, TimeoutError, subprocess.TimeoutExpired) as exc:
        report.warnings.append(f"Could not inspect LVM-thin pressure: {exc}")
        return
    if result.returncode != 0:
        report.warnings.append(f"Could not inspect LVM-thin pressure: {_failure_detail(result)}")
    try:
        report.thin_pools, warnings = _parse_thin_pools(result.stdout)
    except (TypeError, ValueError) as exc:
        report.warnings.append(f"Could not parse LVM-thin pressure: {exc}")
        return
    report.warnings.extend(f"Could not parse LVM-thin pressure: {item}" for item in warnings)
    for pool in report.thin_pools:
        label = f"LVM-thin pool {pool.volume_group}/{pool.name}"
        for kind, percent in (("data", pool.data_percent), ("metadata", pool.metadata_percent)):
            if percent is None:
                continue
            message = f"{label} {kind} use is {percent:.2f}%"
            if percent >= THIN_POOL_CRITICAL_PERCENT:
                report.errors.append(message + "; critical capacity pressure (at least 95%)")
            elif percent >= THIN_POOL_WARNING_PERCENT:
                report.warnings.append(message + "; capacity pressure (at least 80%)")
        if pool.monitored is False:
            report.warnings.append(label + " is not monitored by dmeventd")


def _collect_filesystem_capacity(
    host: ProxmoxHost,
    report: ProxmoxMaintenanceReport,
    run_command: CommandRunner,
) -> None:
    """Check kernel-installation headroom, including a separate /boot mount."""
    result = run_command(host, "LC_ALL=C df -k --output=avail,itotal,iavail / /boot")
    if result.returncode != 0:
        report.errors.append(f"Could not read root and boot capacity: {_failure_detail(result)}")
        return
    try:
        lines = result.stdout.splitlines()
        if len(lines) != 3 or lines[0].split() != ["Avail", "Inodes", "IFree"]:
            raise ValueError("Incomplete filesystem capacity response")
        capacity = []
        for line in lines[1:]:
            fields = line.split()
            if len(fields) != 3 or not all(field.isascii() and field.isdecimal() for field in fields):
                raise ValueError("Invalid filesystem capacity values")
            available, total_inodes, free_inodes = map(int, fields)
            if free_inodes > total_inodes:
                raise ValueError("Free inode count exceeds total")
            capacity.append((available * 1024, total_inodes, free_inodes))
    except (TypeError, ValueError) as exc:
        report.errors.append(f"Could not parse root and boot capacity: {exc}")
        return

    report.root_free_bytes, report.root_total_inodes, report.root_free_inodes = capacity[0]
    report.boot_free_bytes, report.boot_total_inodes, report.boot_free_inodes = capacity[1]
    if report.root_free_bytes < MIN_ROOT_FREE_BYTES:
        report.errors.append("Root filesystem has less than 4 GiB free")
    if report.boot_free_bytes < MIN_BOOT_FREE_BYTES:
        report.errors.append("Boot filesystem has less than 256 MiB free")
    # Btrfs and FAT can report 0/0 because they have no fixed inode table.
    if report.root_total_inodes and report.root_free_inodes < MIN_ROOT_FREE_INODES:
        report.errors.append("Root filesystem has fewer than 1024 free inodes")
    if report.boot_total_inodes and report.boot_free_inodes < MIN_BOOT_FREE_INODES:
        report.errors.append("Boot filesystem has fewer than 128 free inodes")


def _collect_smartd_diagnostics(
    host: ProxmoxHost,
    report: ProxmoxMaintenanceReport,
    run_command: CommandRunner,
) -> set[str]:
    """Report recent smartd warnings and return devices with media faults."""
    sample = read_smartd_sample(host, run_command)
    if sample is None:
        return set()
    warning_count, media_counts = sample
    report.smartd_warning_count = warning_count
    if warning_count:
        report.warnings.append(
            "The smartd journal recorded warnings or errors. "
            "Review the smartmontools service journal on the node."
        )
    for (device, kind), count in sorted(media_counts.items()):
        report.warnings.append(
            f"smartd journal for {device} reported up to {count} {kind} sectors "
            "in the recent sample"
        )
    return {device for device, _kind in media_counts}


def _journal_time(stamp: object) -> datetime | None:
    """journalctl includes a realtime timestamp in microseconds even with --output-fields."""
    if not isinstance(stamp, str) or not re.fullmatch(r"[1-9][0-9]{0,17}", stamp):
        return None
    try:
        return datetime.fromtimestamp(int(stamp) // 1_000_000, tz=timezone.utc)
    except (OSError, OverflowError, ValueError):
        return None


def _collect_kernel_storage_diagnostics(
    host: ProxmoxHost,
    report: ProxmoxMaintenanceReport,
    run_command: CommandRunner,
) -> None:
    """Count recent storage faults without copying kernel messages into reports."""
    try:
        result = run_command(host, _KERNEL_JOURNAL_COMMAND)
        entries = result.stdout.splitlines()
        if result.returncode or not entries or len(entries) > _KERNEL_JOURNAL_LIMIT:
            return
        matches = []
        readable = False
        for line in entries:
            record = json.loads(line)
            message = record.get("MESSAGE") if isinstance(record, dict) else None
            if not isinstance(message, str) or not message:
                continue
            readable = True
            if _STORAGE_FAULT.search(message):
                matches.append(_journal_time(record.get("__REALTIME_TIMESTAMP")))
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return

    if not readable:
        return
    count = report.kernel_storage_warning_count = len(matches)
    if count:
        if None not in matches:
            report.kernel_storage_last_seen = max(matches).isoformat().replace("+00:00", "Z")
        report.warnings.append(
            f"Current boot kernel journal has {count} possible storage fault "
            f"{'records' if count != 1 else 'record'} in the recent sample. "
            "Review journalctl -k on the node."
        )


def _check_ext4_mounts(
    host: ProxmoxHost,
    report: ProxmoxMaintenanceReport,
    run_command: CommandRunner,
    *,
    allow_inactive_storage: bool,
) -> None:
    """An active pool can still reject writes with rw,emergency_ro."""
    try:
        result = run_command(host, """awk '$3 == "ext4" {print $1, $2, $4}' /proc/self/mounts""")
    except (OSError, subprocess.TimeoutExpired):
        result = None
    if result is None or result.returncode:
        report.warnings.append("Could not inspect ext4 mount options")
        return
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) != 3:
            report.warnings.append("Could not parse ext4 mount options")
            continue
        source, target, options = fields
        if "emergency_ro" not in options.split(","):
            continue
        device = source if re.fullmatch(r"/dev/[A-Za-z0-9_.+/-]{1,128}", source) else "device"
        messages = report.errors
        if allow_inactive_storage and target not in ("/", "/boot"):
            messages = report.warnings
        messages.append(f"Ext4 {device} is in emergency read-only mode (emergency_ro)")


def _collect_memory_diagnostics(
    host: ProxmoxHost,
    report: ProxmoxMaintenanceReport,
    run_command: CommandRunner,
) -> None:
    """Add read-only host memory and previous-boot diagnostics to an audit."""
    node_status = run_command(
        host,
        "pvesh get /nodes/$(hostname -s)/status --output-format json",
    )
    if node_status.returncode != 0:
        report.warnings.append(
            f"Could not inspect host memory: {_failure_detail(node_status)}"
        )
    else:
        try:
            status_data = json.loads(node_status.stdout or "{}")
            memory_data = status_data.get("memory") or {}
            swap_data = status_data.get("swap") or {}
            report.memory_used_bytes = int(memory_data.get("used") or 0)
            report.memory_total_bytes = int(memory_data.get("total") or 0)
            report.swap_used_bytes = int(swap_data.get("used") or 0)
            report.swap_total_bytes = int(swap_data.get("total") or 0)
        except (AttributeError, TypeError, ValueError, json.JSONDecodeError) as exc:
            report.warnings.append(f"Could not parse host memory status: {exc}")
        else:
            if (
                report.memory_total_bytes
                and report.memory_used_bytes is not None
                and report.memory_used_bytes / report.memory_total_bytes >= 0.9
            ):
                report.warnings.append("Host memory use is at least 90%")
            if (
                report.swap_total_bytes
                and report.swap_used_bytes is not None
                and report.swap_used_bytes / report.swap_total_bytes >= 0.5
            ):
                report.warnings.append("Host swap use is at least 50%")

    swap_status = run_command(host, SWAPON_STATUS_COMMAND)
    if swap_status.returncode != 0:
        report.warnings.append(
            f"Could not inspect host swap devices: {_failure_detail(swap_status)}"
        )
    else:
        report.swap_devices = parse_swapon_output(swap_status.stdout or "")
        if not report.swap_devices:
            report.warnings.append("No active host swap")
        zfs_devices = [
            device.name for device in report.swap_devices if device.zfs_backed
        ]
        if zfs_devices:
            report.errors.append(
                "ZFS zvol-backed swap can block the host under memory pressure: "
                + ", ".join(zfs_devices)
            )

    swappiness = run_command(host, "sysctl -n vm.swappiness")
    if swappiness.returncode != 0:
        report.warnings.append(
            f"Could not inspect vm.swappiness: {_failure_detail(swappiness)}"
        )
    else:
        try:
            report.swappiness = int(swappiness.stdout.strip())
        except ValueError:
            report.warnings.append("Could not parse vm.swappiness")
        else:
            if report.swappiness > 10:
                report.warnings.append(
                    f"vm.swappiness is {report.swappiness}; Proxmox host policy is 10"
                )

    boots = run_command(host, "journalctl --list-boots --no-pager")
    if boots.returncode != 0:
        report.previous_boot_available = None
        report.warnings.append(
            f"Could not inspect persistent boot journals: {_failure_detail(boots)}"
        )
    else:
        report.previous_boot_available = any(
            line.lstrip().startswith("-1 ")
            for line in boots.stdout.splitlines()
        )
        if not report.previous_boot_available:
            report.warnings.append(
                "Previous boot journal is unavailable; forced-lockup evidence may be lost"
            )

    if not report.previous_boot_available:
        return

    findings = run_command(
        host,
        "journalctl -b -1 -k --no-pager --quiet -o short-monotonic",
    )
    if findings.returncode != 0:
        report.warnings.append(
            f"Could not inspect previous boot kernel log: {_failure_detail(findings)}"
        )
        return
    if not findings.stdout.strip():
        report.warnings.append(
            "Previous boot kernel log is empty; fault evidence is unavailable"
        )
        return
    report.previous_boot_findings = [
        line.strip() for line in findings.stdout.splitlines()
        if _PREVIOUS_BOOT_PATTERN.search(line)
    ][-40:]
    if report.previous_boot_findings:
        report.warnings.append(
            f"Previous boot kernel log has {len(report.previous_boot_findings)} "
            "possible fault indicator(s)"
        )


def _collect_backup_diagnostics(
    host: ProxmoxHost, report: ProxmoxMaintenanceReport, run_command: CommandRunner,
    storage_entries: list[dict], max_age_hours: int, media_devices: set[str],
) -> None:
    pools = {}
    for entry in storage_entries:
        name = entry["storage"]
        if report.storage_states[name] != "active":
            continue
        content = entry.get("content")
        kind = entry.get("type")
        if not isinstance(content, str) or not isinstance(kind, str) or not kind.strip():
            report.errors.append(f"Cannot determine backup capability for storage {name}")
            return
        if "backup" in content.split(","):
            pools[name] = kind
    coverage = collect_backup_coverage(
        host, {g.vmid: "qemu" if g.guest_type == "vm" else "lxc" for g in report.running_guests},
        pools, max_age_hours=max_age_hours, media_devices=media_devices, run_command=run_command,
    )
    report.backup_coverage = coverage
    report.warnings.extend(coverage.warnings)
    for name in coverage.failed_pools:
        report.errors.append(f"Could not inspect backups in storage {name}")
    for guest in coverage.guests:
        if guest.issues:
            report.errors.append(f"Guest {guest.vmid} backup: " + ". ".join(guest.issues))


def collect_maintenance_report(
    host: ProxmoxHost, *, command_runner: CommandRunner | None = None,
    allow_inactive_storage: bool = False,
    backup_max_age_hours: int | None = None,
) -> ProxmoxMaintenanceReport:
    """Collect a read-only audit, optionally tolerating storage outages.

    Explicit setup restarts can help recover unavailable or stale storage and
    may stop a storage provider guest. Package updates and kernel-only cleanup
    also tolerate inactive guest storage; normal audits keep the strict default.
    """
    if backup_max_age_hours is not None:
        backup_max_age_hours = validate_positive_integer(str(backup_max_age_hours), "--max-age-hours")
    report = ProxmoxMaintenanceReport(host_name=host.name, address=host.address)
    run_command = command_runner or _run

    try:
        identity = run_command(host, "hostname -s")
    except (OSError, TimeoutError, subprocess.TimeoutExpired) as exc:
        report.errors.append(f"Node probe failed: {exc}")
        return report
    if identity.returncode != 0 or not identity.stdout.strip():
        report.errors.append(f"Node probe failed: {_failure_detail(identity)}")
        return report
    report.node_name = identity.stdout.strip().splitlines()[0]

    try:
        services = run_command(host, "systemctl is-active " + " ".join(CORE_SERVICES))
        if services.returncode != 0:
            report.errors.append(f"Core service probe failed: {_failure_detail(services)}")
        service_lines = [line.strip().lower() for line in services.stdout.splitlines()]
        if len(service_lines) != len(CORE_SERVICES):
            report.errors.append("Could not determine every core Proxmox service state")
        for index, service_name in enumerate(CORE_SERVICES):
            state = service_lines[index] if index < len(service_lines) else "unknown"
            report.service_states[service_name] = state
            if state != "active":
                report.errors.append(f"Core service {service_name} is {state}")

        cluster_config = run_command(host, "test -s /etc/pve/corosync.conf")
        if cluster_config.returncode == 0:
            report.clustered = True
            cluster_status = run_command(host, "pvecm status")
            if cluster_status.returncode != 0:
                report.quorate = False
                report.errors.append(
                    f"Could not read cluster status: {_failure_detail(cluster_status)}"
                )
            else:
                match = re.search(
                    r"^Quorate:\s*(Yes|No)\s*$",
                    cluster_status.stdout,
                    re.IGNORECASE | re.MULTILINE,
                )
                report.quorate = bool(match and match.group(1).lower() == "yes")
                if not report.quorate:
                    report.errors.append("Cluster is not quorate")
        elif cluster_config.returncode == 1:
            report.clustered = False
        else:
            report.errors.append(
                f"Could not determine cluster membership: {_failure_detail(cluster_config)}"
            )

        tasks = run_command(
            host,
            "pvenode task list --source active --output-format json",
        )
        if tasks.returncode != 0:
            report.errors.append(f"Could not list active tasks: {_failure_detail(tasks)}")
        else:
            try:
                task_data = json.loads(tasks.stdout)
            except (TypeError, ValueError) as exc:
                report.errors.append(f"Could not parse active task list: {exc}")
            else:
                if not isinstance(task_data, list):
                    report.errors.append("Active task response was not a JSON list")
                elif any(not isinstance(task, dict) for task in task_data):
                    report.errors.append("Active task response contains an invalid entry")
                else:
                    report.active_tasks = [_format_task(task) for task in task_data]
                    if report.active_tasks:
                        report.errors.append(
                            f"{len(report.active_tasks)} active Proxmox task(s)"
                        )

        guests: list[ContainerInfo] = []
        guest_inventory_complete = True
        for endpoint, guest_type in (("lxc", "lxc"), ("qemu", "vm")):
            result = run_command(
                host, f"pvesh get /nodes/$(hostname -s)/{endpoint} --output-format json",
            )
            if result.returncode != 0:
                report.errors.append(f"Could not list {guest_type} guests: {_failure_detail(result)}")
                guest_inventory_complete = False
                continue
            try:
                guests.extend(_parse_guest_inventory(result.stdout, guest_type))
            except (TypeError, ValueError) as exc:
                report.errors.append(f"Could not parse {guest_type} guest inventory: {exc}")
                guest_inventory_complete = False
        if len({guest.vmid for guest in guests}) != len(guests):
            report.errors.append("Guest inventory contains duplicate VMIDs across types")
            guest_inventory_complete = False
        guests.sort(key=lambda guest: guest.vmid)
        report.running_guests = [
            guest for guest in guests if guest.status.lower() == "running"
        ]
        report.locked_guests = [guest for guest in guests if guest.lock]
        if report.running_guests:
            report.warnings.append(f"{len(report.running_guests)} running guest(s)")
        if report.locked_guests:
            report.errors.append(f"{len(report.locked_guests)} locked guest(s)")

        storage_entries = None
        storage = run_command(
            host, "pvesh get /nodes/$(hostname -s)/storage --output-format json",
        )
        if storage.returncode != 0:
            report.errors.append(f"Could not read storage status: {_failure_detail(storage)}")
        else:
            try:
                report.storage_states, storage_entries = _parse_storage_status(storage.stdout)
            except (TypeError, ValueError) as exc:
                report.errors.append(f"Could not parse storage status: {exc}")
            else:
                if not any(state != "disabled" for state in report.storage_states.values()):
                    report.errors.append("No enabled Proxmox storage pools were reported")
                for storage_name, state in report.storage_states.items():
                    if state == "inactive":
                        if allow_inactive_storage:
                            report.warnings.append(
                                f"Storage {storage_name} is inactive; "
                                "dependent guests and jobs "
                                "may be unavailable until storage returns"
                            )
                        else:
                            report.errors.append(f"Storage {storage_name} is {state}")
                if any(
                    entry.get("type") == "lvmthin"
                    and report.storage_states[entry["storage"]] == "active"
                    for entry in storage_entries
                ):
                    _collect_thin_pool_diagnostics(host, report, run_command)

        _collect_filesystem_capacity(host, report, run_command)

        reboot_required = run_command(host, "test -f /var/run/reboot-required")
        if reboot_required.returncode in (0, 1):
            report.reboot_required = reboot_required.returncode == 0
            if report.reboot_required:
                report.warnings.append("Node already requires a reboot")
        else:
            report.errors.append(
                f"Could not check reboot-required state: {_failure_detail(reboot_required)}"
            )
        media_devices = _collect_smartd_diagnostics(host, report, run_command)
        _check_ext4_mounts(host, report, run_command, allow_inactive_storage=allow_inactive_storage)
        _collect_kernel_storage_diagnostics(host, report, run_command)
        _collect_memory_diagnostics(host, report, run_command)
        if backup_max_age_hours is not None and guest_inventory_complete and storage_entries is not None:
            _collect_backup_diagnostics(
                host, report, run_command, storage_entries, backup_max_age_hours, media_devices,
            )
    except (OSError, TimeoutError, subprocess.TimeoutExpired) as exc:
        report.errors.append(f"Maintenance probe failed: {exc}")

    return report


def collect_local_maintenance_report(
    *, allow_inactive_storage: bool = False,
) -> ProxmoxMaintenanceReport:
    """Run the same maintenance checks locally without requiring SSH to self."""
    def run_local(_host: ProxmoxHost, command: str) -> subprocess.CompletedProcess[str]:
        return run(command, check=False, capture_output=True, timeout=60)

    return collect_maintenance_report(
        ProxmoxHost(name="localhost", address="127.0.0.1"), command_runner=run_local,
        allow_inactive_storage=allow_inactive_storage,
    )


def _format_bytes(value: Optional[int]) -> str:
    if value is None:
        return "unknown"
    return f"{value / 1024 ** 3:.1f} GiB"


def _format_free_inodes(free: Optional[int], total: Optional[int]) -> str:
    if total is None:
        return "unknown"
    return "no fixed limit" if total == 0 else f"{free} free"


def _backup_age(seconds: int | None) -> str:
    if seconds is None:
        return "unknown"
    if seconds < 0:
        return "future"
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours}h{minutes:02d}m{seconds:02d}s"


def format_maintenance_report(report: ProxmoxMaintenanceReport) -> str:
    """Return a compact operator-facing maintenance report."""
    cluster = "unknown"
    if report.clustered is False:
        cluster = "standalone"
    elif report.clustered:
        cluster = "quorate" if report.quorate else "not quorate"

    service_text = ", ".join(
        f"{name}={state}" for name, state in report.service_states.items()
    ) or "unknown"
    storage_text = ", ".join(
        f"{name}={state}" for name, state in report.storage_states.items()
    ) or "unknown"
    smartd_text = (
        "unavailable" if report.smartd_warning_count is None else
        f"{report.smartd_warning_count} warning/error records "
        f"(up to {SMARTD_JOURNAL_LIMIT} entries, last 24 hours)"
    )
    kernel_storage_text = (
        "unavailable" if report.kernel_storage_warning_count is None else
        f"{report.kernel_storage_warning_count} possible storage fault records "
        f"(current boot, up to {_KERNEL_JOURNAL_LIMIT} entries, last 24 hours)"
    )
    if report.kernel_storage_last_seen:
        kernel_storage_text += f", latest at {report.kernel_storage_last_seen}"
    lines = [
        f"Proxmox maintenance audit: {report.host_name} ({report.address})",
        f"  node:           {report.node_name or 'unknown'}",
        f"  result:         {'HEALTHY' if report.healthy else 'UNHEALTHY'}",
        f"  reboot safety:  {'READY' if report.reboot_safe else 'BLOCKED'}",
        f"  cluster:        {cluster}",
        f"  services:       {service_text}",
        f"  active tasks:   {len(report.active_tasks)}",
        f"  running guests: {len(report.running_guests)}",
        f"  locked guests:  {len(report.locked_guests)}",
        f"  storage:        {storage_text}",
        f"  smartd journal: {smartd_text}",
        f"  kernel storage: {kernel_storage_text}",
        f"  root free:      {_format_bytes(report.root_free_bytes)}",
        f"  boot free:      {_format_bytes(report.boot_free_bytes)}",
        f"  root inodes:    {_format_free_inodes(report.root_free_inodes, report.root_total_inodes)}",
        f"  boot inodes:    {_format_free_inodes(report.boot_free_inodes, report.boot_total_inodes)}",
        "  host memory:    "
        f"{_format_bytes(report.memory_used_bytes)} / "
        f"{_format_bytes(report.memory_total_bytes)}",
        "  host swap:      "
        f"{_format_bytes(report.swap_used_bytes)} / "
        f"{_format_bytes(report.swap_total_bytes)}",
        "  swappiness:     "
        + ("unknown" if report.swappiness is None else str(report.swappiness)),
        "  prior boot log: "
        + (
            "unknown"
            if report.previous_boot_available is None
            else ("available" if report.previous_boot_available else "unavailable")
        ),
        "  reboot needed:  "
        + (
            "unknown"
            if report.reboot_required is None
            else str(report.reboot_required).lower()
        ),
    ]
    if report.backup_coverage:
        coverage = report.backup_coverage
        jobs = coverage.enabled_cluster_jobs
        lines.append(
            f"  backups:        {len(coverage.guests)} running guests, max age {coverage.max_age_hours}h, "
            f"pools: {', '.join(coverage.pools) or 'none'}"
        )
        lines.append(f"  enabled cluster backup jobs: {jobs if jobs is not None else 'unknown'}")
        for guest in coverage.guests:
            lines.append(
                f"  backup:         {guest.guest_type} {guest.vmid} "
                f"pool={guest.storage or '-'} age={_backup_age(guest.age_seconds)} "
                f"{'FAIL' if guest.issues else 'OK'}"
            )
    if report.active_tasks:
        lines.append("  tasks:          " + ", ".join(report.active_tasks))
    for pool in report.thin_pools:
        data = "unknown" if pool.data_percent is None else f"{pool.data_percent:.2f}%"
        metadata = "unknown" if pool.metadata_percent is None else f"{pool.metadata_percent:.2f}%"
        monitoring = "unknown" if pool.monitored is None else "on" if pool.monitored else "off"
        lines.append(
            f"  thin pool:      {pool.volume_group}/{pool.name}: "
            f"data={data}, metadata={metadata}, monitoring={monitoring}"
        )
    if report.running_guests:
        guests = ", ".join(
            f"{guest.vmid} ({guest.guest_type}, {guest.name or '-'})"
            for guest in report.running_guests
        )
        lines.append(f"  guests:         {guests}")
    for finding in report.previous_boot_findings:
        lines.append(f"  PRIOR BOOT: {finding}")
    for error in report.errors:
        lines.append(f"  ERROR: {error}")
    for warning in report.warnings:
        lines.append(f"  WARNING: {warning}")
    return "\n".join(lines)


__all__ = [
    "CORE_SERVICES",
    "MIN_ROOT_FREE_BYTES",
    "MIN_BOOT_FREE_BYTES",
    "MIN_ROOT_FREE_INODES",
    "MIN_BOOT_FREE_INODES",
    "ThinPoolState",
    "ProxmoxMaintenanceReport",
    "collect_maintenance_report",
    "collect_local_maintenance_report",
    "format_maintenance_report",
]
