"""Shares & Data configuration and scrub finding browser."""

from __future__ import annotations

import html
from pathlib import PurePosixPath
import shlex
from urllib.parse import parse_qs, urlencode

from common.service_tools import web_panel_storage as storage
from common.service_tools.web_panel_btrfs import render_btrfs
from common.service_tools.web_panel_filesystems import render_filesystem_snapshot
from common.service_tools.web_panel_findings import MAX_PAGE, PAGE_SIZE, load_findings, task_key
from common.service_tools.web_panel_templates import render_document, render_heading
from common.service_tools.web_panel_refresh import render_log_time
from sync.service_tools.scrub_findings import ADVICE
from common.service_tools.web_panel_data_actions import (
    FINDING_LABELS, batch_checkbox, batch_form, compare_form, finding_result, recovery_form, render_status, unavailable_reason,
)
from common.service_tools.web_panel_data_compare import STYLE as COMPARISON_STYLE
from common.service_tools import web_panel_samba as samba
from common.service_tools import web_panel_share_actions as shares
from common.service_tools import web_panel_routine_actions as routines
from lib.samba_accounts import HEX_REVISION
from lib.setup_rules.storage import validate_samba_share_name
from lib.storage_routines import restore_points_kept

VIEWS = {"overview": "Overview", "shares": "Samba shares", "routines": "Backups & sync", "scrubs": "Scrubs & findings"}
SEARCH_LIMIT = 200
MIRROR_NOTICE = ('<p class="data-notice">A sync, or a backup without restore points, is one mirror: changes and deletions '
                 'reach the destination on the next run. A backup with restore points keeps earlier versions until they expire.</p>')
STATUS_LABELS = {
    "unavailable": "Report unavailable", "never_scanned": "No full scan recorded",
    "incomplete": "Last full scan incomplete", "findings": "Unresolved findings",
    "verified": "Last recorded full scan completed without open findings",
}

STYLE = """
.section-title { margin-bottom:12px; }
.data-tabs { display:flex; flex-wrap:wrap; gap:8px; margin:16px 0; }
.data-tabs a { display:inline-flex; align-items:center; min-height:44px; padding:8px 14px;
  border:1px solid var(--line); border-radius:8px; color:var(--accent); text-decoration:none; }
.data-tabs a[aria-current=page] { color:var(--panel); background:var(--accent); font-weight:700; }
.data-header-links { display:flex; flex-wrap:wrap; gap:8px 20px; align-items:center; }
.data-activity { border:1px solid var(--line); border-radius:10px; background:var(--panel); margin:16px 0; overflow:hidden; }
.data-activity > summary { display:flex; align-items:center; justify-content:space-between; gap:12px; width:100%; padding:12px 16px; color:var(--text); font-weight:700; list-style:none; }
.data-activity > summary::-webkit-details-marker { display:none; }
.data-activity > summary:hover { background:var(--accent-soft); }
.data-activity > summary::after { content:"Show +"; flex:none; padding:3px 10px; border-radius:999px; background:var(--accent-soft); color:var(--accent); font-size:.78rem; font-weight:700; }
.data-activity[open] > summary { border-bottom:1px solid var(--divider); }
.data-activity[open] > summary::after { content:"Hide −"; }
.data-activity > section, .data-activity > p { margin:16px; }
.data-activity .event + .event { margin-top:12px; }
.data-activity .event > :first-child { margin-top:0; }
.data-activity .event > :last-child { margin-bottom:0; }
.data-activity .job-facts > div, .data-list .job-facts > div { min-width:0; }
.data-activity ol { padding-left:24px; }
.data-activity li + li { margin-top:12px; }
.data-activity li p { margin:6px 0 0; }
.data-activity .event, .data-list .event { min-width:0; overflow-wrap:anywhere; }
.data-list { display:grid; gap:10px; list-style:none; padding:0; }
.data-list h3 { margin:0; font-size:1rem; }
.data-list .job-facts { margin-bottom:0; }
.data-notice { margin:12px 0; color:var(--muted); }
.routine-step {display:grid;gap:8px;min-width:0;margin:0 0 12px;border:1px solid var(--line);border-radius:10px;padding:14px}
.routine-step legend {font-weight:700;padding:0 6px}
.routine-step p {margin:4px 0;color:var(--muted)}
.data-health {display:grid;gap:8px;margin:12px 0}
.data-health a {display:block;padding:12px 16px;background:var(--panel);border-inline-start:3px solid var(--warning);overflow-wrap:anywhere}
.data-health a:hover {background:var(--workspace-soft)}
.recovery-steps {margin:14px 0;padding:12px 16px;border:1px solid var(--line);border-radius:10px}
.recovery-steps ol {margin:8px 0 0;padding-inline-start:1.4em}
.recovery-steps li + li {margin-top:6px}
.data-finding { border-left:3px solid var(--warning); }
.data-finding.is-resolved { border-left-color:var(--success); }
.data-finding summary { width:100%; }
.data-finding p { margin:6px 0; }
.data-finding-head { display:flex; flex-wrap:wrap; justify-content:space-between; gap:4px 12px; align-items:center; }
.data-finding-head h3 { overflow-wrap:anywhere; }
.scrub-actions { display:flex; flex-wrap:wrap; align-items:center; gap:8px; }
.scrub-actions form { margin:0; min-width:0; }
.data-secondary { background:var(--accent-soft); color:var(--accent); }
.data-finding button, .scrub-batch button, .data-filters button { min-height:44px; max-width:100%; white-space:normal; overflow-wrap:anywhere; }
.scrub-other { margin-top:12px; }
.scrub-batch { margin:12px 0; }
.scrub-batch details { margin-top:8px; }
.scrub-select { display:inline-flex; gap:6px; min-height:44px; align-items:center; }
.scrub-select input { width:20px; height:20px; margin:0; }
.scrub-outcome { overflow-wrap:anywhere; }
.data-filters input, .data-filters select { min-width:0; max-width:100%; }
.data-pagination { display:flex; flex-wrap:wrap; align-items:center; gap:16px; }
.data-list code { white-space:pre-wrap; }
.data-recovery-form { display:grid; grid-template-columns:minmax(0,1fr); min-width:0; gap:8px; margin:12px 0; max-width:680px; }
.data-recovery-form button { min-width:0; white-space:normal; overflow-wrap:anywhere; }
.data-recovery-form input, .data-recovery-form select { min-width:0; width:100%; min-height:44px;
  padding:10px; font:inherit; color:var(--text); background:var(--panel); border:1px solid var(--line); border-radius:8px; }
.data-review { border-left:3px solid var(--warning); margin:16px 0; }
.share-users { min-width:0; max-height:18rem; overflow:auto; border:1px solid var(--line); border-radius:8px; padding:12px; }
.share-users legend { max-width:100%; }
.share-user { display:flex; gap:10px; align-items:center; min-height:44px; overflow-wrap:anywhere; }
.share-user span { min-width:0; }
.share-user input { width:20px; min-height:20px; margin:0; flex:none; }
.share-comparison { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,260px),1fr)); gap:20px; }
.share-comparison dd { margin:0 0 8px; overflow-wrap:anywhere; }
.routine-actions { display:flex; flex-wrap:wrap; align-items:center; gap:12px; margin-top:14px; }
.routine-action { min-width:0; max-width:100%; }
.routine-action button { white-space:normal; overflow-wrap:anywhere; max-width:100%; }
.data-summary, .data-templates { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,260px),1fr)); gap:16px; margin:16px 0; }
.data-summary .event, .data-templates .event { min-width:0; margin:0; }
.data-summary h3, .data-templates h3 { margin-top:0; }
.data-summary .data-total { font-size:1.8rem; font-weight:750; margin:8px 0; }
.data-templates .event { display:flex; flex-direction:column; align-items:start; border-top:3px solid var(--workspace); }
.data-templates p { flex:1; color:var(--muted); }
.data-templates a { display:inline-flex; align-items:center; min-height:44px; }
"""


