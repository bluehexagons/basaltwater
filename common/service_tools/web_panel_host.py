"""Bounded, read-only filesystem and resource-pressure dashboard snapshots."""

from __future__ import annotations

import html
import json
import math
import os
import subprocess
import tempfile
from collections.abc import Callable
from typing import Any

from common.service_tools.web_panel_templates import render_heading
from common.service_tools.web_panel_refresh import reload_section
from lib.disk_utils import filesystem_usage_percent
from lib.validation import validate_filesystem_path
from lib.vm_storage import PLACED_ROOT


# Probe only local storage: remote and arbitrary FUSE mounts can block on I/O.
LOCAL_FILESYSTEM_TYPES = (
    "ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "vfat", "exfat",
    "f2fs", "ntfs", "ntfs3", "fuseblk", "bcachefs", "jfs", "reiserfs",
    "iso9660", "udf", "overlay",
)
_MAX_FILESYSTEMS = 32
_MAX_SNAPSHOT_BYTES = 256 * 1024

FILESYSTEM_STYLE = """
.filesystem-table { width: 100%; border-collapse: collapse; font-size: .85rem; }
.filesystem-table th, .filesystem-table td { padding: 12px; text-align: left; vertical-align: top;
  border-bottom: 1px solid var(--line); overflow-wrap: anywhere; }
.filesystem-table thead th { color: var(--muted); font-weight: 650; }
.filesystem-table tbody th { width: 28%; }
.filesystem-table .metric-description { font-weight: 400; }
.filesystem-table .metric-value { font-size: .95rem; }
.filesystem-table .critical { color: var(--bad); }
.filesystem-table .usage-level { margin-left: 6px; font-size: .75rem; letter-spacing: normal; }
.filesystem-table .critical meter::-moz-meter-bar { background: var(--bad); }
.filesystem-table .warning meter::-moz-meter-bar { background: var(--warning); }
.filesystem-tools { display: flex; flex-wrap: wrap; align-items: center; gap: 0 18px; margin-bottom: 4px; }
.filesystem-tools a { display: inline-flex; align-items: center; min-height: 44px; font-size: .85rem; }
.filesystem-tools .filesystem-note { margin-right: auto; }
.filesystem-table tr:has(.critical) th { box-shadow: inset 3px 0 var(--bad); }
.filesystem-table tr:has(.metric-value.warning):not(:has(.critical)) th { box-shadow: inset 3px 0 var(--warning); }
.filesystem-tools + .filesystem-note { margin: 0 0 12px; }
.filesystem-table .warning { color: var(--warning); }
.filesystem-note { color: var(--muted); font-size: .8rem; }
@media (max-width: 650px) {
  .filesystem-table, .filesystem-table tbody { display: block; }
  .filesystem-table thead { position: absolute; width: 1px; height: 1px; overflow: hidden;
    clip-path: inset(50%); }
  .filesystem-table tr { display: block; margin-bottom: 12px; padding: 4px;
    border: 1px solid var(--line); border-radius: 12px; background: var(--panel); }
  .filesystem-table tbody th, .filesystem-table td { display: block; width: auto; border: 0; padding: 8px 10px; }
  .filesystem-table td { display: grid; grid-template-columns: 4.4rem minmax(0, 1fr); align-items: baseline; }
  .filesystem-table td > * { grid-column: 2; }
  .filesystem-table td::before { grid-row: 1; content: attr(data-label); display: block; color: var(--muted);
    font-size: .75rem; margin-bottom: 5px; }
}
@media (max-width: 18rem) {
  .filesystem-table td { display: block; }
}
"""


def _issue(message: str) -> dict[str, str]:
    return {"kind": "filesystem_issue", "label": "Mounted storage", "value": "Unavailable", "description": message}


