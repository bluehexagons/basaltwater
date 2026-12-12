#!/usr/bin/env python3
"""Render Proxmox inventory and run its separate, fixed snapshot exporter."""

from __future__ import annotations

import html
import ipaddress
import os
import sys
import urllib.parse
from collections.abc import Callable
from datetime import datetime, timezone

SOURCE_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
if SOURCE_ROOT not in sys.path:
    sys.path.insert(0, SOURCE_ROOT)

from common.service_tools.web_panel_proxmox_views import (
    SCRIPT, SCRIPT_CSP, ProxmoxQuery, filter_guests, render_allocations,
    render_filters, render_guest_details, render_health, render_tasks,
)
from lib.proxmox_panel import export_snapshot
from lib.validators import validate_host


STYLE = """
.proxmox-panel { container-type: inline-size; }
.proxmox-panel .catalog-nav { margin: 0; gap: 4px 16px; }
.proxmox-panel .catalog-nav .refresh-link { margin-left: auto; }
.proxmox-panel .overview-grid { margin-bottom: 16px; }
.proxmox-panel .diagnostic-filters { grid-template-columns: repeat(auto-fit,minmax(min(100%,13rem),1fr));
  gap: 12px; font-size: .85rem; }
.proxmox-panel .diagnostic-filters > div { display: flex; align-items: center; flex-wrap: wrap; gap: 12px; }
.proxmox-panel .diagnostic-filters p { grid-column: 1 / -1; margin: 0; }
.proxmox-panel .diagnostic-filters :is(input,select) { font-weight: 400; }
.proxmox-table { background: var(--panel); font-variant-numeric: tabular-nums; }
.proxmox-table caption { background: var(--bg); color: var(--muted); font-size: .8rem; }
.proxmox-table thead { background: var(--accent-soft); }
.proxmox-table tbody tr:focus-within { background: var(--bg); }
.proxmox-table :is(th,td) { border-color: var(--divider); }
.proxmox-table .row-action { white-space: normal; max-width: 100%; }
.proxmox-table a { color: var(--accent); text-underline-offset: 4px; }
.proxmox-panel .badge { text-transform: none; max-width: 100%; }
.proxmox-panel h3 { margin: 24px 0 12px; font-size: 1.1rem; padding-top: 14px; border-top: 1px solid var(--divider); }
.proxmox-panel .pve-return { display: block; width: fit-content; margin-left: auto; font-size: .82rem; }
.proxmox-panel h4 { margin: 18px 0 8px; }
.proxmox-panel .pve-address { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 6px; }
.proxmox-panel .pve-address input { flex: 1 1 8rem; width: 100%; min-width: 0; max-width: 23rem; padding: 8px;
  border: 1px solid var(--line); border-radius: 6px; background: var(--panel); color: var(--text); font: inherit; }
.proxmox-panel .pve-address button { width: auto; min-height: 44px; padding: 8px; font-size: .8rem; }
.proxmox-panel .pve-address [role="status"]:not(:empty) { flex-basis: 100%; }
.proxmox-panel .proxmox-table tbody th { width: auto; }
.proxmox-panel .pve-tags { margin-top: 4px; }
@container (min-width: 58rem) {
  .proxmox-panel .diagnostic-filters { grid-template-columns: repeat(4,minmax(0,1fr)); }
  .proxmox-panel .diagnostic-filters > div { grid-column: span 2; }
  .proxmox-table :is(th,td) { padding-inline: 8px; }
  .proxmox-table[data-pve-guests] { table-layout: fixed; }
  .proxmox-table[data-pve-guests] thead th:nth-child(1) { width: 20%; }
  .proxmox-table[data-pve-guests] thead :is(th:nth-child(2),th:nth-child(6)) { width: 10%; }
  .proxmox-table[data-pve-guests] thead :is(th:nth-child(3),th:nth-child(4)) { width: 11%; }
  .proxmox-table[data-pve-guests] thead th:nth-child(5) { width: 14%; }
}
@container (max-width: 58rem) {
  .proxmox-table, .proxmox-table tbody, .proxmox-table caption { display: block; background: transparent; }
  .proxmox-table thead { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
  .proxmox-table tbody { display: grid; gap: 12px; }
  .proxmox-table tbody tr { display: grid; grid-template-columns: repeat(auto-fit,minmax(min(100%,10rem),1fr));
    background: var(--panel); margin: 0; padding: 0; border: 1px solid var(--divider); border-radius: 10px; }
  .proxmox-table tbody th, .proxmox-table td { display: block; border: 0; padding: 8px 12px; min-width: 0; }
  .proxmox-table tbody th { grid-column: 1 / -1; background: var(--accent-soft); border-radius: 9px 9px 0 0; }
  .proxmox-table td::before { content: attr(data-label); display: block; color: var(--muted);
    font-size: .75rem; margin-bottom: 4px; font-weight: 650; }
  .proxmox-table td[data-label="Addresses / applications"] { grid-column: 1/-1; }
  .proxmox-panel .pve-tags .badge { background: var(--panel); }
}
@container (max-width: 34rem) {
  .proxmox-panel .catalog-nav .refresh-link { margin-left: 0; }
  .proxmox-panel .overview-grid .metric:last-child { grid-column: 1/-1; min-height: auto; }
  .proxmox-panel .diagnostic-filters { padding: 12px; grid-template-columns: repeat(2,minmax(0,1fr)); }
  .proxmox-panel .diagnostic-filters :is(label:first-child,label:last-of-type,div) { grid-column: 1/-1; }
  .proxmox-panel .diagnostic-filters button { width: auto; }
  .proxmox-table tbody tr { grid-template-columns: repeat(2,minmax(0,1fr)); }
}
@container (max-width: 19rem) {
  .proxmox-panel .diagnostic-filters, .proxmox-table tbody tr { grid-template-columns: minmax(0,1fr); }
}
"""