def parse_shares_data_query(raw: str) -> dict[str, str]:
    # Both 200-character searches can expand to twelve URL bytes per character.
    if len(raw) > 6144:
        raise ValueError("Shares & Data query exceeds its limit")
    values = parse_qs(raw, keep_blank_values=True, max_num_fields=7)
    if set(values) - {"view", "category", "q", "page", "task", "tasks_page", "scope", "edit", "form", "routine", "template"} or any(len(items) != 1 for items in values.values()):
        raise ValueError("Invalid Shares & Data filters")
    result = {key: items[0] for key, items in values.items()}
    if result.get("scope") == "all" and result.get("view") == "scrubs":
        result.pop("scope")
    if result.get("view", "overview") not in VIEWS:
        raise ValueError("Unknown Shares & Data view")
    if result.get("category", "") not in ("", *ADVICE):
        raise ValueError("Unknown finding category")
    for key in ("q", "task"):
        query = result.get(key, "")
        if len(query) > SEARCH_LIMIT or any(ord(character) < 32 or ord(character) == 127 for character in query):
            raise ValueError("Invalid scrub search")
    for key in ("page", "tasks_page"):
        page = result.get(key, "1")
        if not page.isascii() or not page.isdigit() or len(page) > 7 or not 1 <= int(page) <= MAX_PAGE:
            raise ValueError("Invalid scrub page")
    if "scope" in result and not HEX_REVISION.fullmatch(result["scope"]):
        raise ValueError("Invalid selected scrub task")
    filters = {"category", "q", "page", "task", "tasks_page", "scope"}
    if result.get("view", "overview") != "scrubs" and set(result) & filters:
        raise ValueError("Scrub filters require the scrubs view")
    editors = set(result) & {"edit", "form", "routine"}
    view = result.get("view", "overview")
    if len(editors) > 1 or editors and set(result) & filters:
        raise ValueError("Choose one editor without scrub filters")
    if "edit" in result:
        if view != "shares":
            raise ValueError("Share editing requires the Samba view")
        validate_samba_share_name(result["edit"])
    if "routine" in result and (view not in {"routines", "scrubs"} or not HEX_REVISION.fullmatch(result["routine"])):
        raise ValueError("Invalid routine editor")
    if "form" in result and result["form"] not in {"overview": set(), "shares": {"add"}, "routines": {"sync", "backup"}, "scrubs": {"scrub"}}[view]:
        raise ValueError("Unknown form for this view")
    if "template" in result:
        template = routines.ROUTINE_TEMPLATES.get(result["template"])
        if not template or result.get("form") != template["kind"] or view != routines.view_for(template["kind"]):
            raise ValueError("Choose a matching routine template and new routine form")
    return result


def _facts(items: list[tuple[str, str]], *, last_scan: str | None = None) -> str:
    scan = "" if last_scan is None else f'<div><dt>Last full scan</dt><dd>{_date(last_scan)}</dd></div>'
    return '<dl class="job-facts">' + ''.join(
        f'<div><dt>{html.escape(label)}</dt><dd>{html.escape(value)}</dd></div>' for label, value in items
    ) + scan + '</dl>'


def _date(value: str) -> str:
    return render_log_time(value, compact=True) if value else "Not recorded"


