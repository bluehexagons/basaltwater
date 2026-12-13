"""Server-rendered, on-demand storage usage dashboard."""

from __future__ import annotations

import html
from urllib.parse import parse_qs

from common.service_tools.web_panel_templates import render_document
from common.service_tools.web_panel_refresh import render_log_time, state_region
from lib.storage_diagnostics import SCAN_LIMITS


VIEWS = {"areas": "Host areas", "services": "Services", "projects": "Projects"}
STYLE = """
.storage-heading,.storage-actions {display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap}
.storage-actions {justify-content:flex-start;align-items:end;margin:16px 0;padding:16px;background:var(--panel);border:1px solid var(--divider);border-radius:12px}
.storage-actions label {display:grid;gap:6px;font-size:.85rem;min-width:0;font-weight:650}
.storage-actions select {width:100%;min-width:0;min-height:44px;font-weight:400}.storage-actions button {margin:0;min-height:44px}
.storage-actions small {flex:1 1 16rem;color:var(--muted);line-height:1.5}
.storage-actions small span {display:block}
.storage-status {padding:14px 18px;border:1px solid var(--line);border-left:4px solid var(--accent);border-radius:8px;margin:20px 0}
.storage-status p {margin:4px 0}.storage-status.partial,.storage-status.failed {border-left-color:var(--warning)}
.storage-metrics {display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:1px;background:var(--line);border:1px solid var(--line);border-radius:12px;overflow:hidden;margin:24px 0}
.storage-metric {background:var(--panel);padding:20px;min-width:0;overflow-wrap:anywhere}
.storage-metric small,.storage-metric span {display:block;color:var(--muted)}
.storage-metric strong {display:block;font-size:clamp(1.4rem,2.5vw,2rem);margin:8px 0;font-variant-numeric:tabular-nums}
.storage-capacity {display:grid;grid-template-columns:minmax(240px,.8fr) minmax(0,1.2fr);gap:32px;padding:24px;border:1px solid var(--line);border-radius:12px;background:var(--panel);align-items:center}
.storage-ring {width:min(100%,12.5rem);aspect-ratio:1;border-radius:50%;display:grid;place-items:center;margin:8px auto;container-type:inline-size}
.storage-ring-center {width:77%;aspect-ratio:1;border-radius:50%;background:var(--panel);display:grid;place-content:center;text-align:center}
.storage-ring-center strong {font-size:16cqi}.storage-ring-center span {color:var(--muted);font-size:6.8cqi}
.storage-legend {padding:0;margin:20px 0;list-style:none;display:grid;gap:12px}
.storage-legend li {display:flex;gap:10px;align-items:center}.storage-legend strong {margin-left:auto;font-variant-numeric:tabular-nums}
.storage-swatch {width:10px;height:10px;border-radius:2px;flex:none;background:var(--accent)}
.storage-tabs {display:flex;flex-wrap:wrap}
.storage-tabs a {display:inline-flex;align-items:center;min-height:44px;text-decoration:none}
.storage-table-wrap {container-type:inline-size;border:1px solid var(--divider);border-radius:12px;background:var(--panel)}
.storage-table {border-collapse:collapse;width:100%;font-size:.9rem}
.storage-table th,.storage-table td {padding:14px;text-align:right;border-bottom:1px solid var(--divider);vertical-align:top;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
.storage-table th:first-child,.storage-table td:first-child {text-align:left;width:42%}
.storage-table thead th {font-size:.75rem;text-transform:uppercase;letter-spacing:.06em;color:var(--muted)}
.storage-table tr:last-child td {border-bottom:0}.storage-table small {display:block;color:var(--muted);margin-top:4px;overflow-wrap:anywhere}
.storage-table code {font-size:.8rem;overflow-wrap:anywhere;white-space:normal}
.storage-bar {height:5px;border-radius:3px;background:var(--divider);margin-top:12px;overflow:hidden}
.storage-bar span {height:100%;display:block;background:var(--accent);border-radius:3px}
.storage-table .storage-coverage {text-align:left}.storage-coverage details {font-size:.8rem;max-width:240px}
.storage-coverage summary {cursor:pointer;color:var(--warning)}
.storage-footnote {font-size:.85rem;color:var(--muted);line-height:1.6;margin:16px 0}
.storage-empty {border-top:1px solid var(--divider);padding-top:20px;margin:24px 0}
.storage-empty p {max-width:68ch;margin:8px 0;color:var(--muted);line-height:1.6}
.storage-notes {margin:24px 0;padding:20px;border:1px solid var(--line);border-radius:12px}
.storage-notes summary {cursor:pointer;font-weight:650}.storage-notes li {margin:8px 0;overflow-wrap:anywhere}
@media(max-width:1050px) {.storage-metrics {grid-template-columns:repeat(2,minmax(0,1fr))}}
@container (max-width:52rem) {
  .storage-table,.storage-table tbody {display:block}
  .storage-table thead {position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
  .storage-table tbody tr {display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;padding:16px}
  .storage-table tbody tr + tr {border-top:1px solid var(--divider)}
  .storage-table td,.storage-table td:first-child {display:block;text-align:left;width:auto;border:0;padding:0}
  .storage-table td:first-child,.storage-table td:nth-child(2),.storage-table .storage-coverage {grid-column:1/-1}
  .storage-table td::before {content:attr(data-label);display:block;font-size:.75rem;font-weight:650;color:var(--muted)}
  .storage-coverage details {max-width:none}
}
@container (max-width:18rem) {.storage-table tbody tr {grid-template-columns:minmax(0,1fr)}}
@media(max-width:650px) {
  .storage-capacity {grid-template-columns:minmax(0,1fr);gap:8px;padding:18px}
  .storage-metric {padding:16px}.storage-heading {align-items:flex-start}
  .storage-actions {gap:10px}.storage-actions :is(label,button) {width:100%}
}
@media(max-width:21rem) {.storage-metrics {grid-template-columns:minmax(0,1fr)}.storage-legend li {flex-wrap:wrap}}
"""


