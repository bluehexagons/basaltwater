#!/usr/bin/env python3
"""Proxmox guest management against a host over SSH.

Provides helpers for:
- Listing guests (``pct list`` + ``qm list``).
- Querying status, config, and resource usage for a single guest.
- Starting, rebooting, pausing, resuming, and stopping guests.
- Inspecting and configuring guest startup order.
- Destroying guests (caller is expected to handle confirmation).
- Health-checking a guest (status + ping + optional SSH probe).
- Reconfiguring guests (CPU, memory, arbitrary ``pct``/``qm`` options).
- Resizing guest disks.
- Snapshot management (create, list, rollback, delete).
- Configuring native Proxmox notification webhooks.

All commands run via ``ssh root@<node>`` using the existing
:mod:`lib.proxmox_node` SSH helpers so behaviour stays consistent with the
provisioning path.
"""

from __future__ import annotations

import base64
import json
import math
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from typing import Optional
import urllib.parse

from lib.proxmox_hosts import ProxmoxHost
from lib.proxmox_guest import ProvisionError, _proxmox_ssh_command, _ssh_opts, _ssh_run
from lib.proxmox_lifecycle import parse_guest_startup
from lib.proxmox_tasks import ProxmoxTaskError, resize_vm_disk, vm_disk_resize_command
from lib.types import StrList
from lib.validation import validate_network_ip, validate_no_control_characters, validate_positive_integer
from lib.validators import validate_host, validate_ip_address


class ProxmoxManageError(Exception):
    """Raised when a management operation fails on the Proxmox host."""


@dataclass
class ContainerInfo:
    """One row returned from ``pct list``/``qm list`` plus optional enrichment."""

    vmid: int
    status: str
    name: str
    guest_type: str = "lxc"
    lock: Optional[str] = None
    ip: Optional[str] = None


@dataclass(frozen=True)
class GuestStats:
    """Current guest state and resource counters reported by Proxmox."""

    vmid: int
    guest_type: str
    status: str
    cpu_usage: Optional[float] = None
    cpu_count: int = 0
    memory_used: int = 0
    memory_total: int = 0
    swap_used: int = 0
    swap_total: int = 0
    disk_used: int = 0
    disk_total: int = 0
    disk_read: int = 0
    disk_written: int = 0
    network_in: int = 0
    network_out: int = 0
    uptime_seconds: int = 0


@dataclass(frozen=True)
class GuestAutostart:
    """Typed Proxmox guest boot and shutdown ordering settings."""

    enabled: bool
    order: Optional[int] = None
    start_delay: Optional[int] = None
    shutdown_timeout: Optional[int] = None


@dataclass
class HealthReport:
    """Result of :func:`health_check` for a single guest."""

    vmid: int
    status: str
    guest_type: Optional[str] = None
    pingable: Optional[bool] = None
    ssh_open: Optional[bool] = None
    ip: Optional[str] = None
    notes: list[str] = field(default_factory=list)
    probe_ssh: bool = True

    @property
    def healthy(self) -> bool:
        return (self.status == "running" and self.ip is not None and self.pingable is True
                and (not self.probe_ssh or self.ssh_open is True))


@dataclass
class SnapshotInfo:
    """One snapshot entry returned by ``pct listsnapshot``/``qm listsnapshot``."""

    name: str
    description: str = ""
    is_current: bool = False


@dataclass
class ProxmoxWebhookNotificationConfig:
    """Configuration for native Proxmox webhook notifications."""

    endpoint_name: str
    matcher_name: str
    url: str
    severities: list[str] = field(default_factory=list)


_GUEST_OPTION_RE = re.compile(r"^[a-z][a-z0-9-]*$")
_SNAPSHOT_NAME_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{1,39}")
_DISK_SIZE_RE = re.compile(r"[0-9]+[KkMmGgTt]")


def _validate_guest_option(name: str) -> None:
    if not _GUEST_OPTION_RE.match(name):
        raise ValueError(
            f"Invalid guest option name: {name!r}. "
            "Use lowercase letters, digits, and hyphens."
        )


DEFAULT_NOTIFICATION_ENDPOINT = "basaltwater-webhook"
DEFAULT_NOTIFICATION_MATCHER = "basaltwater-system"
DEFAULT_NOTIFICATION_SEVERITIES = ["info", "notice", "warning", "error", "unknown"]
_NOTIFICATION_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,62}$")