def _inventory_notice() -> str:
    return ('<p class="empty">Configuration inventory unavailable. The snapshot exporter may need an update. '
            'Rerun setup or refresh the saved setup, then allow the next five-minute export to finish.</p>')


def _visible_views(snapshot: dict, routine_status: dict, recovery_status: dict) -> set[str]:
    if not snapshot.get("available"):
        return set(VIEWS)
    inventory = snapshot.get("inventory", {})
    control = snapshot.get("routine_management", {})
    rows = control.get("routines", []) if control.get("available") else []
    visible = {"overview"}
    if snapshot.get("samba_installed") is not False and (
            snapshot.get("samba_installed") is True or not inventory.get("available") or inventory.get("samba_enabled")
            or snapshot.get("samba", {}).get("available") or snapshot.get("share_management", {}).get("available")):
        visible.add("shares")
    if (any(row["kind"] != "scrub" for row in rows) or inventory.get("routines") or inventory.get("omitted_routines")
            or not control.get("available") and not inventory.get("available")):
        visible.add("routines")
    if (snapshot.get("jobs") or snapshot.get("omitted_jobs") or any(row["kind"] == "scrub" for row in rows)
            or snapshot.get("btrfs", {}).get("filesystems")
            or (snapshot.get("filesystems") or {}).get("ext4")):
        visible.add("scrubs")
    # Retained approval/worker history can outlive a removed declaration.
    for request in routine_status.get("requests", []):
        try:
            value = routines.validate_routine_action(request.get("parameters"))
        except (AttributeError, TypeError, ValueError):
            continue
        visible.add(routines.view_for((value["after"] or value["before"])["kind"]))
    if routine_status.get("latest") and not routine_status.get("requests"):
        visible.update({"routines", "scrubs"})
    if recovery_status.get("requests") or recovery_status.get("latest"):
        visible.add("scrubs")
    return visible


def _health_links(snapshot: dict, control: dict, rows: list[dict], visible: set[str]) -> str:
    links = []
    if "scrubs" in visible:
        findings = sum(job["open_count"] for job in snapshot["jobs"])
        incomplete = sum(job["status"] in {"unavailable", "never_scanned", "incomplete"} for job in snapshot["jobs"])
        if findings:
            links.append(("scrubs#findings-heading", f"Review {findings} open finding{'s' if findings != 1 else ''} in the summary"))
        if snapshot["jobs"] and (incomplete or snapshot["omitted_jobs"]):
            links.append(("scrubs#scrub-health", "Check missing, incomplete or omitted scan reports"))
        if not snapshot["jobs"] and any(row["kind"] == "scrub" and not row["paused"] for row in rows):
            links.append(("scrubs#routine-list-heading", "Active integrity checks have no exported reports yet"))
    for kind, view in (("Mirrors", "routines"), ("Scrubs", "scrubs")):
        entries = [routines.history_entry(control, row) for row in rows if routines.view_for(row["kind"]) == view]
        if not entries or view not in visible:
            continue
        retries = sum(bool(entry and (entry["retry"] or entry["parity_retry"])) for entry in entries)
        if retries:
            links.append((view + "#routine-list-heading", f"{kind} with recorded retry delays · {retries}"))
        if any(entry is None for entry in entries):
            links.append((view + "#routine-list-heading", f"{kind} · execution history unavailable"))
    if not links:
        return ""
    return '<nav class="data-health" aria-label="Data needing attention">' + "".join(
        f'<a href="/shares-data?view={view}">{label} →</a>' for view, label in links
    ) + '</nav>'


def _overview(snapshot: dict, visible: set[str]) -> str:
    inventory = snapshot.get("inventory", {})
    control = snapshot.get("routine_management", {})
    rows = control.get("routines", []) if control.get("available") else []
    body = '<section aria-labelledby="data-overview">' + render_heading("Data overview", "data", heading_id="data-overview")
    if visible == {"overview"}:
        body += '<p class="empty">No shares or data routines are configured in this snapshot. Start with a template below.</p>'
    body += _health_links(snapshot, control, rows, visible) + '<div class="data-summary">'
    summaries = []
    if "shares" in visible:
        count = str(len(inventory["shares"]) + inventory["omitted_shares"]) if inventory.get("available") else "Unknown"
        summaries.append(("shares", count, "Saved managed shares. Manually configured shares are outside this inventory."))
    if "routines" in visible:
        count = (str(sum(row["kind"] != "scrub" for row in rows)) if control.get("available") else
                 str(len(inventory["routines"]) + inventory["omitted_routines"]) if inventory.get("available") else "Unknown")
        kept = sum(restore_points_kept(row["kind"], row["spec"]) > 0 for row in rows)
        description = ("Mirrors can replace and delete destination files. "
                       + (f"{kept} backup{'s keep' if kept != 1 else ' keeps'} dated restore points." if kept else "No versions are retained."))
        mirrors = [routines.history_entry(control, row) for row in rows if row["kind"] != "scrub"]
        if mirrors and all(entry is not None for entry in mirrors):
            recorded = sum(entry is not None and entry["cadence_at"] is not None for entry in mirrors)
            description = f"Recorded completions for {recorded} of {len(mirrors)} routines. " + description
        summaries.append(("routines", count, description))
    if "scrubs" in visible:
        count = (str(sum(row["kind"] == "scrub" for row in rows)) if control.get("available") else
                 str(len(snapshot["jobs"]) + snapshot["omitted_jobs"]))
        findings = sum(job["open_count"] for job in snapshot["jobs"])
        attention = sum(job["status"] in {"unavailable", "never_scanned", "incomplete"} for job in snapshot["jobs"])
        description = f'PAR2 file checks: {findings} open findings in the exported summary. {attention} reports unavailable, incomplete or awaiting a full scan. Native filesystem observations are shown separately.'
        if snapshot["omitted_jobs"]:
            description += f' {snapshot["omitted_jobs"]} more tasks are outside this summary; open the scrub view for complete task health.'
        summaries.append(("scrubs", count, description))
    for key, count, description in summaries:
        body += (f'<article class="event"><h3>{html.escape(VIEWS[key])}</h3><p class="data-total">{count}</p>'
                 f'<p>{html.escape(description)}</p><a class="refresh-link" href="/shares-data?view={key}">Open {html.escape(VIEWS[key].lower())} →</a></article>')
    body += '</div>'
    if rows:
        paused = sum(row["paused"] for row in rows)
        body += f'<p class="data-notice">{len(rows) - paused} active schedules · {paused} paused. Recorded scans and completed copies do not verify later file changes.</p>'
    return body + '</section>'