def _count(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 20:
        value = int(value)
    return value if isinstance(value, int) and 0 <= value <= 2**64 - 1 else None


def _filesystem(record: object) -> dict[str, str] | None:
    if not isinstance(record, dict) or record.get("fstype") not in LOCAL_FILESYSTEM_TYPES:
        return None
    target, source = record.get("target"), record.get("source")
    if not isinstance(target, str) or len(target) > 4096 or not os.path.isabs(target):
        return None
    try:
        validate_filesystem_path(target)
    except ValueError:
        return None
    if not isinstance(source, str) or not source or len(source) > 1024 or not source.isprintable():
        return None
    total, used, available = (_count(record.get(key)) for key in ("size", "used", "avail"))
    capacity = (
        total is not None and used is not None and available is not None
        and total > 0 and used + available <= total
    )
    percent = filesystem_usage_percent(used, available) if capacity else None
    inode_total, inode_used, inode_free = (_count(record.get(key)) for key in ("ino.total", "ino.used", "ino.avail"))
    inode_percent = (
        filesystem_usage_percent(inode_used, inode_total - inode_used)
        if inode_total and inode_used is not None and inode_free is not None
        and inode_used + inode_free <= inode_total else None
    )
    options = record.get("options")
    return {
        "kind": "filesystem", "label": target, "source": source, "fstype": record["fstype"],
        "value": f"{percent}% used" if percent is not None else "Unavailable",
        "description": "Mounted local filesystem", "percent": str(percent) if percent is not None else "",
        "total": str(total) if capacity else "", "available": str(available) if capacity else "",
        "inode_percent": str(inode_percent) if inode_percent is not None else "",
        "inode_free": str(inode_free) if inode_percent is not None else "",
        "inode_total": str(inode_total) if inode_percent is not None else "",
        "inode_status": "Not reported" if inode_total == 0 else "Unavailable",
        "read_only": ("yes" if "ro" in options.split(",") else "no") if isinstance(options, str) else "unknown",
    }


def collect_filesystems() -> list[dict[str, str]]:
    """Read local filesystem capacity in one timed, unprivileged subprocess."""

    # The panel's ProtectSystem/PrivateTmp namespace contains sandbox-only bind
    # mounts. PID 1 supplies the host mount table without entering its namespace.
    command = [
        "findmnt", "--task", "1", "--json", "--list", "--bytes", "--all", "--types", ",".join(LOCAL_FILESYSTEM_TYPES),
        "--output", "TARGET,SOURCE,FSTYPE,SIZE,USED,AVAIL,INO.TOTAL,INO.USED,INO.AVAIL,FSROOT,OPTIONS",
    ]
    # A temporary file bounds the amount read into memory, even on large hosts.
    try:
        with tempfile.TemporaryFile() as output:
            result = subprocess.run(command, stdout=output, stderr=subprocess.DEVNULL, check=False, timeout=2)
            output.seek(0)
            raw = output.read(_MAX_SNAPSHOT_BYTES + 1)
    except subprocess.TimeoutExpired:
        return [_issue("Local filesystem query timed out; a root-only snapshot is shown above.")]
    except OSError:
        return [_issue("Local filesystem query could not run; check that findmnt is installed.")]
    if result.returncode != 0 or len(raw) > _MAX_SNAPSHOT_BYTES:
        return [_issue("Host filesystem query failed or exceeded its output limit; check access to /proc/1/mountinfo and findmnt availability.")]
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return [_issue("Local filesystem query returned invalid data.")]
    records = payload.get("filesystems") if isinstance(payload, dict) else None
    if not isinstance(records, list):
        return [_issue("Local filesystem query returned no filesystem list.")]
    filesystems: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    rejected = 0
    for record in records:
        # Container layers and the directories that --storage-use places on a data
        # disk are intentionally excluded and do not indicate missing coverage.
        if isinstance(record, dict) and (
            record.get("fstype") == "overlay" and record.get("target") != "/"
            or str(record.get("fsroot", "")).startswith(PLACED_ROOT)
        ):
            continue
        filesystem = _filesystem(record)
        if filesystem is None:
            rejected += 1
            continue
        identity = (filesystem["source"], filesystem["fstype"], str(record.get("fsroot", "/")))
        # Keep the root mount when a bind alias appeared first in mountinfo.
        if identity in seen:
            if filesystem["label"] == "/":
                filesystems = [row for row in filesystems if (row["source"], row["fstype"], row["fsroot"]) != identity]
            else:
                continue
        seen.add(identity)
        filesystem["fsroot"] = identity[2]
        filesystems.append(filesystem)
    filesystems.sort(key=lambda row: (
        -_usage_level(_peak_usage(row)), row["label"] != "/", row["label"],
    ))
    issues = []
    if len(filesystems) > _MAX_FILESYSTEMS:
        issues.append(_issue(f"Showing {_MAX_FILESYSTEMS} of {len(filesystems)} local filesystems; inspect remaining mounts over SSH."))
    if rejected:
        issues.append(_issue(f"Omitted {rejected} unsupported or invalid mount records."))
    if not filesystems and not issues:
        issues.append(_issue("No supported mounted local filesystems were reported."))
    return [*filesystems[:_MAX_FILESYSTEMS], *issues]


def collect_pressure() -> list[dict[str, str]]:
    """Read Linux PSI averages; missing metrics are never reported as zero."""

    records = []
    for resource, label in (("cpu", "CPU pressure"), ("memory", "Memory pressure"), ("io", "I/O pressure")):
        try:
            with open(f"/proc/pressure/{resource}", encoding="utf-8") as file_obj:
                lines = file_obj.read(4096).splitlines()
            some = next(line for line in lines if line.startswith("some "))
            fields = dict(field.split("=", 1) for field in some.split()[1:])
            averages = [float(fields[key]) for key in ("avg10", "avg60", "avg300")]
            if any(not math.isfinite(value) or not 0 <= value <= 100 for value in averages):
                raise ValueError("Invalid pressure average")
        except (OSError, ValueError, KeyError, StopIteration):
            records.append({"kind": "pressure", "label": label, "value": "Unavailable", "description": "Kernel pressure metric is unsupported or unreadable"})
            continue
        records.append({
            "kind": "pressure", "label": label, "value": f"{averages[0]:.2f}% stalled",
            "description": f"10s average · 60s {averages[1]:.2f}% · 5m {averages[2]:.2f}%",
        })
    return records


def _peak_usage(row: dict[str, str]) -> int:
    return max(int(row.get("percent") or 0), int(row.get("inode_percent") or 0))


def _usage_level(percent: int) -> int:
    return 2 if percent >= 95 else 1 if percent >= 80 else 0


def _missing_usage(row: dict[str, str]) -> bool:
    return not row.get("percent") or (not row.get("inode_percent") and row.get("inode_status") != "Not reported")


def filesystem_summary(records: list[dict[str, str]]) -> dict[str, int | bool] | None:
    """Only report counts and coverage. Names and device details stay in HTML."""
    mounts = [row for row in records if row.get("kind") == "filesystem"]
    limited = any(row.get("kind") == "filesystem_issue" for row in records)
    if not mounts and not limited:
        return None
    levels = [_usage_level(_peak_usage(row)) for row in mounts]
    return {
        "total": len(mounts),
        "root": any(row["label"] == "/" and not _missing_usage(row) for row in mounts),
        "attention": sum(level > 0 for level in levels),
        "critical": levels.count(2),
        "limited": limited or any(_missing_usage(row) for row in mounts),
    }


def _usage(percent: str, label: str) -> str:
    if not percent:
        return '<span class="metric-value unavailable">Unavailable</span>'
    value = int(percent)
    tone, level = (("", ""), ("warning", "High"), ("critical", "Critical"))[_usage_level(value)]
    badge = f'<span class="usage-level">{level}</span>' if level else ""
    return (
        f'<span class="metric-value {tone}">{value}% used {badge}'
        f'<meter min="0" max="100" low="80" high="95" optimum="0" value="{value}" '
        f'aria-label="{html.escape(label, quote=True)}">{value}%</meter></span>'
    )


def render_filesystems(records: list[dict[str, str]], format_size: Callable[[int], str], *,
                       observed: str, filters: dict[str, str]) -> str:
    """Render escaped mount records as a table that stacks on small screens."""

    filesystems = [row for row in records if row.get("kind") == "filesystem"]
    issues = [row for row in records if row.get("kind") == "filesystem_issue"]
    if not filesystems and not issues:
        return ""
    rows = []
    for record in filesystems:
        target = record["label"]
        read_only = ' · <span class="badge warning">Read-only</span>' if record["read_only"] == "yes" else ""
        if record["read_only"] == "unknown":
            read_only = ' · <span class="badge warning">Access mode unavailable</span>'
        capacity = _usage(record["percent"], f"{target} space used")
        if record["total"]:
            capacity += f'<span class="metric-description">{format_size(int(record["available"]))} available of {format_size(int(record["total"]))}</span>'
        inodes = _usage(record["inode_percent"], f"{target} inodes used") if record["inode_percent"] else f'<span>{html.escape(record["inode_status"])}</span>'
        if record["inode_percent"]:
            inodes += f'<span class="metric-description">{int(record["inode_free"]):,} free of {int(record["inode_total"]):,}</span>'
        rows.append(
            f'<tr><th scope="row"><code>{html.escape(target)}</code>'
            f'<span class="metric-description">{html.escape(record["source"])} · {html.escape(record["fstype"])}{read_only}</span></th>'
            f'<td data-label="Space">{capacity}</td><td data-label="Inodes">{inodes}</td></tr>'
        )
    summary = f"{len(filesystems)} filesystem" + ("" if len(filesystems) == 1 else "s")
    if not filesystems:
        summary = "Inventory unavailable"
    unavailable = sum(_missing_usage(row) for row in filesystems)
    if unavailable:
        summary += f" · {unavailable} with unavailable metrics"
    notes = "".join(f'<p class="filesystem-note">{html.escape(issue["description"])}</p>' for issue in issues)
    table = f'''<table class="filesystem-table" role="table" aria-labelledby="filesystems-heading">
<thead><tr><th scope="col">Mount / device</th><th scope="col">Space</th><th scope="col">Inodes</th></tr></thead><tbody>{''.join(rows)}</tbody></table>''' if rows else ""
    return f'''<section aria-labelledby="filesystems-heading"><div class="section-heading"><div>
{render_heading("Mounted storage", "storage", heading_id="filesystems-heading")}</div><span class="count">{summary}</span></div>
<div class="filesystem-tools"><span class="filesystem-note">Snapshot · {observed}</span>
{reload_section("filesystems-heading", "Reload mount details", filters)}
<a href="/storage">Inspect root filesystem</a></div>
<p class="filesystem-note" data-mount-change hidden>Storage status changed since this snapshot. Reload mount details to update the rows below.</p>
{table}{notes}<p class="filesystem-note">High at 80% · Critical at 95% of space or inodes. Available space excludes reserved blocks. Shared volumes can report the same capacity.</p>
<details class="filesystem-note"><summary>What these readings mean</summary>
<p>Running out of inodes can prevent new files even with space left. Read-only mounts may be intentional. Network mounts, virtual filesystems and container layers are excluded.</p>
<p>The storage scan covers the root filesystem only. For a separate mount, check space with <code>df -h</code> and inodes with <code>df -i</code> on the host.</p></details></section>'''


def _format_bytes(value: int) -> str:
    size = float(max(0, value))
    for suffix in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or suffix == "TiB":
            precision = 0 if suffix in {"B", "KiB", "MiB"} else 1
            return f"{size:.{precision}f} {suffix}"
        size /= 1024
    return "0 B"


def _format_uptime(seconds: float) -> str:
    total_minutes = max(0, int(seconds // 60))
    days, remaining_minutes = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(remaining_minutes, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _homebox_probe_port(record: dict[str, Any]) -> int | None:
    """Return a validated local HomeBox probe port from a service record."""

    probe = record.get("probe")
    if not isinstance(probe, dict) or probe.get("kind") != "homebox":
        return None
    port = probe.get("port")
    if isinstance(port, bool) or not isinstance(port, int):
        return None
    return port if 1024 <= port <= 65535 else None
