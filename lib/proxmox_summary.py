"""Proxmox node resource summary: CPU, memory, storage, and guest counts."""

from __future__ import annotations

import json
import math
import subprocess
from dataclasses import dataclass, field

from lib.proxmox_guest import _ssh_opts, _ssh_run
from lib.proxmox_hosts import ProxmoxHost
from lib.validators import validate_host


class ProxmoxSummaryError(Exception):
    """Raised when the node summary cannot be fetched or parsed."""


@dataclass
class NodeSummary:
    """Resource snapshot for a single Proxmox node."""

    node_name: str
    cpu_usage: float        # 0.0 – 1.0
    cpu_count: int
    memory_used: int        # bytes
    memory_total: int       # bytes
    swap_used: int          # bytes
    swap_total: int         # bytes
    disk_used: int          # bytes (root filesystem)
    disk_total: int         # bytes
    uptime_seconds: int
    guests_running: int = 0
    guests_stopped: int = 0
    load_avg: list[float] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-serializable resource record."""

        return {
            "node_name": self.node_name,
            "cpu_usage": self.cpu_usage,
            "cpu_count": self.cpu_count,
            "memory_used": self.memory_used,
            "memory_total": self.memory_total,
            "swap_used": self.swap_used,
            "swap_total": self.swap_total,
            "disk_used": self.disk_used,
            "disk_total": self.disk_total,
            "uptime_seconds": self.uptime_seconds,
            "guests_running": self.guests_running,
            "guests_stopped": self.guests_stopped,
            "load_avg": list(self.load_avg),
        }


def _read(host: ProxmoxHost, cmd: str, label: str) -> str:
    try:
        result = _ssh_run(host.address, host.user, _ssh_opts(host.ssh_key), cmd, quiet=True)
    except subprocess.TimeoutExpired as exc:
        raise ProxmoxSummaryError(f"Timed out reading {label} from {host.address}") from exc
    except OSError as exc:
        raise ProxmoxSummaryError(f"Could not read {label} from {host.address}: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip() or "no error output"
        raise ProxmoxSummaryError(f"Could not read {label} from {host.address}: {detail}")
    return result.stdout


def _integer(value: object, field_name: str, *, minimum: int = 0) -> int:
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    if type(value) is not int or value < minimum:
        raise ValueError(f"invalid {field_name}")
    return value


def _number(value: object, field_name: str) -> float:
    try:
        if isinstance(value, bool):
            raise ValueError
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"invalid {field_name}") from None
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"invalid {field_name}")
    return number


def _capacity(
    data: dict[str, object], field_name: str, *, minimum_total: int = 1,
) -> tuple[int, int]:
    section = data.get(field_name)
    if not isinstance(section, dict):
        raise ValueError(f"invalid {field_name}")
    used = _integer(section.get("used"), f"{field_name}.used")
    total = _integer(section.get("total"), f"{field_name}.total", minimum=minimum_total)
    if used > total:
        raise ValueError(f"{field_name}.used exceeds {field_name}.total")
    return used, total


def _parse_node_status(stdout: str) -> NodeSummary:
    node_name, _, status_json = stdout.partition("\n")
    if not validate_host(node_name):
        raise ValueError("invalid local node name")
    data = json.loads(status_json)
    if not isinstance(data, dict):
        raise ValueError("node status must be an object")
    cpuinfo = data.get("cpuinfo")
    if not isinstance(cpuinfo, dict):
        raise ValueError("invalid cpuinfo")
    loadavg = data.get("loadavg", [])
    if not isinstance(loadavg, list):
        raise ValueError("invalid loadavg")
    memory_used, memory_total = _capacity(data, "memory")
    disk_used, disk_total = _capacity(data, "rootfs")
    swap_used, swap_total = (
        _capacity(data, "swap", minimum_total=0) if "swap" in data else (0, 0)
    )
    return NodeSummary(
        node_name=node_name,
        cpu_usage=0.0,
        cpu_count=_integer(cpuinfo.get("cpus"), "cpuinfo.cpus", minimum=1),
        memory_used=memory_used,
        memory_total=memory_total,
        swap_used=swap_used,
        swap_total=swap_total,
        disk_used=disk_used,
        disk_total=disk_total,
        uptime_seconds=_integer(data.get("uptime", 0), "uptime"),
        load_avg=[_number(value, "loadavg") for value in loadavg],
    )


def _parse_node_cpu(stdout: str, node_name: str) -> float:
    rows = json.loads(stdout)
    if not isinstance(rows, list):
        raise ValueError("cluster node resources must be a list")
    local = [
        row for row in rows
        if isinstance(row, dict) and row.get("node") == node_name
    ]
    if len(local) != 1 or local[0].get("status") != "online":
        raise ValueError("expected one online entry for the local node")
    cpu_usage = _number(local[0].get("cpu"), "local node CPU usage")
    if cpu_usage > 1:
        raise ValueError("invalid local node CPU usage")
    return cpu_usage


def get_node_summary(host: ProxmoxHost) -> NodeSummary:
    """Fetch CPU, memory, storage, and guest counts for a Proxmox node."""
    from lib.proxmox_manage import _parse_pct_list, _parse_qm_list

    status = _read(
        host,
        'node=$(hostname -s) && printf "%s\\n" "$node" && '
        'pvesh get "/nodes/$node/status" --output-format json',
        "node status",
    )
    try:
        summary = _parse_node_status(status)
        # A fresh pvesh process has no previous CPU sample. pvestatd
        # publishes measured CPU utilization through the cluster resource API.
        resources = _read(
            host, "pvesh get /cluster/resources --type node --output-format json", "node CPU usage",
        )
        summary.cpu_usage = _parse_node_cpu(resources, summary.node_name)
    except ValueError as exc:
        raise ProxmoxSummaryError(f"Invalid node summary from {host.address}: {exc}") from exc

    guests = _parse_pct_list(_read(host, "pct list", "container inventory"))
    guests.extend(_parse_qm_list(_read(host, "qm list", "VM inventory")))
    summary.guests_running = sum(guest.status.lower() == "running" for guest in guests)
    summary.guests_stopped = len(guests) - summary.guests_running
    return summary


def format_node_summary(summary: NodeSummary) -> str:
    """Return a human-readable multi-line string for a :class:`NodeSummary`."""
    lines = [
        f"  Node:    {summary.node_name}",
        f"  CPU:     {_bar(summary.cpu_usage)}  "
        f"{summary.cpu_usage * 100:.1f}%  ({summary.cpu_count} cores)",
        f"  Memory:  {_bar(summary.memory_used / max(1, summary.memory_total))}  "
        f"{_fmt_bytes(summary.memory_used)} / {_fmt_bytes(summary.memory_total)}",
    ]
    if summary.swap_total > 0:
        lines.append(
            f"  Swap:    {_bar(summary.swap_used / max(1, summary.swap_total))}  "
            f"{_fmt_bytes(summary.swap_used)} / {_fmt_bytes(summary.swap_total)}"
        )
    lines.append(
        f"  Root FS: {_bar(summary.disk_used / max(1, summary.disk_total))}  "
        f"{_fmt_bytes(summary.disk_used)} / {_fmt_bytes(summary.disk_total)}"
    )
    if summary.load_avg:
        load_str = "  ".join(f"{v:.2f}" for v in summary.load_avg[:3])
        lines.append(f"  Load:    {load_str}")
    hours, rem = divmod(summary.uptime_seconds, 3600)
    lines.append(f"  Uptime:  {hours}h {rem // 60}m")
    lines.append(
        f"  Guests:  {summary.guests_running} running, "
        f"{summary.guests_stopped} stopped"
    )
    return "\n".join(lines)


def _bar(fraction: float, width: int = 20) -> str:
    filled = round(max(0.0, min(1.0, fraction)) * width)
    return f"[{'#' * filled}{'.' * (width - filled)}]"


def _fmt_bytes(b: int) -> str:
    if b >= 1024 ** 3:
        return f"{b / 1024 ** 3:.1f} GiB"
    if b >= 1024 ** 2:
        return f"{b / 1024 ** 2:.0f} MiB"
    return f"{b / 1024:.0f} KiB"


__all__ = [
    "NodeSummary",
    "ProxmoxSummaryError",
    "format_node_summary",
    "get_node_summary",
]