def native_url(manifest: dict) -> str | None:
    """Use the configured native service address, including bracketed IPv6."""
    for service in manifest.get("services", []):
        if not isinstance(service, dict) or service.get("label") != "Proxmox VE":
            continue
        url = service.get("url")
        if not isinstance(url, str) or len(url) > 2048 or any(ord(char) <= 32 for char in url):
            continue
        try:
            parsed = urllib.parse.urlsplit(url)
            if (parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password
                    and parsed.port == 8006 and parsed.path == "/" and not parsed.query and not parsed.fragment):
                return url
        except ValueError:
            continue
    host = manifest.get("host")
    if not isinstance(host, str):
        return None
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if not validate_host(host):
            return None
    else:
        host = f"[{address}]" if address.version == 6 else str(address)
    return f"https://{host}:8006/"


def _resource_url(base: str, resource: str, kind: str, *, tasks: bool = False) -> str:
    # Proxmox StateProvider v1: view, resource, task tab, then resource tabs.
    tokens = ["0", "=" + urllib.parse.quote(resource, safe=""), "4", "", "", "", "", "", "", ""]
    tokens[{"node": 3, "storage": 4, "qemu": 7, "lxc": 8}[kind]] = "4" if tasks else "5"
    return base + "#v1:" + ":".join(tokens)


def _badge(status: str) -> str:
    tone = ("success" if status in {"running", "available", "online", "success"} else "error"
            if status in {"failed", "offline", "unavailable"} else "" if status in {"stopped", "Template"} else "warning")
    return f'<span class="badge {tone}">{html.escape(status.capitalize())}</span>'


def _metric(label: str, value: str, description: str) -> str:
    return (f'<div class="metric"><dt>{html.escape(label)}</dt><dd><span class="metric-value">{html.escape(value)}</span>'
            f'<span class="metric-description">{html.escape(description)}</span></dd></div>')


def _link(base: str | None, resource: str, kind: str, label: str) -> str:
    if base is None:
        return html.escape(label)
    return f'<a class="row-action" href="{html.escape(_resource_url(base, resource, kind), quote=True)}">{html.escape(label)} <span aria-hidden="true">↗</span></a>'


