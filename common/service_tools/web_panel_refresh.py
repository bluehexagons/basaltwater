"""Panel interactions, timestamps and status regions."""

from __future__ import annotations

import hashlib
import html
import json
from datetime import datetime, timezone
from typing import Any

from common.service_tools.web_panel_assets import integrity, script

# One deferred request per page. Bind each response, integrity attribute and
# cache key to exactly the same bytes, including the statement boundaries.
SCRIPT_PATH = "/assets/panel-refresh.js"
SCRIPTS = {
    "enhance": script("enhancements.js"),
    "reports": script("web-reports.js"),
    "live": script("dashboard.js", "enhancements.js"),
    "publishing": script("enhancements.js", "publishing.js", "github-picker.js"),
}
SCRIPT_URLS = {name: f"{SCRIPT_PATH}?v={hashlib.sha256(body.encode()).hexdigest()}" for name, body in SCRIPTS.items()}
SCRIPT_TAGS = {name: f'<script src="{SCRIPT_URLS[name]}" integrity="{integrity(body)}" defer></script>'
               for name, body in SCRIPTS.items()}
SCRIPT_CSP = " ".join(f"'{integrity(body)}'" for body in SCRIPTS.values())
VERSIONED_SCRIPTS = {SCRIPT_URLS[name]: body for name, body in SCRIPTS.items()}

# Dashboard checks and the unversioned route use the live status client.
SCRIPT = SCRIPTS["live"]
SCRIPT_URL = SCRIPT_URLS["live"]
SCRIPT_TAG = SCRIPT_TAGS["live"]


def _utc_label(stamp: datetime) -> str:
    return stamp.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def render_log_time(original: str, *, compact: bool = False) -> str:
    """Keep the source timestamp and mark only absolute times for localization."""
    escaped = html.escape(original)
    try:
        stamp = datetime.fromisoformat(original)
        if stamp.utcoffset() is not None:
            utc = stamp.astimezone(timezone.utc).isoformat()
            label = _utc_label(stamp) if compact else escaped
            return f'<time data-local-time datetime="{utc}" title="{escaped}">{label}</time>'
    except (ValueError, OverflowError):
        pass
    return escaped


STYLE = """
.panel-status {display:flex;align-items:center;flex-wrap:wrap;gap:6px 12px;margin:8px 0;
 font-size:.8rem;color:var(--muted);font-variant-numeric:tabular-nums}
.panel-status [data-source-health] {display:inline-flex;gap:6px;align-items:center;font-weight:700}
.panel-status [data-source-health]::before {content:"";width:8px;height:8px;border-radius:50%;background:currentColor}
[data-source-health=fresh] > .panel-status [data-source-health] {color:var(--ok)}
[data-source-health=stale] > .panel-status [data-source-health],
[data-source-health=incomplete] > .panel-status [data-source-health],
[data-transport=connection-error] [data-panel-transport], [data-transport=paused] [data-panel-transport] {color:var(--warning)}
[data-source-health=unavailable] > .panel-status [data-source-health],
[data-transport=authorization-error] [data-panel-transport] {color:var(--bad)}
.panel-status button {min-height:44px;padding:8px 10px;font-size:.8rem;background:var(--panel);
 border:1px solid var(--line);color:var(--accent);border-radius:7px}
.panel-status [data-update-controls] {display:flex;flex-wrap:wrap;gap:8px;margin-left:auto}
.panel-status [hidden],.panel-live [hidden] {display:none}
.panel-status [data-panel-pause] {background:transparent;border-color:transparent;text-decoration:underline;text-underline-offset:3px}
.panel-status [data-source-warnings]:empty {display:none}
.panel-status [data-source-warnings]:not(:empty) {flex-basis:100%;border-left:3px solid;
 padding:8px 12px;color:var(--warning);background:var(--stone-soft)}
.panel-summary {margin:6px 0;color:var(--text);font-size:.85rem;font-weight:650}
.panel-live > .filesystem-note {margin:4px 0 12px;color:var(--muted);font-size:.8rem}
.panel-live > [data-panel-elapsed]:not([hidden]) {font-size:.85rem;color:var(--accent)}
.panel-announcement {position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip-path:inset(50%);white-space:nowrap}
@media(max-width:700px){.panel-status [data-update-controls]{margin-left:0;flex-basis:100%}.panel-status button{width:auto}}
"""