def _run_on_host(
    host: ProxmoxHost,
    cmd: str,
    *,
    dry_run: bool = False,
    log_cmd: Optional[str] = None,
    timeout: int = 120,
    bounded: bool = False,
    quiet: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Execute ``cmd`` on ``host`` over SSH, returning the completed process."""
    opts = _ssh_opts(host.ssh_key)
    if bounded and not dry_run:
        # Recovery observations must not wait on an interactive authentication
        # prompt. OpenSSH uses the first value supplied for an option.
        ssh_cmd = _proxmox_ssh_command(
            host.address, host.user, ["-o", "BatchMode=yes", *opts], cmd
        )
        return subprocess.run(ssh_cmd, capture_output=True, text=True, timeout=timeout)
    return _ssh_run(
        host.address, host.user, opts, cmd, dry_run=dry_run,
        log_cmd=log_cmd, timeout=timeout, quiet=quiet,
    )


def _run_power_command(
    host: ProxmoxHost,
    vmid: int,
    guest_type: str,
    cmd: str,
    *,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    """Submit a power command once and report state if its SSH wait expires."""
    try:
        return _run_on_host(host, cmd, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        tool = "qm" if guest_type == "vm" else "pct"
        observed = "unavailable"
        try:
            result = _run_on_host(
                host, f"{tool} status {int(vmid)}", timeout=30, bounded=True
            )
            if result.returncode == 0:
                observed = _parse_status_output(result.stdout)
        except (OSError, subprocess.TimeoutExpired):
            pass
        # A matching state cannot prove a reboot completed or that a native task
        # is finished. Keep callers (including destroy) from proceeding.
        raise ProxmoxManageError(
            f"{cmd} timed out on {host.address}; observed state: {observed}. "
            "The operation outcome is uncertain; inspect the Proxmox task log "
            "and guest state before retrying."
        ) from exc


def _looks_like_missing_guest(result: subprocess.CompletedProcess[str], vmid: int) -> bool:
    vmid = int(vmid)
    missing = re.compile(
        rf"(?:CT {vmid}|Configuration file '(?:/etc/pve/)?(?:nodes/[^/'\s]+/)?lxc/{vmid}\.conf') does not exist",
        re.IGNORECASE,
    )
    text = "\n".join(filter(None, [result.stdout, result.stderr]))
    return any(missing.fullmatch(line.strip()) for line in text.splitlines())


def _parse_status_output(stdout: str) -> str:
    out = (stdout or "").strip()
    if ":" in out:
        return out.split(":", 1)[1].strip() or "unknown"
    return out or "unknown"


def _run_guest_command(
    host: ProxmoxHost,
    vmid: int,
    pct_cmd: str,
    qm_cmd: str,
    *,
    dry_run: bool = False,
    log_cmd: Optional[str] = None,
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run a read-only pct/qm command pair or preview an update."""
    if dry_run:
        display = log_cmd if log_cmd is not None else f"{pct_cmd} || {qm_cmd}"
        result = _run_on_host(host, pct_cmd, dry_run=True, log_cmd=display)
        return result, "unknown"

    pct_result = _run_on_host(host, pct_cmd, log_cmd=log_cmd)
    if pct_result.returncode == 0:
        return pct_result, "lxc"
    if not _looks_like_missing_guest(pct_result, vmid):
        return pct_result, "lxc"
    qm_result = _run_on_host(host, qm_cmd, log_cmd=log_cmd)
    return qm_result, "vm"


def _get_guest_status(host: ProxmoxHost, vmid: int) -> tuple[str, str]:
    """Return ``(guest_type, status)`` for ``vmid``."""
    result, guest_type = _run_guest_command(
        host,
        vmid,
        f"pct status {int(vmid)}",
        f"qm status {int(vmid)}",
    )
    if result.returncode != 0:
        tool = "qm" if guest_type == "vm" else "pct"
        raise ProxmoxManageError(
            f"{tool} status {vmid} failed on {host.address}: "
            f"{(result.stderr or result.stdout or '').strip() or 'unknown error'}"
        )
    return guest_type, _parse_status_output(result.stdout)


def _run_guest_update(
    host: ProxmoxHost,
    vmid: int,
    pct_cmd: str,
    qm_cmd: str,
    *,
    dry_run: bool = False,
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Identify the guest type before submitting a single update."""
    if dry_run:
        return _run_guest_command(host, vmid, pct_cmd, qm_cmd, dry_run=True)
    # Update failures can refer to absent snapshots, volumes or locks. Only a
    # read-only status probe can select the tool for a mutation.
    guest_type, _status = _get_guest_status(host, vmid)
    cmd = qm_cmd if guest_type == "vm" else pct_cmd
    return _run_on_host(host, cmd), guest_type


def _parse_pct_list(stdout: str) -> list[ContainerInfo]:
    """Parse ``pct list`` output into :class:`ContainerInfo` rows."""
    rows: list[ContainerInfo] = []
    lines = [ln for ln in (stdout or "").splitlines() if ln.strip()]
    if not lines:
        return rows
    header = lines[0].split()
    if not header or header[0].upper() != "VMID":
        # Some pct versions emit no header; assume all lines are data.
        data_lines = lines
    else:
        data_lines = lines[1:]
    for line in data_lines:
        parts = line.split()
        if not parts:
            continue
        try:
            vmid = int(parts[0])
        except ValueError:
            continue
        status = parts[1] if len(parts) >= 2 else "unknown"
        # pct list columns: VMID Status [Lock] Name
        if len(parts) == 2:
            name = ""
            lock: Optional[str] = None
        elif len(parts) == 3:
            name = parts[2]
            lock = None
        else:
            # Heuristic: if the third token is a recognised lock keyword treat
            # it as the Lock column; otherwise treat everything after status as
            # the name (names can contain spaces in rare cases via display).
            third = parts[2]
            if third in {
                "backup", "create", "destroyed", "disk", "fstrim",
                "migrate", "mounted", "rollback", "snapshot",
                "snapshot-delete",
            }:
                lock = third
                name = " ".join(parts[3:])
            else:
                lock = None
                name = " ".join(parts[2:])
        rows.append(ContainerInfo(vmid=vmid, status=status, name=name, guest_type="lxc", lock=lock))
    return rows


def _parse_qm_list(stdout: str) -> list[ContainerInfo]:
    """Parse ``qm list`` output into :class:`ContainerInfo` rows."""
    rows: list[ContainerInfo] = []
    lines = [ln for ln in (stdout or "").splitlines() if ln.strip()]
    if not lines:
        return rows
    header = lines[0].split()
    if len(header) >= 3 and header[0].upper() == "VMID" and header[1].upper() == "NAME":
        data_lines = lines[1:]
    elif header and header[0].isdigit():
        data_lines = lines
    else:
        return rows
    for line in data_lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        try:
            vmid = int(parts[0])
        except ValueError:
            continue
        name = parts[1]
        status = parts[2]
        rows.append(ContainerInfo(vmid=vmid, status=status, name=name, guest_type="vm"))
    return rows


def list_containers(
    host: ProxmoxHost, *, dry_run: bool = False
) -> list[ContainerInfo]:
    """Return Proxmox guests on ``host`` (sorted by VMID)."""
    if dry_run:
        return []
    pct_result = _run_on_host(host, "pct list")
    if pct_result.returncode != 0:
        raise ProxmoxManageError(
            f"pct list failed on {host.address}: "
            f"{(pct_result.stderr or pct_result.stdout or '').strip() or 'no output'}"
        )
    qm_result = _run_on_host(host, "qm list")
    if qm_result.returncode != 0:
        raise ProxmoxManageError(
            f"qm list failed on {host.address}: "
            f"{(qm_result.stderr or qm_result.stdout or '').strip() or 'no output'}"
        )
    rows_by_vmid: dict[int, ContainerInfo] = {
        row.vmid: row for row in _parse_pct_list(pct_result.stdout)
    }
    for row in _parse_qm_list(qm_result.stdout):
        rows_by_vmid[row.vmid] = row
    rows = list(rows_by_vmid.values())
    rows.sort(key=lambda r: r.vmid)
    return rows


_NET0_IP_RE = re.compile(r"\bip=([^,\s]+)")


def get_container_ip(
    host: ProxmoxHost, vmid: int, *, dry_run: bool = False
) -> Optional[str]:
    """Return the configured IPv4 address from guest config (no CIDR)."""
    if dry_run:
        return None
    try:
        return _configured_guest_ip(get_container_config(host, vmid))
    except ProxmoxManageError:
        return None


def _configured_guest_ip(config: dict[str, str]) -> Optional[str]:
    for field in ("net0", "ipconfig0"):
        match = _NET0_IP_RE.search(config.get(field, ""))
        if not match:
            continue
        address = match.group(1).split("/", 1)[0].strip()
        return address if validate_ip_address(address) else None
    return None


def get_container_status(host: ProxmoxHost, vmid: int) -> str:
    """Return the textual status from ``pct status``/``qm status``."""
    _guest_type, status = _get_guest_status(host, vmid)
    return status


def _nonnegative_number(data: dict[str, str], key: str) -> int:
    raw = data.get(key, "0")
    try:
        return max(0, int(raw))
    except ValueError:
        # Older output and fractional LXC CPU limits can use decimal notation.
        try:
            return max(0, int(float(raw)))
        except (ValueError, OverflowError):
            return 0


def _get_guest_cpu_sample(host: ProxmoxHost, vmid: int, guest_type: str) -> Optional[float]:
    """Read the CPU sample published by pvestatd for the running local guest."""
    try:
        result = _run_on_host(
            host,
            "hostname -s && pvesh get /cluster/resources --type vm --output-format json",
            quiet=True,
        )
        if result.returncode != 0:
            return None
        node_name, _, resources_json = (result.stdout or "").partition("\n")
        rows = json.loads(resources_json)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if not validate_host(node_name) or not isinstance(rows, list):
        return None
    native_type = "qemu" if guest_type == "vm" else "lxc"
    local = [
        row for row in rows
        if isinstance(row, dict) and row.get("vmid") == vmid
        and row.get("node") == node_name and row.get("type") == native_type
    ]
    if len(local) != 1 or local[0].get("status") != "running":
        return None
    cpu = local[0].get("cpu")
    if type(cpu) not in (int, float) or cpu < 0:
        return None
    try:
        usage = float(cpu)
    except OverflowError:
        return None
    return usage if math.isfinite(usage) else None


def get_guest_stats(host: ProxmoxHost, vmid: int) -> GuestStats:
    """Return live CPU, memory, disk, network, and uptime counters."""
    result, guest_type = _run_guest_command(
        host,
        vmid,
        f"pct status {int(vmid)} --verbose",
        f"qm status {int(vmid)} --verbose",
    )
    if result.returncode != 0:
        tool = "qm" if guest_type == "vm" else "pct"
        raise ProxmoxManageError(
            f"{tool} status {vmid} --verbose failed on {host.address}: "
            f"{(result.stderr or result.stdout or '').strip() or 'unknown error'}"
        )
    values: dict[str, str] = {}
    for line in (result.stdout or "").splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        values[key.strip().lower()] = value.strip()
    status = values.get("qmpstatus") if guest_type == "vm" else None
    status = status or values.get("status") or "unknown"
    cpu_usage = 0.0 if status == "stopped" else None
    if status == "running":
        # These one-shot CLI calls have no prior CPU sample to measure against.
        cpu_usage = _get_guest_cpu_sample(host, int(vmid), guest_type)
    return GuestStats(
        vmid=int(vmid),
        guest_type=guest_type,
        status=status,
        cpu_usage=cpu_usage,
        cpu_count=_nonnegative_number(values, "cpus"),
        memory_used=_nonnegative_number(values, "mem"),
        memory_total=_nonnegative_number(values, "maxmem"),
        swap_used=_nonnegative_number(values, "swap"),
        swap_total=_nonnegative_number(values, "maxswap"),
        disk_used=_nonnegative_number(values, "disk"),
        disk_total=_nonnegative_number(values, "maxdisk"),
        disk_read=_nonnegative_number(values, "diskread"),
        disk_written=_nonnegative_number(values, "diskwrite"),
        network_in=_nonnegative_number(values, "netin"),
        network_out=_nonnegative_number(values, "netout"),
        uptime_seconds=_nonnegative_number(values, "uptime"),
    )


def start_container(host: ProxmoxHost, vmid: int) -> None:
    """Start a guest on ``host``; idempotent if already running."""
    guest_type, current = _get_guest_status(host, vmid)
    if current == "running":
        return
    cmd = f"qm start {int(vmid)}" if guest_type == "vm" else f"pct start {int(vmid)}"
    result = _run_power_command(host, vmid, guest_type, cmd)
    if result.returncode != 0:
        tool = "qm" if guest_type == "vm" else "pct"
        raise ProxmoxManageError(
            f"{tool} start {vmid} failed on {host.address}: "
            f"{(result.stderr or '').strip() or 'unknown error'}"
        )


def stop_container(
    host: ProxmoxHost,
    vmid: int,
    *,
    force: bool = False,
    timeout: Optional[int] = None,
) -> None:
    """Stop a guest.

    By default uses guest shutdown (graceful). When ``force`` is True it uses
    the immediate stop command. ``timeout`` is passed to graceful shutdown.
    Idempotent if already stopped.
    """
    if timeout is not None and timeout < 0:
        raise ValueError("timeout must be >= 0")
    guest_type, current = _get_guest_status(host, vmid)
    if current == "stopped":
        return
    _stop_guest(host, vmid, guest_type, force=force, timeout=timeout)


def _stop_guest(
    host: ProxmoxHost,
    vmid: int,
    guest_type: str,
    *,
    force: bool,
    timeout: Optional[int] = None,
) -> None:
    if guest_type == "vm":
        cmd = f"qm stop {int(vmid)}" if force else f"qm shutdown {int(vmid)}"
    else:
        cmd = f"pct stop {int(vmid)}" if force else f"pct shutdown {int(vmid)}"
    if timeout is not None and not force:
        cmd += f" --timeout {timeout}"
    transport_timeout = max(120, timeout + 60) if timeout is not None and not force else 120
    result = _run_power_command(host, vmid, guest_type, cmd, timeout=transport_timeout)
    if result.returncode != 0:
        raise ProxmoxManageError(
            f"{cmd} failed on {host.address}: "
            f"{(result.stderr or '').strip() or 'unknown error'}"
        )


def reboot_guest(
    host: ProxmoxHost,
    vmid: int,
    *,
    timeout: Optional[int] = None,
) -> None:
    """Cleanly reboot a running guest and apply pending configuration."""
    if timeout is not None and timeout < 0:
        raise ValueError("timeout must be >= 0")
    guest_type, current = _get_guest_status(host, vmid)
    if current == "stopped":
        raise ProxmoxManageError(
            f"Guest {vmid} is stopped; use the start command instead."
        )
    tool = "qm" if guest_type == "vm" else "pct"
    cmd = f"{tool} reboot {int(vmid)}"
    if timeout is not None:
        cmd += f" --timeout {timeout}"
    transport_timeout = max(120, timeout + 60) if timeout is not None else 120
    result = _run_power_command(host, vmid, guest_type, cmd, timeout=transport_timeout)
    if result.returncode != 0:
        raise ProxmoxManageError(
            f"{cmd} failed on {host.address}: "
            f"{(result.stderr or result.stdout or '').strip() or 'unknown error'}"
        )


def suspend_guest(host: ProxmoxHost, vmid: int) -> None:
    """Pause a running guest, using ``pct suspend`` or ``qm suspend``."""
    guest_type, current = _get_guest_status(host, vmid)
    if guest_type == "vm" and current in {"paused", "suspended"}:
        return
    if current == "stopped":
        raise ProxmoxManageError(
            f"Guest {vmid} is stopped; start it before pausing it."
        )
    cmd = f"qm suspend {int(vmid)}" if guest_type == "vm" else f"pct suspend {int(vmid)}"
    result = _run_power_command(host, vmid, guest_type, cmd)
    if result.returncode != 0:
        raise ProxmoxManageError(
            f"{cmd} failed on {host.address}: "
            f"{(result.stderr or result.stdout or '').strip() or 'unknown error'}"
        )


def resume_guest(host: ProxmoxHost, vmid: int) -> None:
    """Resume a paused guest, using ``pct resume`` or ``qm resume``."""
    guest_type, current = _get_guest_status(host, vmid)
    if guest_type == "vm" and current == "running":
        return
    if guest_type == "vm" and current == "stopped":
        raise ProxmoxManageError(
            f"Guest {vmid} is stopped; use the start command instead."
        )
    if guest_type == "lxc" and current == "running":
        raise ProxmoxManageError(f"Container {vmid} is already running; cannot resume it.")
    # An inactive LXC checkpoint reports stopped. Let pct validate the checkpoint.
    cmd = f"qm resume {int(vmid)}" if guest_type == "vm" else f"pct resume {int(vmid)}"
    result = _run_power_command(host, vmid, guest_type, cmd)
    if result.returncode != 0:
        raise ProxmoxManageError(
            f"{cmd} failed on {host.address}: "
            f"{(result.stderr or result.stdout or '').strip() or 'unknown error'}"
        )


def destroy_container(
    host: ProxmoxHost,
    vmid: int,
    *,
    purge: bool = True,
    force: bool = False,
) -> None:
    """Destroy a guest.

    The guest is stopped first if needed. ``purge`` removes the guest
    from backup, replication and HA configs as well. ``force`` requests an
    immediate stop instead of a graceful shutdown.
    """
    # Status must be known before choosing the provider-specific destructive
    # command.  Treating an unavailable host as an LXC guest could otherwise
    # turn a transient SSH failure into an unsafe `pct destroy` attempt.
    guest_type, current = _get_guest_status(host, vmid)
    if current != "stopped":
        _stop_guest(host, vmid, guest_type, force=force)
    flags: StrList = []
    if guest_type == "vm":
        if purge:
            flags.extend(["--purge", "1"])
        cmd = shlex.join(["qm", "destroy", str(int(vmid)), *flags])
    else:
        if purge:
            flags.append("--purge")
        if force:
            flags.append("--force")
        cmd = f"pct destroy {int(vmid)}"
        if flags:
            cmd += " " + " ".join(flags)
    result = _run_on_host(host, cmd)
    if result.returncode != 0:
        tool = "qm" if guest_type == "vm" else "pct"
        raise ProxmoxManageError(
            f"{tool} destroy {vmid} failed on {host.address}: "
            f"{(result.stderr or '').strip() or 'unknown error'}"
        )


def get_container_config(
    host: ProxmoxHost, vmid: int, *, dry_run: bool = False
) -> dict[str, str]:
    """Return the current guest configuration for ``vmid`` as a key/value dict."""
    if dry_run:
        return {}
    result, guest_type = _run_guest_command(
        host,
        vmid,
        f"pct config {int(vmid)}",
        f"qm config {int(vmid)}",
    )
    if result.returncode != 0:
        tool = "qm" if guest_type == "vm" else "pct"
        raise ProxmoxManageError(
            f"{tool} config {vmid} failed on {host.address}: "
            f"{(result.stderr or result.stdout or '').strip() or 'no output'}"
        )
    config: dict[str, str] = {}
    for line in (result.stdout or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" in line:
            key, _, value = line.partition(":")
            config[key.strip()] = value.strip()
    return config


def get_guest_autostart(host: ProxmoxHost, vmid: int) -> GuestAutostart:
    """Return typed guest start-at-boot and ordering settings."""
    config = get_container_config(host, vmid)
    try:
        startup = {
            key: int(value)
            for key, value in parse_guest_startup(config.get("startup", "")).items()
        }
    except ProvisionError as exc:
        raise ProxmoxManageError(f"Invalid startup settings for guest {vmid}: {exc}") from exc
    enabled = config.get("onboot", "0").strip().lower() in {
        "1",
        "on",
        "true",
        "yes",
    }
    return GuestAutostart(
        enabled=enabled,
        order=startup.get("order"),
        start_delay=startup.get("up"),
        shutdown_timeout=startup.get("down"),
    )


def configure_guest_autostart(
    host: ProxmoxHost,
    vmid: int,
    *,
    enabled: bool,
    order: Optional[int] = None,
    start_delay: Optional[int] = None,
    shutdown_timeout: Optional[int] = None,
) -> None:
    """Set typed start-at-boot and optional staggered startup settings."""
    schedule = {
        "order": order,
        "up": start_delay,
        "down": shutdown_timeout,
    }
    if any(value is not None and value < 0 for value in schedule.values()):
        raise ValueError("autostart order and delays must be >= 0")
    if not enabled and any(value is not None for value in schedule.values()):
        raise ValueError("autostart order and delays require enabled=True")

    options = {"onboot": "1" if enabled else "0"}
    if any(value is not None for value in schedule.values()):
        current = get_guest_autostart(host, vmid)
        merged = {
            "order": current.order,
            "up": current.start_delay,
            "down": current.shutdown_timeout,
        }
        for key, value in schedule.items():
            if value is not None:
                merged[key] = value
        startup = ",".join(
            f"{key}={merged[key]}"
            for key in ("order", "up", "down")
            if merged[key] is not None
        )
        options["startup"] = startup
    reconfigure_container(host, vmid, options)


def get_container_pending(
    host: ProxmoxHost, vmid: int, *, dry_run: bool = False
) -> dict[str, str]:
    """Return pending (unapplied) configuration changes for ``vmid``.

    Returns option -> new-value, with ``<deleted>`` marking pending removals.
    Native ``cur`` records describe current configuration and are omitted.
    """
    if dry_run:
        return {}
    result, guest_type = _run_guest_command(
        host,
        vmid,
        f"pct pending {int(vmid)}",
        f"qm pending {int(vmid)}",
    )
    if result.returncode != 0:
        tool = "qm" if guest_type == "vm" else "pct"
        raise ProxmoxManageError(
            f"{tool} pending {vmid} failed on {host.address}: "
            f"{(result.stderr or result.stdout or '').strip() or 'no output'}"
        )
    pending: dict[str, str] = {}
    for line in (result.stdout or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        option, separator, value = line.partition(":")
        prefix, _, key = option.partition(" ")
        if separator and _GUEST_OPTION_RE.fullmatch(key):
            if prefix == "new":
                pending[key] = value.strip()
            elif prefix == "del":
                pending[key] = "<deleted>"
    return pending


def reconfigure_container(
    host: ProxmoxHost,
    vmid: int,
    options: dict[str, str],
    *,
    dry_run: bool = False,
) -> None:
    """Apply ``pct set``/``qm set`` options to ``vmid`` on ``host``.

    ``options`` maps option names (e.g. ``"cores"``) to string values.
    Changes that require a guest restart are queued as pending by Proxmox.
    """
    if not options:
        return
    for name in options:
        _validate_guest_option(name)
    pct_parts: list[str] = ["pct", "set", str(int(vmid))]
    qm_parts: list[str] = ["qm", "set", str(int(vmid))]
    for name, value in options.items():
        pct_parts.extend([f"--{name}", value])
        qm_parts.extend([f"--{name}", value])
    pct_cmd = shlex.join(pct_parts)
    qm_cmd = shlex.join(qm_parts)
    result, guest_type = _run_guest_update(
        host,
        vmid,
        pct_cmd,
        qm_cmd,
        dry_run=dry_run,
    )
    if result.returncode != 0:
        tool = "qm" if guest_type == "vm" else "pct"
        raise ProxmoxManageError(
            f"{tool} set {vmid} failed on {host.address}: "
            f"{(result.stderr or result.stdout or '').strip() or 'unknown error'}"
        )


def modify_container(
    host: ProxmoxHost,
    vmid: int,
    *,
    cores: Optional[int] = None,
    memory_mb: Optional[int] = None,
    dry_run: bool = False,
) -> None:
    """Change CPU cores and/or memory allocation for ``vmid`` on ``host``.

    ``cores`` sets the number of vCPU cores. ``memory_mb`` sets RAM in
    mebibytes (1 GiB = 1024 MiB). Both changes may require a guest
    restart to take effect on a running guest.
    """
    options: dict[str, str] = {}
    if cores is not None:
        if cores < 1:
            raise ValueError(f"cores must be >= 1, got {cores}")
        options["cores"] = str(cores)
    if memory_mb is not None:
        if memory_mb < 16:
            raise ValueError(f"memory_mb must be >= 16, got {memory_mb}")
        options["memory"] = str(memory_mb)
    if not options:
        raise ValueError("At least one of cores or memory_mb must be provided")
    reconfigure_container(host, vmid, options, dry_run=dry_run)


def resize_container_disk(
    host: ProxmoxHost,
    vmid: int,
    volume: str,
    size: str,
    *,
    dry_run: bool = False,
) -> None:
    """Increase a guest disk, verifying the native task result for QEMU VMs.

    ``volume`` is the volume name (e.g. ``"rootfs"``). ``size`` is the new
    absolute size with a unit suffix, e.g. ``"20G"``. Proxmox only supports
    increasing disk size. Unit suffixes are normalized to uppercase. A failed
    or uncertain resize is never automatically replayed.
    """
    vmid = validate_positive_integer(str(vmid), "VMID")
    _validate_guest_option(volume)
    if not _DISK_SIZE_RE.fullmatch(size) or int(size[:-1]) == 0:
        raise ValueError(
            f"Invalid disk size: {size!r}. Use a positive integer followed by "
            "K, M, G, or T (e.g. '20G')."
        )
    size = size.upper()
    pct_cmd = shlex.join(["pct", "resize", str(vmid), volume, size])
    vm_cmd = vm_disk_resize_command(vmid, volume, size)
    if dry_run:
        _run_guest_command(host, vmid, pct_cmd, vm_cmd, dry_run=True)
        return
    guest_type, _status = _get_guest_status(host, vmid)
    if guest_type == "vm":
        try:
            resize_vm_disk(
                vmid, volume, size,
                lambda command, *, timeout: _run_on_host(host, command, timeout=timeout),
            )
        except ProxmoxTaskError as exc:
            raise ProxmoxManageError(f"{exc} Host: {host.address}.") from exc
        return
    label = f"pct resize {vmid} {volume} {size}"
    recovery = (
        "Inspect the Proxmox task log and disk state before retrying; "
        "the resize was not replayed."
    )
    # A remote watchdog bounds execution after authentication, including in a
    # terminal where the shared SSH helper deliberately allows passphrase waits.
    try:
        result = _run_on_host(
            host, f"timeout --kill-after=10s 3600s {pct_cmd}", timeout=3660
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ProxmoxManageError(
            f"{label} completion is uncertain on {host.address}: {exc}. {recovery}"
        ) from exc
    if result.returncode != 0:
        raise ProxmoxManageError(
            f"{label} failed on {host.address}; completion may be uncertain: "
            f"{(result.stderr or result.stdout or '').strip() or 'unknown error'}. {recovery}"
        )


def unlock_guest(
    host: ProxmoxHost,
    vmid: int,
    *,
    dry_run: bool = False,
) -> None:
    """Remove a management lock from ``vmid`` on ``host``.

    Proxmox sets a lock during backup, migration, and other operations; if
    a job aborts mid-run the lock can get stuck. ``pct unlock``/``qm unlock``
    clears it.
    """
    result, guest_type = _run_guest_update(
        host,
        vmid,
        shlex.join(["pct", "unlock", str(int(vmid))]),
        shlex.join(["qm", "unlock", str(int(vmid))]),
        dry_run=dry_run,
    )
    if result.returncode != 0:
        tool = "qm" if guest_type == "vm" else "pct"
        raise ProxmoxManageError(
            f"{tool} unlock {vmid} failed on {host.address}: "
            f"{(result.stderr or result.stdout or '').strip() or 'unknown error'}"
        )


def _validate_snapshot_name(name: str) -> None:
    if not _SNAPSHOT_NAME_RE.fullmatch(name):
        raise ValueError(
            f"Invalid snapshot name: {name!r}. "
            "Use a letter followed by letters, digits, underscores, or hyphens (2–40 characters)."
        )


def _parse_listsnapshot(stdout: str) -> list[SnapshotInfo]:
    """Parse ``pct listsnapshot``/``qm listsnapshot`` output into snapshot rows."""
    snapshots: list[SnapshotInfo] = []
    for line in (stdout or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        # Native pct/qm trees prefix every snapshot with `->, indented by depth.
        text = re.sub(r"^`?->\s*", "", stripped)
        parts = text.split(None, 1)
        if not parts:
            continue
        snap_name = parts[0]
        is_current = snap_name == "current"
        if snap_name.lower() in {"name", "snapname"}:
            continue
        description = parts[1].strip() if len(parts) > 1 else ""
        snapshots.append(
            SnapshotInfo(name=snap_name, description=description, is_current=is_current)
        )
    return snapshots


def list_snapshots(
    host: ProxmoxHost,
    vmid: int,
    *,
    dry_run: bool = False,
) -> list[SnapshotInfo]:
    """Return snapshots for ``vmid`` on ``host`` (sorted by name)."""
    if dry_run:
        return []
    result, _guest_type = _run_guest_command(
        host,
        vmid,
        f"pct listsnapshot {int(vmid)}",
        f"qm listsnapshot {int(vmid)}",
    )
    if result.returncode != 0:
        raise ProxmoxManageError(
            f"listsnapshot {vmid} failed on {host.address}: "
            f"{(result.stderr or result.stdout or '').strip() or 'unknown error'}"
        )
    return sorted(_parse_listsnapshot(result.stdout), key=lambda s: s.name)


def snapshot_guest(
    host: ProxmoxHost,
    vmid: int,
    name: str,
    *,
    description: str = "",
    dry_run: bool = False,
) -> None:
    """Create a snapshot named ``name`` for ``vmid`` on ``host``."""
    _validate_snapshot_name(name)
    pct_parts = ["pct", "snapshot", str(int(vmid)), name]
    qm_parts = ["qm", "snapshot", str(int(vmid)), name]
    if description:
        pct_parts += ["--description", description]
        qm_parts += ["--description", description]
    result, guest_type = _run_guest_update(
        host,
        vmid,
        shlex.join(pct_parts),
        shlex.join(qm_parts),
        dry_run=dry_run,
    )
    if result.returncode != 0:
        tool = "qm" if guest_type == "vm" else "pct"
        raise ProxmoxManageError(
            f"{tool} snapshot {vmid} {name!r} failed on {host.address}: "
            f"{(result.stderr or result.stdout or '').strip() or 'unknown error'}"
        )


def rollback_guest(
    host: ProxmoxHost,
    vmid: int,
    name: str,
    *,
    dry_run: bool = False,
) -> None:
    """Roll back ``vmid`` to snapshot ``name`` on ``host``."""
    _validate_snapshot_name(name)
    result, guest_type = _run_guest_update(
        host,
        vmid,
        shlex.join(["pct", "rollback", str(int(vmid)), name]),
        shlex.join(["qm", "rollback", str(int(vmid)), name]),
        dry_run=dry_run,
    )
    if result.returncode != 0:
        tool = "qm" if guest_type == "vm" else "pct"
        raise ProxmoxManageError(
            f"{tool} rollback {vmid} {name!r} failed on {host.address}: "
            f"{(result.stderr or result.stdout or '').strip() or 'unknown error'}"
        )


def delete_snapshot(
    host: ProxmoxHost,
    vmid: int,
    name: str,
    *,
    dry_run: bool = False,
) -> None:
    """Delete snapshot ``name`` for ``vmid`` on ``host``."""
    _validate_snapshot_name(name)
    result, guest_type = _run_guest_update(
        host,
        vmid,
        shlex.join(["pct", "delsnapshot", str(int(vmid)), name]),
        shlex.join(["qm", "delsnapshot", str(int(vmid)), name]),
        dry_run=dry_run,
    )
    if result.returncode != 0:
        tool = "qm" if guest_type == "vm" else "pct"
        raise ProxmoxManageError(
            f"{tool} delsnapshot {vmid} {name!r} failed on {host.address}: "
            f"{(result.stderr or result.stdout or '').strip() or 'unknown error'}"
        )


def install_webhook_notifications(
    host: ProxmoxHost,
    url: str,
    *,
    endpoint_name: str = DEFAULT_NOTIFICATION_ENDPOINT,
    matcher_name: str = DEFAULT_NOTIFICATION_MATCHER,
    severities: Optional[list[str]] = None,
    send_test: bool = False,
    dry_run: bool = False,
) -> ProxmoxWebhookNotificationConfig:
    """Configure Proxmox's native webhook notifier for system notifications.

    This uses Proxmox VE's notification API through ``pvesh``. It creates or
    updates a webhook endpoint with a JSON body compatible with basaltwater'
    notification payload shape, then creates or updates a matcher that routes
    matching severities to that endpoint. No local hook script is installed.
    """
    config = _validate_webhook_config(
        url=url,
        endpoint_name=endpoint_name,
        matcher_name=matcher_name,
        severities=severities,
    )
    commands = _build_webhook_notification_commands(config)
    redacted = _build_webhook_notification_commands(
        ProxmoxWebhookNotificationConfig(
            endpoint_name=config.endpoint_name,
            matcher_name=config.matcher_name,
            url=_redact_url(config.url),
            severities=config.severities,
        )
    )
    for command, display in zip(commands, redacted):
        if dry_run:
            print(f"  [DRY-RUN] {display}")
        try:
            # Native diagnostics and transport exceptions can echo URL credentials.
            result = _run_on_host(host, command, dry_run=dry_run, log_cmd=display, quiet=True)
        except (OSError, subprocess.TimeoutExpired):
            raise ProxmoxManageError(
                f"Proxmox notification configuration could not be verified on {host.address}; "
                "inspect the node's notification configuration before retrying"
            ) from None
        if result.returncode != 0:
            raise ProxmoxManageError(
                f"Proxmox notification command failed on {host.address} "
                f"(exit {result.returncode}); inspect the node's notification configuration"
            )
    if send_test:
        send_webhook_test_notification(
            host,
            config.endpoint_name,
            dry_run=dry_run,
        )
    return config


def send_webhook_test_notification(
    host: ProxmoxHost,
    endpoint_name: str = DEFAULT_NOTIFICATION_ENDPOINT,
    *,
    dry_run: bool = False,
) -> None:
    """Ask Proxmox to send a native test notification to a webhook endpoint."""
    _validate_notification_id(endpoint_name, "endpoint name")
    cmd = shlex.join([
        "pvesh", "create", f"/cluster/notifications/targets/{endpoint_name}/test",
    ])
    try:
        result = _run_on_host(host, cmd, dry_run=dry_run, quiet=True)
    except (OSError, subprocess.TimeoutExpired):
        raise ProxmoxManageError(
            f"Proxmox test notification completion is uncertain on {host.address}; "
            "inspect the receiver before retrying"
        ) from None
    if result.returncode != 0:
        raise ProxmoxManageError(
            f"Proxmox test notification failed on {host.address} (exit {result.returncode}); "
            "inspect the node's notification configuration and receiver"
        )


def _validate_webhook_config(
    *,
    url: str,
    endpoint_name: str,
    matcher_name: str,
    severities: Optional[list[str]],
) -> ProxmoxWebhookNotificationConfig:
    _validate_notification_id(endpoint_name, "endpoint name")
    _validate_notification_id(matcher_name, "matcher name")
    if endpoint_name == matcher_name:
        raise ValueError("Proxmox notification endpoint and matcher names must differ")
    try:
        validate_no_control_characters(url, "webhook URL")
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("missing HTTP host")
        if ":" in parsed.hostname:
            validate_network_ip(parsed.hostname, "webhook host")
        elif not validate_host(parsed.hostname):
            raise ValueError("invalid HTTP host")
        parsed.port  # Reject malformed ports before contacting the node.
    except ValueError:
        raise ValueError("Invalid webhook URL; use an HTTP(S) URL with a valid host and port") from None

    selected = severities or list(DEFAULT_NOTIFICATION_SEVERITIES)
    allowed = set(DEFAULT_NOTIFICATION_SEVERITIES)
    bad = [sev for sev in selected if sev not in allowed]
    if bad:
        raise ValueError(f"Invalid Proxmox notification severities: {', '.join(bad)}")

    return ProxmoxWebhookNotificationConfig(
        endpoint_name=endpoint_name,
        matcher_name=matcher_name,
        url=url,
        severities=selected,
    )


def _validate_notification_id(value: str, label: str) -> None:
    if not _NOTIFICATION_ID_RE.fullmatch(value):
        raise ValueError(
            f"Invalid Proxmox notification {label}: {value!r}. "
            "Use a letter followed by letters, numbers, '_' or '-' (max 63 chars)."
        )


def _build_webhook_notification_commands(
    config: ProxmoxWebhookNotificationConfig,
) -> list[str]:
    endpoint_path = f"/cluster/notifications/endpoints/webhook/{config.endpoint_name}"
    matcher_path = f"/cluster/notifications/matchers/{config.matcher_name}"

    endpoint_create = shlex.join([
        "pvesh", "create", "/cluster/notifications/endpoints/webhook",
        "--name", config.endpoint_name,
        "--url", config.url,
        "--method", "post",
        "--header", _pve_property("Content-Type", "application/json"),
        "--body", _base64(_webhook_body_template()),
        "--comment", "basaltwater Proxmox system notifications",
    ])
    endpoint_set = shlex.join([
        "pvesh", "set", endpoint_path,
        "--url", config.url,
        "--method", "post",
        "--header", _pve_property("Content-Type", "application/json"),
        "--body", _base64(_webhook_body_template()),
        "--comment", "basaltwater Proxmox system notifications",
    ])

    matcher_args = [
        "--target", config.endpoint_name,
        "--comment", "Route Proxmox system notifications to basaltwater",
    ]
    for severity in config.severities:
        matcher_args.extend(["--match-severity", severity])
    matcher_create = shlex.join([
        "pvesh", "create", "/cluster/notifications/matchers",
        "--name", config.matcher_name,
        *matcher_args,
    ])
    matcher_set = shlex.join([
        "pvesh", "set", matcher_path,
        *matcher_args,
    ])

    return [
        _upsert_pvesh_command(endpoint_path, endpoint_set, endpoint_create),
        _upsert_pvesh_command(matcher_path, matcher_set, matcher_create),
    ]


def _upsert_pvesh_command(path: str, set_cmd: str, create_cmd: str) -> str:
    return (
        f"if pvesh get {shlex.quote(path)} >/dev/null 2>&1; "
        f"then {set_cmd}; else {create_cmd}; fi"
    )


def _webhook_body_template() -> str:
    """Return Proxmox Handlebars JSON body for basaltwater-style webhooks."""
    return """{
  "subject": "Proxmox: {{ escape title }}",
  "job": "proxmox",
  "status": "{{ severity }}",
  "message": "{{ escape message }}",
  "details": "severity={{ severity }}\\ntype={{#if fields.type}}{{ escape fields.type }}{{/if}}\\nfields={{ escape (json fields) }}",
  "hostname": "{{#if fields.hostname}}{{ escape fields.hostname }}{{/if}}"
}"""


def _pve_property(name: str, value: str) -> str:
    return f"name={name},value={_base64(value)}"


def _base64(value: str) -> str:
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


def _redact_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    return "<redacted-url>" + ("?<redacted-query>" if parsed.query else "")


def _health_probe(host: ProxmoxHost, command: str, timeout: int, name: str,
                  notes: list[str]) -> Optional[bool]:
    try:
        result = _run_on_host(host, command, timeout=timeout + 30, quiet=True)
    except subprocess.TimeoutExpired:
        notes.append(f"{name} probe timed out connecting to or running on the Proxmox host")
        return None
    except (OSError, subprocess.SubprocessError):
        notes.append(f"{name} probe could not be executed on the Proxmox host")
        return None
    output = (result.stdout or "").strip()
    if result.returncode == 0 and output in {"OK", "FAIL"}:
        return output == "OK"
    notes.append(f"{name} probe result unavailable on the Proxmox host (exit {result.returncode})")
    return None


def health_check(
    host: ProxmoxHost,
    vmid: int,
    *,
    probe_ssh: bool = True,
    timeout: int = 3,
) -> HealthReport:
    """Check guest status, static IPv4, ping and optionally TCP port 22."""
    timeout = validate_positive_integer(str(timeout), "health probe timeout")
    report = HealthReport(vmid=vmid, status="unknown", probe_ssh=probe_ssh)
    if not probe_ssh:
        report.notes.append("SSH port probe skipped (--no-ssh)")
    try:
        report.guest_type, report.status = _get_guest_status(host, vmid)
    except ProxmoxManageError as exc:
        report.notes.append(str(exc))
        return report
    except (OSError, subprocess.SubprocessError):
        report.notes.append("Guest status unavailable from Proxmox host")
        return report

    try:
        ip = _configured_guest_ip(get_container_config(host, vmid))
    except (ProxmoxManageError, OSError, subprocess.SubprocessError):
        report.notes.append("Guest configuration unavailable from Proxmox host")
        return report
    report.ip = ip
    if not ip:
        report.notes.append(
            "No IPv4 static address configured on net0/ipconfig0; DHCP addresses are not discovered"
        )
        return report

    if report.status != "running":
        report.notes.append(f"Guest is not running (status={report.status})")
        return report

    ping_cmd = (
        f"ping -c 1 -W {timeout} {shlex.quote(ip)} >/dev/null 2>&1; "
        'rc=$?; case "$rc" in 0) echo OK;; 1) echo FAIL;; *) exit "$rc";; esac'
    )
    report.pingable = _health_probe(host, ping_cmd, timeout, "Ping", report.notes)

    if probe_ssh:
        probe = shlex.quote(f"</dev/tcp/{ip}/22")
        ssh_cmd = (f"timeout {timeout} bash -c {probe} ; "
                   'rc=$?; case "$rc" in 0) echo OK;; 1|124) echo FAIL;; *) exit "$rc";; esac')
        report.ssh_open = _health_probe(host, ssh_cmd, timeout, "SSH port", report.notes)

    return report