def render_proxmox(snapshot: dict, manifest: dict, format_size: Callable[[int], str],
                   format_uptime: Callable[[float], str], *, query: ProxmoxQuery | None = None) -> str:
    """Render cached cluster inventory; filters never collect or mutate data."""
    query = query or ProxmoxQuery()
    base = native_url(manifest)
    open_panel = f'<a class="refresh-link" href="{html.escape(base, quote=True)}">Open Proxmox VE ↗</a>' if base else ""
    content = ""
    if snapshot["available"]:
        guests, storage, cluster = snapshot["guests"], snapshot["storage"], snapshot["cluster"]
        stamp = datetime.fromtimestamp(snapshot["generated_at"], timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        scope = "Cluster inventory" if snapshot.get("scope") == "cluster" else "Local node inventory"
        content += f'<p class="endpoint">{scope} · Collector <code>{html.escape(snapshot["node"])}</code> · Snapshot {stamp} · refreshed every minute</p>'
        complete = snapshot.get("inventory_complete", False)
        if not complete:
            content += '<p class="audit-issues" role="status">Partial inventory: some resource records are missing or omitted. Counts and allocations cover only reported records.</p>'
        running = sum(row["status"] == "running" and not row["template"] for row in guests)
        templates = sum(row["template"] is True for row in guests)
        guest_value = f"{running} running" if snapshot["inventory"] else "Unavailable"
        guest_count = len(guests) - templates
        guest_description = (f'{guest_count} guest{"" if guest_count == 1 else "s"} · '
                             f'{templates} template{"" if templates == 1 else "s"}') if snapshot["inventory"] else "Inventory collection failed"
        cluster_value, cluster_description = "Unavailable", "Cluster status could not be collected"
        if cluster is not None:
            cluster_value = ("Quorate" if cluster["quorate"] is True else "No quorum" if cluster["quorate"] is False else "Quorum unknown") if cluster["clustered"] else "Standalone"
            cluster_description = f'{cluster["online"]} of {cluster["nodes"]} node{"" if cluster["nodes"] == 1 else "s"} online'
            if cluster["unknown"]:
                cluster_description += f' · {cluster["unknown"]} unknown'
            if cluster["name"]:
                cluster_description = cluster["name"] + " · " + cluster_description
        content += '<dl class="overview-grid">' + _metric("Reported guests" if not complete else "Cluster guests" if snapshot.get("scope") == "cluster" else "Guests on this node", guest_value, guest_description)
        content += _metric("Cluster", cluster_value, cluster_description)
        content += _metric("Proxmox VE", snapshot["version"] or "Unavailable", "Local collector version") + '</dl>'
        if cluster is not None and (cluster["quorate"] is False or cluster["online"] != cluster["nodes"]):
            content += '<p class="audit-issues" role="status">Cluster needs attention. Review quorum and node status in Proxmox VE.</p>'
        content += ('<nav class="catalog-nav" id="pve-sections" aria-label="Proxmox inventory" tabindex="-1">'
                    '<a href="#pve-guests">Guests</a><a href="#pve-nodes">Nodes</a><a href="#pve-storage">Storage pools</a>'
                    '<a href="#pve-tasks">Tasks</a><a href="#pve-health">Storage health</a>' + open_panel + '</nav>')
        back = '<a class="refresh-link pve-return" href="#pve-sections">↑ Back to inventory</a>'
        filtered = filter_guests(guests, query)
        content += '<h3 id="pve-guests">Guests</h3>' + render_filters(snapshot, query)
        content += f'<p class="count">Showing {len(filtered)} of {len(guests)} reported guests and templates{" · partial inventory" if not complete else ""}</p>'
        content += f'<p class="filesystem-note">Addresses and saved Notes links cover local node <code>{html.escape(snapshot["node"])}</code> only. Remote guests have no readings here. Addresses are selectable for copying.</p>'
        rows = []
        for guest in filtered:
            identity, kind = guest["vmid"], guest["type"]
            name = guest["name"] or f"Guest {identity}"
            label = f"{identity} · {name}"
            details = "QEMU VM" if kind == "qemu" else "LXC container"
            if guest["maxdisk"] is not None:
                details += f' · Disk capacity {format_size(guest["maxdisk"])}'
            active = guest["status"] == "running" and not guest["template"]
            cpu = f'{guest["cpu"] * 100:.1f}%' if active and guest["cpu"] is not None else "Unavailable" if active else "—"
            cores = f'{guest["maxcpu"]:g} vCPUs' if guest["maxcpu"] else "vCPU count unavailable"
            memory = format_size(guest["maxmem"]) + " allocated" if guest["maxmem"] else "Unavailable"
            if active and guest["mem"] is not None and guest["maxmem"]:
                memory = f'{format_size(guest["mem"])} / {format_size(guest["maxmem"])}'
            uptime = format_uptime(guest["uptime"]) if active and guest["uptime"] is not None else "Unavailable" if active else "—"
            tags = ' '.join(f'<span class="badge">{html.escape(tag)}</span>' for tag in guest.get("tags", []))
            rows.append(f'<tr><th scope="row">{_link(base, f"{kind}/{identity}", kind, label)}<span class="metric-description">{html.escape(details)}</span><span class="pve-tags">{tags}</span></th>'
                        f'<td data-label="Node">{_link(base, "node/" + guest["node"], "node", guest["node"])}</td>'
                        f'<td data-label="State">{_badge("Template" if guest["template"] else guest["status"])}</td>'
                        f'<td data-label="CPU">{cpu}<span class="metric-description">{cores}</span></td>'
                        f'<td data-label="Memory">{memory}</td><td data-label="Uptime">{uptime}</td>'
                        f'<td data-label="Addresses / applications">{render_guest_details(guest, snapshot)}</td></tr>')
        if rows:
            content += '<table class="filesystem-table proxmox-table" role="table" data-pve-guests><caption>VMs, containers and templates</caption><thead><tr><th scope="col">Guest</th><th scope="col">Node</th><th scope="col">State</th><th scope="col">CPU</th><th scope="col">Memory</th><th scope="col">Uptime</th><th scope="col">Addresses / applications</th></tr></thead><tbody>' + ''.join(rows) + '</tbody></table>'
            content += '<p class="filesystem-note">CPU is a share of the guest’s assigned vCPUs. Memory is Proxmox-reported use / allocation; disk capacity is allocated size, not free space inside the guest.</p>'
        elif snapshot["inventory"]:
            content += '<p class="empty">No VMs or containers match these filters.</p>' if guests else '<p class="empty">No VMs or containers were reported.</p>'
        content += back + '<h3 id="pve-nodes">Nodes</h3>'
        content += render_allocations(snapshot, query, lambda resource, kind, label: _link(base, resource, kind, label), _badge, format_size)
        content += back + '<h3 id="pve-storage">Proxmox storage</h3>'
        rows = []
        for pool in storage:
            if query.node != "all" and pool["node"] != query.node:
                continue
            name = pool["storage"]
            used, total = pool["disk"], pool["maxdisk"]
            capacity = "Unavailable"
            if used is not None and total and used <= total:
                percent = min(100, (used * 100 + total - 1) // total)
                tone = "critical" if percent >= 95 else "warning" if percent >= 80 else ""
                capacity = (f'<span class="metric-value {tone}">{percent}% used</span>'
                            f'<meter min="0" max="100" low="80" high="95" optimum="0" value="{percent}" aria-label="{html.escape(name, quote=True)} storage used">{percent}%</meter>'
                            f'<span class="metric-description">{format_size(total - used)} free of {format_size(total)}</span>')
            details = (pool["plugintype"] or "Type unavailable") + (" · Shared" if pool["shared"] else "")
            rows.append(f'<tr><th scope="row">{_link(base, "storage/" + pool["node"] + "/" + name, "storage", name)}<span class="metric-description">{html.escape(details)}</span></th>'
                        f'<td data-label="Node">{_link(base, "node/" + pool["node"], "node", pool["node"])}</td>'
                        f'<td data-label="State">{_badge(pool["status"])}</td><td data-label="Capacity">{capacity}</td></tr>')
        if rows:
            content += '<table class="filesystem-table proxmox-table" role="table"><caption>Proxmox storage on selected nodes</caption><thead><tr><th scope="col">Storage pool</th><th scope="col">Node</th><th scope="col">State</th><th scope="col">Capacity</th></tr></thead><tbody>' + ''.join(rows) + '</tbody></table>'
            content += '<p class="filesystem-note">Storage pools can share backing capacity; their totals should not be added together.</p>'
        elif snapshot["inventory"]:
            content += '<p class="empty">No Proxmox storage pools were reported for the selected nodes.</p>'
        def task_link(task: dict, guest: dict | None) -> str:
            kind = guest["type"] if guest else "node"
            resource = f'{kind}/{guest["vmid"]}' if guest else 'node/' + task["node"]
            label = task["node"] + (f' · Guest {task["vmid"]}' if task["vmid"] is not None else '')
            if base is None:
                return html.escape(label)
            url = _resource_url(base, resource, kind, tasks=True)
            return f'<a class="row-action" href="{html.escape(url, quote=True)}">{html.escape(label)} · Tasks ↗</a>'
        content += back + render_tasks(snapshot, query, task_link, _badge)
        content += back + render_health(snapshot, query, _badge) + back
        content += f'<script>{SCRIPT}</script>'
    else:
        content = open_panel
    notices = ''.join(f'<li>{html.escape(issue)}</li>' for issue in snapshot["issues"])
    if notices:
        content = f'<aside class="audit-issues" role="status"><strong>Proxmox collection needs attention</strong><ul>{notices}</ul></aside>' + content
    return f'''<div class="proxmox-panel">{content}
<p class="filesystem-note">Open a guest or pool in Proxmox VE for management. Proxmox uses its own login and certificate.</p></div>'''


if __name__ == "__main__":
    if sys.argv[1:] != ["--export"] or os.geteuid() != 0:
        raise SystemExit("Run as root with --export to refresh the fixed Proxmox snapshot")
    export_snapshot()