def reload_section(heading: str, label: str, filters: dict[str, str]) -> str:
    """Submit a new dashboard GET even when already at this section."""
    fields = "".join(
        f'<input type="hidden" name="{html.escape(name, quote=True)}" value="{html.escape(value, quote=True)}">'
        for name, value in filters.items()
    )
    return (f'<form class="section-reload" method="get" action="/#{html.escape(heading, quote=True)}">'
            f'{fields}<button type="submit">{html.escape(label)}</button></form>')


def region(resource: str, label: str, content: str, value: dict[str, Any] | None = None) -> str:
    """Retain authoritative HTML and add controls only when JS is available."""
    escaped = html.escape(json.dumps(value, separators=(",", ":")), quote=True)
    stamp = value.get("observed_at") if value else None
    health = str(value["freshness"]) if value else "unknown"
    time_html = '<time data-source-time>Observation time unknown</time>'
    if stamp:
        timestamp = html.escape(stamp, quote=True)
        try:
            observed = _utc_label(datetime.fromisoformat(stamp))
        except (ValueError, OverflowError):
            observed = timestamp
        time_html = f'<time data-source-time datetime="{timestamp}" title="{timestamp}">Observed {observed}</time>'
    warnings = " ".join(value.get("warnings", [])) if value else ""
    refresh_label = {
        "agents": "Refresh summary", "proxmox": "Refresh summary", "audit": "Refresh summary",
        "storage": "Check progress", "storage-cleanup": "Check progress",
    }.get(resource, "Refresh status")
    return f'''<div class="panel-live" data-panel-resource="{html.escape(resource, quote=True)}" data-panel-label="{html.escape(label, quote=True)}" data-panel-snapshot="{escaped}" data-source-health="{health}">
<div class="panel-status" role="group" aria-label="{html.escape(label, quote=True)} updates"><span data-source-health>{health.capitalize()}</span>{time_html}
<span data-panel-transport>Snapshot on page load</span><span data-update-controls hidden>
<button type="button" data-panel-refresh>{refresh_label}</button><button type="button" data-panel-pause title="Applies to all status updates in this tab">Pause updates</button></span>
<span data-source-warnings>{html.escape(warnings)}</span><span class="panel-announcement" data-panel-announcement aria-live="polite" aria-atomic="true"></span></div>{content}</div>'''


def reading(state: Any, resource: str) -> dict[str, Any] | None:
    from common.service_tools.web_panel_status import StatusBusy
    try:
        return state.status.read(resource)
    except (StatusBusy, OSError, RuntimeError, ValueError):
        return None


def state_region(state: Any, resource: str, label: str, content: str, *, summary: str | None = None) -> str:
    return summary_region(resource, label, content, reading(state, resource), summary)


def summary_region(resource: str, label: str, content: str, value: dict[str, Any] | None, summary: str | None) -> str:
    if summary is not None and value and value["freshness"] != "unavailable":
        data = value["data"]
        if resource == "agents":
            latest = "No runs yet" if data["latest"] == "not-run" else "Latest run " + data["latest"]
            if data["latest"] == "progress":
                latest = "Latest run reported progress"
            summary = (f'{data["running"]} running · {data["queued"]} queued · {data["saved"]} saved · '
                       f'{data["paused"]} auto-paused · {latest}'
                       + (' · Scheduler needs attention' if data["scheduler_error"] else ''))
        elif resource == "proxmox":
            summary = (f'{data["running"]} running · {data["guests"]} reported guests and templates'
                       if data["guests"] is not None else 'Guest inventory unavailable')
        elif resource == "audit":
            count = data["events"]
            flagged = data["flagged"]
            summary = f'{count} {"event" if count == 1 else "events"} in the export'
            if flagged:
                summary += f' · {flagged} warning/error {"event" if flagged == 1 else "events"}'
    if summary is not None:
        content = f'<p class="panel-summary" data-panel-summary>{html.escape(summary)}</p>' + content
    return region(resource, label, content, value)


def agent_summary(state: Any) -> str:
    """Keep the live activity summary separate from static reports and forms."""
    if not state.features().prompts:
        return ""
    return agent_region(reading(state, "agents"))


def agent_region(value: dict[str, Any] | None) -> str:
    return summary_region("agents", "Agent activity",
        '<span data-panel-elapsed hidden></span>'
        '<p class="filesystem-note">Only this summary updates. Inspect changed runs or review requests again before deciding.</p>',
        value, "Saved agent activity")