def _setup_templates(*, editing_reason: str = "") -> str:
    body = '<section aria-labelledby="data-setup">' + render_heading("Set up a data task", "jobs", heading_id="data-setup")
    body += '<p>Choose a starting point, enter your directories, then review the exact settings. Templates start paused and do not copy or scan files when saved.</p>'
    if editing_reason:
        body += f'<p class="data-notice" role="status">{html.escape(editing_reason)} Browser setup requires a complete export and the privilege approval service. Use the usage guide for controller setup.</p>'
    body += '<div class="data-templates">'
    for key, template in routines.ROUTINE_TEMPLATES.items():
        body += (f'<article class="event"><h3>{html.escape(template["title"])}</h3>'
                 f'<p>{html.escape(template["description"])}</p>'
                 f'<a class="refresh-link" href="{html.escape(routines.template_url(key), quote=True)}">Use template →</a></article>')
    return body + '</div><p class="data-notice">Mirrors require rsync and unshare; scrubs require PAR2. Provision tools and mounts through controller setup. Keep parity in a separate directory; parity helps repair files and does not replace a second copy.</p></section>'


def _template_preview(query: dict, reason: str) -> str:
    template = routines.ROUTINE_TEMPLATES[query["template"]]
    facts = [("Kind", routines.KINDS[template["kind"]]), ("Interval", template["interval"]), ("Schedule", "Paused")]
    if template["kind"] == "scrub":
        facts.append(("Redundancy", template["redundancy"]))
    return ('<section class="event" aria-labelledby="routine-editor">'
            + render_heading(template["title"], "data", heading_id="routine-editor")
            + f'<p>{html.escape(template["description"])}</p>' + _facts(facts)
            + f'<p class="data-notice" role="status">{html.escape(reason)} Refresh when editing is available to choose directories and review this template.</p>'
            + '<a class="refresh-link" href="https://github.com/bluehexagons/basaltwater/blob/main/docs/storage/storage-operations.md">Controller setup guide ↗</a></section>')


def _shares(inventory: dict, host: str, *, controls: bool = False) -> str:
    body = render_heading("Samba shares", "access", heading_id="samba-heading")
    if not inventory.get("available"):
        return body + _inventory_notice()
    if not inventory["samba_enabled"]:
        body += '<p class="empty">Samba is not enabled in the saved setup. Enable Samba with the controller before publishing shares.</p>'
    elif not inventory["shares"]:
        body += '<p class="empty">Samba is enabled with no managed shares configured.</p>'
    if inventory["shares"]:
        body += '<p class="data-notice">Saved managed shares and access groups. Account login status is listed separately below. Manually configured shares and active connections are outside this inventory.</p><ul class="data-list">'
        for share in inventory["shares"]:
            name = share["name"] + "_" + share["access"]
            access = "Read & write" if share["access"] == "write" else "Read only"
            body += f'<li class="event"><div class="event-head"><h3>{html.escape(name)}</h3><span class="badge">{html.escape(access)}</span></div>'
            body += _facts([("Directory", share["path"]), ("Users", ", ".join(share["users"])),
                            ("Connect", f"\\\\{host}\\{name}")])
            if share["omitted_users"]:
                body += f'<p class="data-notice">{share["omitted_users"]} additional users omitted from this snapshot.</p>'
            if controls:
                body += f'<p><a class="refresh-link" href="{html.escape(shares.editor_url(share["name"]), quote=True)}">Edit access and users →</a></p>'
            body += '</li>'
        body += '</ul>'
    if inventory["omitted_shares"]:
        body += f'<p class="data-notice">{inventory["omitted_shares"]} additional shares omitted from this snapshot.</p>'
    return body


def _routines(inventory: dict) -> str:
    body = render_heading("Backups & sync", "data", heading_id="routines-heading")
    if not inventory.get("available"):
        return body + _inventory_notice()
    body += MIRROR_NOTICE
    if not inventory["routines"]:
        body += '<p class="empty">No backup or sync routines configured in the saved setup.</p>'
    else:
        body += '<ul class="data-list">'
        for routine in inventory["routines"]:
            kind = routines.KINDS[routine["kind"]]
            body += f'<li class="event"><div class="event-head"><h3>{html.escape(routine["source"])}</h3><span class="badge">{kind}</span></div>'
            facts = [("Destination", routine["destination"]), ("Interval", routine["interval"])]
            if routine["kind"] == "backup":
                facts.append(("Keeps", routines.kept_copies(routine["keep"])))
            body += _facts(facts) + '</li>'
        body += '</ul>'
    if inventory["omitted_routines"]:
        body += f'<p class="data-notice">{inventory["omitted_routines"]} additional routines omitted from this snapshot.</p>'
    body += '<p class="data-notice">The hourly storage timer checks which routines are due. Declared mounts and the storage operation lock guard execution. This inventory does not report completion or prove a recoverable backup.</p>'
    return body + '<p><a class="refresh-link" href="/jobs?load=1">Inspect timer and last service result →</a> · <a class="refresh-link" href="/logs?service=storage-ops.service">Open storage job logs →</a></p>'


