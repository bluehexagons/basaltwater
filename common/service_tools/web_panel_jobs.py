"""Read-only, on-demand visibility into managed systemd maintenance jobs."""

from __future__ import annotations

import html
import threading
import urllib.parse
from collections.abc import Iterable
from dataclasses import dataclass

from lib.systemd_timers import format_timer_next_trigger

from common.service_tools.web_panel_templates import (
    BRAND_NETWORK, INSPECTION_STYLE, NavigationItem, inspection_header, panel_navigation, render_document, render_heading,
)
from common.service_tools.web_panel_diagnostics import JOB_SERVICES, _bounded_command, load_errors_link
from common.service_tools.web_panel_storage import render_storage
from common.service_tools.web_panel_agent_tools import tool_link


_PROPERTIES = (
    "Id", "LoadState", "ActiveState", "UnitFileState", "Unit", "Persistent",
    "NextElapseUSecRealtime", "NextElapseUSecMonotonic", "LastTriggerUSec",
    "Result", "ExecMainStartTimestamp", "ExecMainExitTimestamp", "ExecMainStatus",
)
_COLLECTOR = threading.BoundedSemaphore(1)
STYLE = """
section.job-card {border:1px solid var(--divider);border-left:4px solid var(--line);box-shadow:none;
  padding:16px 18px 6px;margin-top:14px;scroll-margin-top:16px}
section.job-card.error {border-left-color:var(--bad)}
section.job-card.warning {border-left-color:var(--warning)}
section.job-card .event-head {align-items:center;flex-wrap:wrap;gap:6px 12px}
.job-badges {display:flex;flex-wrap:wrap;gap:6px}
.job-card .job-facts {margin:12px 0;gap:6px 20px;grid-template-columns:repeat(auto-fit,minmax(min(100%,14rem),1fr))}
.job-card .inspection-actions {border-top:1px solid var(--divider)}
.job-card details {margin:0 auto 0 0}
.job-card details[open] {width:100%}
.job-card details[open] dl {margin-top:0}
.job-index {margin:0 auto 0 0}
.job-index[open] {flex-basis:100%}
.job-index nav.catalog-nav {margin:0;padding:0 0 10px}
.job-index a {gap:6px;flex-wrap:wrap}
.job-index small {color:var(--muted);font-size:.8rem}
.job-card:target {outline:2px solid var(--accent);outline-offset:3px}
.job-card .inspection-note {margin:6px 0}
@media(max-width:560px) {
  .job-card .job-facts > div {display:flex;flex-wrap:wrap;justify-content:space-between;align-items:baseline;gap:0 8px}
  .job-card .job-facts dd {margin:0}
  section.job-card .event-head {align-items:start}
  .job-card .inspection-actions details {width:100%}
}
"""


@dataclass(frozen=True)
class JobSnapshot:
    jobs: list[dict[str, str]]
    issues: list[str]
    absent: int = 0


def parse_job_query(raw: str) -> bool:
    if len(raw) > 64:
        raise ValueError("Invalid scheduled job query")
    query = urllib.parse.parse_qs(raw, keep_blank_values=True, max_num_fields=1)
    if query not in ({}, {"load": ["1"]}):
        raise ValueError("Invalid scheduled job query")
    return bool(query)


def _reported(value: str | None) -> bool:
    return bool(value and value not in {"n/a", "0", "infinity", "[not set]"})