def parse_storage_query(query: str) -> str:
    """Accept only one fixed breakdown selector; never accept scan paths."""
    if len(query) > 64:
        raise ValueError("Invalid storage view")
    values = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=1)
    view = values.get("view", ["areas"])[0]
    if set(values) - {"view"} or view not in {*VIEWS, "cleanup"}:
        raise ValueError("Invalid storage view")
    return view


def parse_storage_scan(values: dict[str, list[str]]) -> tuple[str, str]:
    """Validate the scan mode and the breakdown to return to independently."""
    if set(values) - {"csrf", "mode", "view"} or any(len(entries) != 1 for entries in values.values()):
        raise ValueError("Invalid storage request")
    mode = values.get("mode", ["quick"])[0]
    view = values.get("view", ["areas"])[0]
    if mode not in SCAN_LIMITS or view not in VIEWS:
        raise ValueError("Invalid storage request")
    return mode, view


def _escape(value: object) -> str:
    # POSIX filenames can contain bytes decoded with surrogateescape. Keep
    # those names inspectable without breaking the handler's UTF-8 response.
    return html.escape(str(value).encode("utf-8", errors="backslashreplace").decode("utf-8"), quote=True)


def _size(value: int) -> str:
    size = float(max(0, value))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if size < 1024 or unit == "PiB":
            return f"{size:,.0f} {unit}" if unit == "B" else f"{size:,.1f} {unit}"
        size /= 1024
    raise AssertionError("Unreachable size unit")


def _metric(label: str, value: str, note: str) -> str:
    return f'<div class="storage-metric"><small>{_escape(label)}</small><strong>{_escape(value)}</strong><span>{_escape(note)}</span></div>'


def storage_sections(*, cleanup: bool = False) -> str:
    return ('<nav class="storage-tabs" aria-label="Storage sections"><a href="/storage"'
            + ('' if cleanup else ' aria-current="page"') + '>Usage</a><a href="/storage?view=cleanup"'
            + (' aria-current="page"' if cleanup else '') + '>Cleanup</a></nav>')