def _managed_routines(control: dict, query: dict, csrf: str, *, controls: bool, review: bool, submitted: dict | None) -> str:
    scrub = query["view"] == "scrubs"
    body = render_heading("Scrub tasks" if scrub else "Backups & sync", "data", heading_id="routine-list-heading")
    body += ('<p class="data-notice">Active scrubs verify and attempt staged repair on their full scan interval, and maintain parity daily. Pausing skips both while retaining mirror safeguards for open findings.</p>' if scrub else
             MIRROR_NOTICE)
    if controls and not review:
        body += routines.render_editor(control, query, csrf, submitted)
    elif submitted is not None:
        body += routines.render_draft(submitted)
    rows = [row for row in control["routines"] if (row["kind"] == "scrub") == scrub]
    if not rows:
        body += '<p class="empty">No scrub tasks configured.</p>' if scrub else '<p class="empty">No backup or sync routines configured.</p>'
    else:
        body += '<ul class="data-list">'
        for row in rows:
            body += f'<li class="event"><div class="event-head"><h3>{html.escape(row["spec"][0])}</h3><span class="badge{" warning" if row["paused"] else ""}">{"Paused" if row["paused"] else "Active"}</span></div>'
            body += routines.row_facts(row) + routines.render_history(control, row)
            if controls:
                body += routines.render_controls(row, control["revision"], csrf)
            body += '</li>'
        body += '</ul>'
    body += '<p class="data-notice">The hourly timer checks due routines. Saved configuration and dispatch do not prove completion or a recoverable backup. History reflects the export time; it does not verify later file changes.</p>'
    return body + '<p><a class="refresh-link" href="/jobs?load=1">Inspect timer and last service result →</a> · <a class="refresh-link" href="/logs?service=storage-ops.service">Open storage job logs →</a></p>'


def _hidden_filters(query: dict, keys: set[str]) -> str:
    return ''.join(f'<input type="hidden" name="{key}" value="{html.escape(value, quote=True)}">'
                   for key, value in query.items() if key in keys)


def _pagination(query: dict, page: int, total: int, field: str, label: str) -> str:
    body = f'<nav class="data-pagination" aria-label="{label.capitalize()} pages">'
    for text, destination in (("Previous " + label, page - 1), ("Next " + label, page + 1)):
        if 1 <= destination <= (total + PAGE_SIZE - 1) // PAGE_SIZE:
            values = {"view": "scrubs", **{key: value for key, value in query.items()
                      if key in {"category", "q", "page", "task", "tasks_page", "scope"} - {field}}, field: str(destination)}
            anchor = "scrub-health" if field == "tasks_page" else "findings-heading"
            body += f'<a class="refresh-link" href="{html.escape("/shares-data?" + urlencode(values), quote=True)}#{anchor}">{text}</a>'
    return body + '</nav>'


def _clear_filters(query: dict, keep: set[str], anchor: str, label: str) -> str:
    values = {"view": "scrubs", **{key: value for key, value in query.items() if key in keep}}
    url = html.escape("/shares-data?" + urlencode(values), quote=True) + "#" + anchor
    return f'<a class="refresh-link" href="{url}">{label}</a>'


def _task_health(snapshot: dict, catalog: dict, query: dict) -> str:
    jobs = snapshot["jobs"]
    complete = catalog["available"]
    health = catalog.get("health", {})
    body = '<section aria-labelledby="scrub-health">' + render_heading("Task health", "security", heading_id="scrub-health")
    if health.get("available"):
        jobs = health["jobs"]
        body += f'''<form class="diagnostic-filters data-filters" method="get" action="/shares-data#scrub-health">
<input type="hidden" name="view" value="scrubs">{_hidden_filters(query, {"category", "q", "page", "scope"})}
<div><label for="scrub-task-search">Scrub root contains</label><input id="scrub-task-search" name="task" value="{html.escape(query.get("task", ""), quote=True)}" maxlength="{SEARCH_LIMIT * 2}" pattern=".{{0,{SEARCH_LIMIT}}}" title="Use at most {SEARCH_LIMIT} characters" type="search"></div>
<button>Filter tasks</button>{_clear_filters(query, {"category", "q", "page", "scope"}, "scrub-health", "Clear task filter")}</form>'''
        total, page = health["total"], health["page"]
        offset = (page - 1) * PAGE_SIZE
        body += (f'<p class="count">Showing {offset + 1}–{min(offset + PAGE_SIZE, total)} of {total} matching scrub tasks</p>' if total else
                 '<p class="empty">No scrub tasks match this root filter. Findings use separate filters.</p>')
    elif complete:
        body += '<p class="event" role="status">Complete task health is unavailable in this export; only the bounded summary below is shown. Update or check the exporter. Missing health does not mean a task is healthy.</p>'
    body += '<ul class="data-list">'
    for job in jobs:
        tone = "warning" if job["status"] in {"findings", "incomplete"} else "error" if job["status"] == "unavailable" else ""
        body += f'<li class="event"><h3>{html.escape(job["directory"])}</h3><p><span class="badge {tone}">{STATUS_LABELS[job["status"]]}</span></p>'
        body += _facts([("Full scan interval", job["interval"]), ("Open findings", str(job["open_count"])),
                        ("Parity directory", job.get("database", "Not exported"))], last_scan=job["last_scan"] or "")
        if job.get("database"):
            selected = {"view": "scrubs", "scope": task_key(job["directory"], job["database"]),
                        **{key: value for key, value in query.items() if key in {"task", "tasks_page"}}}
            body += f'<p><a class="refresh-link" href="{html.escape("/shares-data?" + urlencode(selected), quote=True)}#findings-heading">Browse this task’s findings →</a></p>'
        if job.get("omitted_findings") and not complete:
            body += f'<p class="data-notice">{job["omitted_findings"]} additional findings for this task are outside this snapshot. Use basaltw scrub status for the complete report.</p>'
        body += '</li>'
    body += '</ul>'
    if health.get("available"):
        body += _pagination(query, health["page"], health["total"], "tasks_page", "tasks")
    elif snapshot["omitted_jobs"]:
        body += f'<p class="data-notice">{snapshot["omitted_jobs"]} additional scrub tasks outside the summary above.</p>'
    return body + '</section>'