def collect_jobs() -> JobSnapshot:
    """Inspect fixed timer/service pairs in one bounded systemctl request."""

    if not _COLLECTOR.acquire(blocking=False):
        return JobSnapshot([], ["A scheduled job inspection is running. Try loading again shortly."])
    try:
        units = [unit for service in JOB_SERVICES for unit in (service, service.removesuffix(".service") + ".timer")]
        output, issue = _bounded_command([
            "systemctl", "show", *units, "--no-pager", "--property=" + ",".join(_PROPERTIES),
        ])
        records = {}
        for block in output.strip().split("\n\n"):
            fields = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
            if fields.get("Id") in units:
                records[fields["Id"]] = fields
        issues = [issue] if issue else []
        jobs = []
        absent = 0
        for service, label in JOB_SERVICES.items():
            timer_name = service.removesuffix(".service") + ".timer"
            timer = records.get(timer_name, {})
            runtime = records.get(service, {})
            if timer.get("LoadState") == "not-found":
                absent += 1
                continue
            if timer.get("LoadState") != "loaded":
                issues.append(f"{label}: timer information unavailable.")
                continue
            status, tone = "No run recorded", "info"
            started = runtime.get("ExecMainStartTimestamp")
            result = runtime.get("Result", "")
            if runtime.get("LoadState") != "loaded" or timer.get("Unit") != service:
                status, tone = "Service information unavailable", "warning"
            elif runtime.get("ActiveState") in {"active", "activating", "deactivating", "reloading"}:
                status = "Running"
            elif runtime.get("ActiveState") == "failed" or result not in {"", "success"}:
                status, tone = "Last run failed", "error"
            elif _reported(started) and result == "success":
                status = "Last run succeeded"
            elif _reported(started):
                status, tone = "Last result unavailable", "warning"
            elif _reported(timer.get("LastTriggerUSec")):
                status, tone = "Timer triggered; result unavailable", "warning"
            timer_state = timer.get("ActiveState", "unknown")
            if timer_state != "active" and tone == "info":
                tone = "warning"
            jobs.append({
                "label": label, "service": service, "status": status, "tone": tone,
                "timer": timer_state, "enabled": timer.get("UnitFileState") or "Not reported",
                "next": format_timer_next_trigger(timer),
                "triggered": timer.get("LastTriggerUSec") if _reported(timer.get("LastTriggerUSec")) else "No trigger recorded",
                "started": str(started) if _reported(started) else "No start recorded",
                "finished": runtime.get("ExecMainExitTimestamp") if _reported(runtime.get("ExecMainExitTimestamp")) else "No finish recorded",
                "result": (result or "Not reported") if _reported(started) or result not in {"", "success"} else "No result recorded",
                "exit": runtime.get("ExecMainStatus", "Not reported") if _reported(started) else "Not recorded",
                "persistent": {"yes": "Yes", "no": "No"}.get(timer.get("Persistent", ""), "Not reported"),
            })
        jobs.sort(key=lambda job: ({"error": 0, "warning": 1, "info": 2}[job["tone"]], job["label"]))
        return JobSnapshot(jobs, issues, absent)
    finally:
        _COLLECTOR.release()