def _capacity(report: dict) -> str:
    capacity = report.get("root_filesystem")
    if not capacity or capacity["total_bytes"] <= 0:
        return '<section class="storage-capacity"><div><h2>Root filesystem</h2><p>Capacity unavailable</p></div><p class="storage-footnote">Directory estimates remain available below. Capacity could not be measured.</p></section>'
    total = capacity["total_bytes"]
    used, available, reserved = (capacity[key] for key in ("used_bytes", "available_bytes", "reserved_bytes"))
    used_pct = min(100, 100 * used / total)
    free_end = min(100, used_pct + 100 * available / total)
    segments = (("Used", used, "var(--accent)"), ("Available", available, "var(--sea)"), ("Reserved", reserved, "var(--line)"))
    legend = "".join(f'<li><span class="storage-swatch" style="background:{color}" aria-hidden="true"></span>{label}<strong>{_size(value)}</strong></li>' for label, value, color in segments)
    return f'''<section class="storage-capacity" aria-labelledby="capacity-heading">
<div class="storage-ring" role="img" aria-label="Root filesystem: {used_pct:.1f}% used" style="background:conic-gradient(var(--accent) 0% {used_pct:.3f}%,var(--sea) {used_pct:.3f}% {free_end:.3f}%,var(--line) {free_end:.3f}% 100%)">
<div class="storage-ring-center"><strong>{used_pct:.0f}%</strong><span>root filesystem used</span></div></div>
<div><p class="eyebrow">Capacity at scan time</p><h2 id="capacity-heading">Root filesystem</h2><ul class="storage-legend">{legend}</ul>
<p class="storage-footnote">{_size(total)} total · Available space excludes filesystem reserves. Directory estimates below explain only the files the diagnostic could inspect.</p></div></section>'''


def _breakdown(report: dict, view: str) -> str:
    rows = sorted(report.get(view, []), key=lambda row: (-row["allocated_bytes"], row["label"]))
    measured = sum(row["allocated_bytes"] for row in rows)
    largest = max((row["allocated_bytes"] for row in rows), default=0)
    tabs = "".join('<a href="/storage?view=' + key + '#breakdown-heading"' + (' aria-current="page"' if key == view else '') + '>' + label + '</a>' for key, label in VIEWS.items())
    if not rows:
        content = f'<div class="storage-empty"><h3>No {VIEWS[view].lower()} measured</h3><p>The diagnostic found no attributable entries in this view. Check the coverage notes for inaccessible or omitted locations.</p></div>'
    else:
        body = []
        for row in rows:
            missing = not row["complete"] and not row["files"] and not row["allocated_bytes"]
            allocated = "Unavailable" if missing else ("≥ " if not row["complete"] else "") + _size(row["allocated_bytes"])
            logical = "—" if missing else ("≥ " if not row["complete"] else "") + _size(row["apparent_bytes"])
            share = "Usage unknown" if missing else f'{100 * row["allocated_bytes"] / measured:.1f}% of observed allocation' if measured else "No allocation measured"
            width = 100 * row["allocated_bytes"] / largest if largest else 0
            notes = "".join(f'<li>{_escape(issue)}</li>' for issue in row.get("issues", []))
            coverage = ("Not present" if any(issue.startswith("Not present;") for issue in row.get("issues", [])) else "Measured") if row["complete"] else "Partial estimate" if not missing else "Unavailable"
            if notes:
                coverage = f'<details><summary>{coverage}</summary><ul>{notes}</ul></details>'
            body.append(f'''<tr><td><strong>{_escape(row["label"])}</strong><small><code>{_escape(row["path"])}</code></small><div class="storage-bar" aria-hidden="true"><span style="width:{width:.3f}%"></span></div></td>
<td data-label="Allocated">{allocated}<small>{share}</small></td><td data-label="Logical size">{logical}</td><td data-label="Files">{"—" if missing else format(row["files"], ",")}</td><td class="storage-coverage" data-label="Coverage">{coverage}</td></tr>''')
        content = '<div class="storage-table-wrap"><table class="storage-table" role="table" aria-label="Storage estimates"><thead><tr><th scope="col">Location</th><th scope="col">Allocated</th><th scope="col">Logical size</th><th scope="col">Files</th><th scope="col">Coverage</th></tr></thead><tbody>' + "".join(body) + '</tbody></table></div>'
    explanation = "Host areas are disjoint directory groups on the root filesystem." if view == "areas" else "Services and projects are alternate views of files already counted in host areas; do not add these totals together."
    return f'''<section aria-labelledby="breakdown-heading"><div class="section-heading"><h2 id="breakdown-heading" tabindex="-1">Where space is used</h2><span class="count">{_size(measured)} attributed in this view</span></div>
<nav class="storage-tabs" aria-label="Storage breakdown">{tabs}</nav><p class="storage-footnote">{explanation} Bars compare the observed allocations. Partial estimates are lower bounds.</p>{content}</section>'''