def _scrubs(snapshot: dict, query: dict[str, str], host: str, *, csrf: str = "", controls: bool = False,
            compare: bool = False, latest: dict | None = None) -> str:
    body = '<section aria-labelledby="findings-heading">' + render_heading("Scrub findings", "security", heading_id="findings-heading")
    jobs = snapshot["jobs"]
    if not jobs and not query.get("scope"):
        return body + '<p class="empty">No scrub reports yet. Active tasks create reports when they run.</p></section>'
    catalog = load_findings(snapshot, query)
    complete = catalog["available"]
    health = _task_health(snapshot, catalog, query)
    if complete:
        if catalog["unavailable_jobs"]:
            body += f'<p class="event" role="status">{catalog["unavailable_jobs"]} scrub reports could not be fully exported. Results may be incomplete. Check their mounts and reports through the controller.</p>'
    elif catalog.get("legacy"):
        body += '<p class="data-notice">This older export includes up to twenty findings per task and eight tasks. Update the installed exporter to browse the complete report here.</p>'
    category, search = query.get("category", ""), query.get("q", "")
    options = '<option value="">All categories</option>' + ''.join(
        f'<option value="{name}"{" selected" if name == category else ""}>{FINDING_LABELS[name]}</option>' for name in ADVICE
    )
    selection_available = True
    selected = {}
    scope = query.get("scope", "")
    if scope:
        selected = (catalog.get("scope", {}) if complete else next((job for job in jobs
                    if job.get("database") and task_key(job["directory"], job["database"]) == scope), {}))
        selection_available = bool(selected.get("directory"))
        if selection_available:
            body += '<div class="event" role="region" aria-label="Selected scrub task">' + _facts([
                ("Scrub root", selected["directory"]), ("Parity directory", selected["database"])]) + '</div>'
        else:
            body += '<p class="event" role="status">The selected task is not available in this export. Refresh or browse all scrub tasks.</p>'
        body += '<p>' + _clear_filters(query, {"category", "q", "task", "tasks_page"}, "findings-heading", "All scrub tasks") + '</p>'
    task_options = {'all': 'All scrub tasks'}
    for job in [*jobs, *catalog.get("health", {}).get("jobs", []), *(job for job, _ in catalog.get("findings", [])), selected]:
        if job.get("database"):
            task_options[task_key(job["directory"], job["database"])] = job["directory"] + " · " + job["database"]
    if scope and scope not in task_options:
        task_options[scope] = "Unavailable task"
    tasks = ''.join(f'<option value="{key}"{" selected" if key == (scope or "all") else ""}>{html.escape(label)}</option>'
                    for key, label in task_options.items())
    body += f'''
<form class="diagnostic-filters data-filters" method="get" action="/shares-data#findings-heading">
<input type="hidden" name="view" value="scrubs">{_hidden_filters(query, {"task", "tasks_page"})}
<div><label for="finding-scope">Scrub task</label><select id="finding-scope" name="scope">{tasks}</select></div>
<div><label for="finding-category">Category</label><select id="finding-category" name="category">{options}</select></div>
<div><label for="finding-search">File path contains</label><input id="finding-search" name="q" value="{html.escape(search, quote=True)}" maxlength="{SEARCH_LIMIT * 2}" pattern=".{{0,{SEARCH_LIMIT}}}" title="Use at most {SEARCH_LIMIT} characters" type="search"></div>
<button>Filter findings</button>{_clear_filters(query, {"task", "tasks_page", "scope"}, "findings-heading", "Clear finding filters")}</form>'''
    if not complete and not catalog.get("legacy"):
        return body + '<p class="empty" role="status">The complete findings catalog is unavailable or changed during export. Refresh after the next export. This does not mean there are no findings.</p></section>' + health
    findings = catalog["findings"] if complete else [(job, finding) for job in jobs for finding in job["findings"]
                if (not category or finding["category"] == category) and search.casefold() in finding["path"].casefold()
                and (not query.get("scope") or task_key(job["directory"], job.get("database", "")) == query["scope"])]
    total = catalog["total"] if complete else len(findings)
    page = catalog["page"] if complete else min(int(query.get("page", "1")), max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE))
    offset = (page - 1) * PAGE_SIZE
    if not findings and selection_available:
        body += '<p class="empty">No recorded findings match these filters in this snapshot.</p>'
    elif findings:
        body += f'<p class="count">Showing {offset + 1}–{min(offset + PAGE_SIZE, total)} of {total} matching findings</p>'
        visible = findings if complete else findings[offset:offset + PAGE_SIZE]
        groups = {(job["directory"], job.get("database")) for job, _ in visible}
        outcomes = [finding_result(latest or {}, job, finding) for job, finding in visible]
        actionable = any(job.get("database") and finding.get("revision") and not resolved
                         for (job, finding), (_, resolved) in zip(visible, outcomes))
        if any(not resolved for _, resolved in outcomes):
            body += '''<aside class="recovery-steps" aria-label="Recovery steps"><strong>Resolve a finding</strong><ol>
<li><strong>Identify the right version.</strong> Check the full path and evidence. Compare available copies before choosing which to keep.</li>
<li><strong>Choose a recovery method.</strong> Use repair when parity can reconstruct the file, or restore a known-good backup under Other recovery options. Accept current content only after confirming an intentional change.</li>
<li><strong>Check the result.</strong> Review the exact files before confirming. Check Activity &amp; approvals, then refresh after the next export. Verify against parity if the finding remains.</li>
</ol></aside>'''
        bulk = controls and selection_available and len(groups) == 1 and actionable
        if bulk:
            body += batch_form(visible[0][0], csrf)
        elif controls and len(groups) > 1 and actionable:
            body += '<p class="data-notice">Filter to one scrub task to act on several files together.</p>'
        body += '<ul class="data-list">'
        for (job, finding), (outcome, resolved) in zip(visible, outcomes):
            command = ["basaltw", "scrub", "inspect", host, "--directory", job["directory"]]
            if job.get("database"):
                command += ["--database", job["database"]]
            command += ["--file", finding["path"]]
            selectable = bulk and finding.get("revision") and not resolved
            badge = outcome if resolved else FINDING_LABELS[finding["category"]]
            comparison = compare_form(job, finding, csrf) if compare and not resolved else ''
            actions = recovery_form(job, finding, csrf, comparison=comparison) if controls and not resolved else comparison
            body += f'''<li class="event data-finding{' is-resolved' if resolved else ''}">
<div class="data-finding-head"><h3>{html.escape(PurePosixPath(finding["path"]).name)}</h3>
<span class="badge {'success' if resolved else 'warning'}">{html.escape(badge)}</span>
{batch_checkbox(finding) if selectable else ''}</div>
<p class="event-meta"><code>{html.escape(finding["path"])}</code></p>
{f'<p class="scrub-outcome">{html.escape(outcome)}</p>' if outcome and not resolved else ''}
{f'<p>{html.escape(ADVICE[finding["category"]])}</p>' if not resolved else ''}
{actions}
<details class="event-disclosure"><summary><span class="disclosure-title">Evidence</span></summary><div class="event-disclosure-body">
<p class="event-meta">First detected: {_date(finding["first_seen"])} · Last checked: {_date(finding["last_checked"])}</p>
<p>Inspect the saved PAR2 evidence and file identity on the controller.</p>
<pre><code>{html.escape(shlex.join(command))}</code></pre>
<a class="refresh-link" href="https://github.com/bluehexagons/basaltwater/blob/main/docs/storage/scrub-recovery.md">Read the scrub recovery guide ↗</a></div></details></li>'''
        body += '</ul>'
    return body + _pagination(query, page, total, "page", "findings") + '</section>' + health