def render_jobs(
    load: bool,
    style: str,
    host: str,
    *,
    navigation: Iterable[NavigationItem] | None = None,
    agent_tools: bool = False,
) -> str:
    content = f'<div class="empty-art">{BRAND_NETWORK}<p>Select Load scheduled jobs to inspect maintenance timers and their last runs.</p></div>'
    plan = tool_link("maintenance", "Prepare an agent maintenance plan") if agent_tools else ""
    if load:
        snapshot = collect_jobs()
        notices = "".join(f"<li>{html.escape(issue)}</li>" for issue in snapshot.issues)
        content = f'<aside class="audit-issues" role="status"><strong>Collection notice</strong><ul>{notices}</ul></aside>' if notices else ""
        storage = any(job["service"] == "storage-ops.service" for job in snapshot.jobs)
        if snapshot.jobs:
            total = len(snapshot.jobs)
            attention = sum(job["tone"] != "info" for job in snapshot.jobs)
            summary = f'{total} installed {"job" if total == 1 else "jobs"}'
            if attention:
                summary += f' · {attention} {"needs" if attention == 1 else "need"} attention'
            links = ""
            for job in snapshot.jobs:
                issue = ""
                if job["tone"] != "info":
                    reason = job["status"] if job["tone"] == "error" or job["timer"] == "active" else "Timer " + job["timer"]
                    issue = f'<small>{html.escape(reason)}</small>'
                links += (f'<a href="#job-{html.escape(job["service"])}">'
                          f'{html.escape(job["label"])}{issue}</a>')
            if storage:
                links += '<a href="#storage-heading">Storage integrity</a>'
            content += (f'<div class="inspection-bar"><p><strong>{summary}</strong> · Host&nbsp;time</p>'
                        f'<details class="job-index"><summary>Jump to a job</summary>'
                        f'<nav class="catalog-nav" aria-label="Installed jobs">{links}</nav></details>{plan}</div>')
            plan = ""
        elif snapshot.issues:
            content += '<p class="empty">No timer details were returned. Refresh scheduled jobs to try again.</p>'
        for job in snapshot.jobs:
            result_tone = "success" if job["status"] == "Last run succeeded" else job["tone"]
            timer_badge = (
                f'<span class="badge warning">Timer {html.escape(job["timer"])}</span> '
                if job["timer"] != "active" else ""
            )
            facts = {
                key: f'<div><dt>{label}</dt><dd>{html.escape(job[key])}</dd></div>'
                for key, label in (
                    ("timer", "Timer state"), ("enabled", "Start at boot"),
                    ("next", "Next trigger"), ("triggered", "Last timer trigger"),
                    ("started", "Last process start"), ("finished", "Last process finish"),
                    ("result", "Service result"), ("exit", "Process exit status"),
                    ("persistent", "Catch up missed calendar runs"),
                )
            }
            timing = "started" if job["status"] == "Running" else "finished"
            primary_facts = "".join(facts.pop(key) for key in ("next", timing, "enabled"))
            url = "/logs?" + urllib.parse.urlencode({"service": job["service"], "window": "24h", "priority": "7"})
            advice = ""
            if job["tone"] == "error":
                advice = 'Check recent errors and the last exit status before retrying.'
            elif job["timer"] != "active":
                advice = 'Check whether this timer should be enabled. A previous success does not confirm the next run.'
            elif job["status"] == "Running":
                advice = 'Refresh scheduled jobs to check for completion.'
            elif job["tone"] != "info":
                advice = 'Open the job logs to check what happened on the last run.'
            content += f'''<section class="event job-card {job["tone"]}" id="job-{html.escape(job["service"])}" tabindex="-1" aria-label="{html.escape(job['label'], quote=True)}">
<div class="event-head">{render_heading(job['label'], "jobs")}<div class="job-badges">{timer_badge}<span class="badge {result_tone}">{html.escape(job['status'])}</span></div></div>
{'<p class="inspection-note">' + advice + '</p>' if advice else ''}
<dl class="job-facts">{primary_facts}</dl><div class="inspection-actions"><details><summary>Run and timer details</summary><dl class="job-facts">{"".join(facts.values())}</dl></details><a href="{html.escape(url, quote=True)}">Inspect job logs</a>
{load_errors_link(job["service"]) if job["tone"] == "error" else ""}
{tool_link("job", "Prepare agent job review", service=job["service"], window="168h", priority="7") if agent_tools else ""}</div></section>'''
        if not snapshot.jobs and not snapshot.issues:
            content += '<p class="empty">No supported maintenance timers are installed.</p>'
        if snapshot.jobs:
            content += ('<details class="inspection-note"><summary>About timer results</summary>'
                        '<p>Interval deadlines are approximate. Services can be inactive between runs. '
                        'A reboot or service manager reload can clear past results.</p>')
            if snapshot.absent:
                content += f'<p>{snapshot.absent} supported {"timer is" if snapshot.absent == 1 else "timers are"} not installed.</p>'
            content += '</details>'
        if storage:
            content += render_storage()
    content += plan
    header = inspection_header("Scheduled jobs", "Updates, security and housekeeping", host, "/jobs",
                               "Refresh scheduled jobs" if load else "Load scheduled jobs")
    footer = '<footer><a href="#inspection">↑ Back to jobs</a><a href="/">Back to dashboard</a><span>Loaded on request · no automatic refresh</span></footer>'
    return render_document(
        title=f"Scheduled jobs · {host}",
        style=style + INSPECTION_STYLE + STYLE,
        header=header,
        content=content,
        navigation=panel_navigation(current="jobs") if navigation is None else navigation,
        footer=footer,
    )