def _cleanup_paths(report: dict, view: str) -> str:
    projects = [row for row in report.get("projects", []) if row["allocated_bytes"]]
    links = []
    if projects and view != "projects":
        links.append(("projects#breakdown-heading", "Compare project sizes"))
    if projects:
        links.append(("cleanup#cleanup-start", "Inspect generated output"))
    links.extend([("cleanup#sessions", "Review session storage"), ("cleanup#managed-jobs", "Check managed cleanup")])
    actions = "".join(f'<a href="/storage?view={path}">{label} →</a>' for path, label in links)
    note = ("Only projects with a supported cleanup policy can offer removal previews. " if projects else "")
    return (f'<nav class="catalog-nav" aria-label="Review disk usage">{actions}</nav>'
            f'<p class="storage-footnote">{note}Measured usage is not a reclaimable space estimate. Opening these views makes no changes.</p>')


def render_storage_usage(state, base_style: str, view: str = "areas") -> str:
    """Render cached observations only. A page load never starts collection."""
    snapshot = state.storage_diagnostics.snapshot()
    status = snapshot["state"]
    report = snapshot.get("report")
    running = status == "running"
    title = {"idle": "Ready to inspect", "running": "Diagnostic running", "complete": "Diagnostic complete", "partial": "Partial estimate", "failed": "Diagnostic could not finish"}[status]
    button = "Diagnostic running…" if running else "Run again" if report else "Run diagnostic"
    mode = snapshot.get("scan_mode", "quick")
    options = "".join(f'<option value="{key}"{" selected" if key == mode else ""}>{key.capitalize()}</option>' for key in SCAN_LIMITS)
    budgets = "".join(f'<span>{key.capitalize()} · {limits["duration_seconds"]:g}s or {limits["entry_limit"]:,} entries</span>'
                      for key, limits in SCAN_LIMITS.items())
    actions = f'''<form class="storage-actions" method="post" action="/actions/storage-scan">
<input type="hidden" name="csrf" value="{_escape(state.csrf_token)}">
<input type="hidden" name="view" value="{_escape(view)}">
<label>Scan depth<select name="mode"{" disabled" if running else ""} aria-describedby="scan-limits">{options}</select></label>
<button type="submit"{" disabled" if running else ""}>{button}</button><small id="scan-limits">{budgets}</small></form>'''
    progress = f'''<p class="panel-summary" role="status" data-panel-summary>{title}</p><span data-panel-elapsed hidden></span>
<a data-panel-results data-loaded-at="{_escape(snapshot.get('finished_at') or '')}" href="/storage?view={view}" hidden>Load latest scan results</a>
<p class="storage-footnote">Existing results and scan controls stay as loaded. <noscript>Use Refresh status to check progress.</noscript></p>'''
    content = f'''{storage_sections()}<div class="storage-heading"><h2 id="storage-scan" tabindex="-1">Disk usage diagnostic</h2>
<noscript><a class="refresh-link" href="/storage?view={view}">Refresh status</a></noscript></div>{actions}
{state_region(state, "storage", "Storage diagnostic", progress)}'''
    if status in {"partial", "failed"}:
        content += f'<p class="storage-status {status}">Last attempt at page load · {_escape(snapshot.get("message", ""))}</p>'
    if report:
        content += f'<p class="storage-footnote">Showing scan recorded at {render_log_time(report["generated_at"], compact=True)}.</p>'
        limits = report["limits"]
        if (limits == SCAN_LIMITS["quick"] and
                (report["entries_scanned"] >= limits["entry_limit"]
                 or report["duration_seconds"] >= limits["duration_seconds"])):
            content += '<p class="storage-footnote"><strong>Quick scan limit reached.</strong> Choose Extended and run again for a larger time and entry budget. Permission restrictions and excluded filesystems still apply.</p>'
        capacity = report.get("root_filesystem") or {}
        observed = report["scanned_allocated_bytes"]
        content += '<div class="storage-metrics">' + "".join((
            _metric("Root used", _size(capacity["used_bytes"]) if capacity else "Unavailable", "Filesystem capacity"),
            _metric("Root available", _size(capacity["available_bytes"]) if capacity else "Unavailable", "Usable by this account"),
            _metric("Observed allocation", _size(observed), "Sum of inspected entry allocations"),
            _metric("Files inspected", f'{report["files_scanned"]:,}', f'{report["duration_seconds"]:.1f}s · {report["entries_scanned"]:,} entries'),
        )) + '</div>'
        content += _capacity(report) + _cleanup_paths(report, view) + _breakdown(report, view)
        content += '<p class="storage-footnote">On Btrfs and other filesystems with shared extents, reflinks and snapshots can count the same blocks more than once in file allocation estimates. These totals are not unique physical usage or space that deleting a directory would reclaim. Use filesystem-specific tools to inspect shared and exclusive usage.</p>'
        issues = "".join(f'<li>{_escape(issue)}</li>' for issue in report.get("issues", []))
        content += f'''<details class="storage-notes"{" open" if issues else ""}><summary>Coverage &amp; measurement notes{f" · {len(report.get('issues', []))} notices" if issues else ""}</summary>
<p>Scan recorded at {render_log_time(report["generated_at"], compact=True)}. Limits: {limits["duration_seconds"]:g} seconds and {limits["entry_limit"]:,} entries.</p>
<ul>{issues}<li>Allocated size uses filesystem blocks; logical size includes file lengths and directory metadata. Sparse files, shared blocks, filesystem metadata and deleted files still held open can make these estimates differ from capacity usage.</li>
<li>The diagnostic uses the panel account’s access. Permission-denied paths remain partial even with an extended scan. Symlinks and nested mounts are skipped, except verified same-path projections of the root filesystem used by service isolation. Other filesystems, including shared storage, are outside this scan.</li>
<li>Service attribution uses conventional paths. Project estimates cover recognized project directories, not every possible checkout on this host.</li></ul></details>'''
    else:
        content += '''<section class="storage-empty"><h2>What the scan covers</h2><p>See root filesystem capacity and compare estimated usage by host area, service and project.</p><p>The scan uses file metadata accessible to this account. It does not read file contents or remove data. Results stay in memory until the panel restarts.</p></section>'''
    header = f'<header class="dashboard-header"><div><p class="eyebrow">Inspect</p><h1>Storage</h1><p class="lede">Capacity, usage estimates and the places taking up space.</p><p class="meta">{_escape(state.manifest["host"])}</p></div></header>'
    return render_document(client="live", title="Storage", style=base_style + STYLE, header=header, content=content,
                           navigation=state.navigation("storage"), footer='<footer><a href="#storage-scan">↑ Back to scan controls</a><span>Read-only diagnostic · Estimates reflect the last requested scan.</span></footer>')