def _activity(sections: list[tuple[dict, str]], *, expand: bool = False) -> str:
    if not sections:
        return ""
    expanded = expand or any(status.get("error") or status.get("available") is False
                   or any(status.get(key) for key in ("requests", "latest", "blocked", "outstanding", "other_active"))
                   or status.get("unit_state") in {"active", "activating", "deactivating", "unavailable"}
                   for status, _content in sections)
    content = ''.join(content for _status, content in sections)
    return ('<details class="data-activity"' + (' open' if expanded else '')
            + '><summary>Activity &amp; approvals</summary>'
            + (content or '<p class="data-notice">No recent requests. Review a change to create an approval request.</p>')
            + '</details>')


def render_shares_data(state, style: str, query: dict[str, str], *, review: str = "", error: str = "",
                       routine_fields: dict | None = None, share_fields: dict | None = None) -> str:
    snapshot = storage.load_storage_snapshot()
    view = query.get("view", "overview")
    manager = getattr(state, "data", None)
    status = manager.snapshot() if manager is not None else {}
    routine_manager = getattr(state, "routines", None)
    routine_status = routine_manager.snapshot() if routine_manager is not None else {}
    routine_reason = routines.unavailable_reason(routine_status)
    if not snapshot.get("available") or not snapshot.get("routine_management", {}).get("available"):
        routine_reason = "Routine configuration is unavailable in this export."
    visible = _visible_views(snapshot, routine_status, status)
    if view == "shares" and snapshot.get("samba_installed") is False:
        view = "overview"
    header = f'''<header class="dashboard-header"><div><p class="eyebrow">Host administration</p><h1>Shares &amp; Data</h1>
<p class="lede">Samba access, recurring copies and file integrity on <code>{html.escape(state.manifest["host"])}</code>.</p></div>
<div class="data-header-links"><a class="refresh-link" href="{html.escape('/shares-data?' + urlencode(query), quote=True)}">Refresh snapshot</a>
<a class="refresh-link" href="https://github.com/bluehexagons/basaltwater/blob/main/docs/services/shares-data.md" target="_blank" rel="noopener noreferrer">Usage guide ↗</a></div></header>'''
    body = '<nav class="data-tabs" aria-label="Shares and data views">' + ''.join(
        '<a href="/shares-data?view={}"{}>{}</a>'.format(
            key, ' aria-current="page"' if key == view else '', html.escape(label),
        ) for key, label in VIEWS.items() if key in visible or key == view
    ) + '</nav>'
    if snapshot.get("available"):
        links = []
        if view == "overview":
            links = [("data-overview", "Summary"), ("data-setup", "Set up a task"), ("filesystem-observations", "Linux filesystems"), ("btrfs-health", "Btrfs health")]
        elif view == "shares":
            links = [("samba-heading", "Shares"), ("samba-accounts", "Accounts and passwords")]
        elif view == "scrubs":
            links = [("filesystem-observations", "Linux filesystems"), ("btrfs-health", "Btrfs health")]
            if snapshot.get("jobs"):
                links = [("findings-heading", "Findings"), *([("recovery-status", "Recovery activity")] if manager is not None else []),
                         ("scrub-health", "Task health"), *links]
            if snapshot.get("routine_management", {}).get("available"):
                links.append(("routine-list-heading", "Manage scrub tasks"))
        if links:
            body += '<nav class="catalog-nav" aria-label="On this page">' + ''.join(
                f'<a href="#{anchor}">{label}</a>' for anchor, label in links) + '</nav>'
    if error:
        body += f'<p class="event" role="alert">{html.escape(error)}</p>'
    body += review
    csrf = f'<input type="hidden" name="csrf" value="{html.escape(getattr(state, "csrf_token", ""), quote=True)}">'
    activity = []
    if manager is not None and (view == "scrubs" or view == "overview" and status.get("latest")):
        activity.append((status, render_status(status)))
    samba_manager = getattr(state, "samba", None)
    samba_status = samba_manager.snapshot() if samba_manager is not None and view == "shares" else {}
    if samba_manager is not None and view == "shares":
        activity.append((samba_status, samba.render_status(samba_status, csrf)))
    share_manager = getattr(state, "share_actions", None)
    share_status = share_manager.snapshot() if share_manager is not None and view == "shares" else {}
    if share_manager is not None and view == "shares":
        activity.append((share_status, shares.render_status(share_status, csrf)))
    if routine_manager is not None and (view in {"routines", "scrubs"}
            or view == "overview" and (routine_status.get("requests") or routine_status.get("latest"))):
        activity.append((routine_status, routines.render_status(routine_status, csrf)))
    if view != "scrubs" or not snapshot.get("available"):
        body += _activity(activity, expand=bool(error))
    if query.get("template") and routine_reason and routine_fields is None:
        body += _template_preview(query, routine_reason)
    if share_fields is not None and view != "shares" and snapshot.get("available"):
        body += shares.render_draft(share_fields)
    if routine_fields is not None and (not snapshot.get("available")
            or not snapshot.get("routine_management", {}).get("available")):
        body += routines.render_draft(routine_fields)
    if not snapshot.get("available"):
        body += '<p class="empty" role="status">Shares &amp; Data snapshot unavailable or stale. Check the web panel audit exporter and refresh after its next run. This does not mean the host has no shares, routines or findings.</p>'
        if view == "overview":
            body += _setup_templates(editing_reason="Configuration inventory is unavailable.")
        if share_fields is not None:
            body += shares.render_draft(share_fields)
    else:
        body += f'<p class="data-notice">Snapshot: {_date(snapshot["generated_at"])}. Exported every five minutes. Refreshing this page reads the latest export.</p>'
        inventory = snapshot.get("inventory", {"available": False})
        if view == "overview":
            body += (_overview(snapshot, visible) + _setup_templates(editing_reason=routine_reason)
                     + render_filesystem_snapshot(snapshot.get("filesystems")) + render_btrfs(snapshot.get("btrfs")))
        elif view == "shares":
            controls = (share_manager is not None and not shares.unavailable_reason(share_status)
                        and snapshot.get("share_management", {}).get("available") is True)
            if controls and not review:
                body += shares.render_editor(snapshot, query, csrf, share_fields)
            elif share_fields is not None:
                body += shares.render_draft(share_fields)
            body += _shares(inventory, state.manifest["host"], controls=controls)
            body += samba.render_accounts(snapshot.get("samba", {"available": False}), csrf,
                                          controls=samba_manager is not None and not samba.unavailable_reason(samba_status),
                                          password_controls=getattr(state, "credential_transport_available", lambda: False)())
        elif view == "routines":
            control = snapshot.get("routine_management", {})
            if control.get("available"):
                body += _managed_routines(control, query, csrf,
                    controls=routine_manager is not None and not routines.unavailable_reason(routine_status), review=bool(review), submitted=routine_fields)
            else:
                body += '<p class="data-notice">Routine editing needs a complete supported export of the configuration and pause controls. Check the exporter and setup recovery state; the older inventory below may be incomplete.</p>'
                body += _routines(inventory)
        else:
            control = snapshot.get("routine_management", {})
            reports = _scrubs(snapshot, query, state.manifest["host"], csrf=csrf,
                              controls=manager is not None and not unavailable_reason(status),
                              compare=manager is not None and status.get("available", False), latest=status.get("latest"))
            editing = bool(query.get("form") or query.get("routine") or routine_fields)
            if not editing:
                body += reports
            if control.get("available"):
                body += _managed_routines(control, query, csrf,
                    controls=routine_manager is not None and not routines.unavailable_reason(routine_status), review=bool(review), submitted=routine_fields)
            else:
                body += '<p class="data-notice">Scrub editing needs a complete supported export of the configuration and pause controls. Existing integrity reports remain available.</p>'
            if editing:
                body += reports
            body += _activity(activity, expand=bool(error))
            body += render_filesystem_snapshot(snapshot.get("filesystems")) + render_btrfs(snapshot.get("btrfs"))
    return render_document(client="enhance", title=f'Shares & Data · {state.manifest["host"]}', style=style + STYLE + COMPARISON_STYLE,
                           header=header, content=body, navigation=state.navigation("shares-data"),
                           footer='<footer><a href="/admin">Admin controls</a><span>Configuration and recorded integrity · no automatic refresh</span></footer>')
