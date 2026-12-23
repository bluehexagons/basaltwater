"""Saved activity for the host and agent dashboards."""

from __future__ import annotations

import time
from collections import Counter
from typing import Any

from common.service_tools.web_panel_agent_display import (
    _duration, _escape, _other_schedules, _run_seconds, _task_needs_review, _time,
    render_active, run_failed, run_label, running_time,
)
from common.service_tools.web_panel_agent_hub import agent_document
from common.service_tools.web_panel_refresh import render_log_time
from common.service_tools.web_panel_t3 import render_workspace
from common.service_tools.web_panel_templates import render_heading
from lib.diagnostic_redaction import redact_diagnostic_text as _redact_log_message
from lib.agent.tasks import repeat_seconds


def _render_run_summary(tasks: list[dict[str, Any]], runs: list[dict[str, Any]], pending: dict[str, list[dict[str, Any]]]) -> str:
    finished = [run for run in runs if run["status"] != "running"]
    counts = Counter(run_label(run) for run in finished)
    completed = counts["completed"] + counts["complete"]
    failed = counts["failed"] + counts["interrupted"]
    cancelled = counts["cancelled"]
    drafts = sum(task.get("draft", False) for task in tasks)
    draft_label = "1 draft" if drafts == 1 else f"{drafts} drafts"
    total = "1 finished run" if len(finished) == 1 else f"{len(finished)} finished runs"
    outcomes = f"{failed} failed or interrupted · {cancelled} cancelled · {total}" if finished else "No finished runs yet"
    for outcome, label in (("blocked", "blocked"), ("waiting", "waiting"), ("progress", "reported progress")):
        if counts[outcome]:
            outcomes += f" · {counts[outcome]} {label}"
    cards = (
        ("Work queue", f'{sum(run["status"] == "running" for run in runs)} running', f'{sum(task["queued"] for task in tasks)} queued · executes one at a time'),
        ("Schedules", f'{sum(task["enabled"] and bool(repeat_seconds(task)) for task in tasks)} repeating', f'{draft_label} · {sum(task.get("auto_paused", False) for task in tasks)} paused after failures' + _other_schedules(tasks)),
        ("Recent outcomes", f"{completed} completed", outcomes),
        ("Needs review", str(sum(_task_needs_review(task, runs, pending) for task in tasks)), "Pending follow-up, auto-paused or latest result failed, blocked or interrupted"),
    )
    return '<dl class="overview-grid agent-summary" aria-label="Agent workflow summary">' + "".join(
        f'<div class="metric"><dt>{label}</dt><dd><span class="metric-value">{_escape(value)}</span><span class="metric-description">{_escape(note)}</span></dd></div>'
        for label, value, note in cards
    ) + '</dl>'


def render_agent_activity(state: Any, *, summary: str = "") -> str:
    """Summarize saved panel activity without invoking tools or diagnostics."""

    heading = f'''<section aria-labelledby="agent-activity-heading"><div class="section-heading">
{render_heading("Agent activity", "agents", heading_id="agent-activity-heading")}<a class="refresh-link" href="/agents?view=tasks">Manage prompt tasks →</a></div>{summary}'''
    manager = state.agent_tasks
    try:
        snapshot = manager.snapshot()
    except (OSError, RuntimeError, ValueError):
        return heading + '<p class="empty">Agent activity is unavailable. Open Agents to inspect account and task-storage readiness.</p></section>'
    tasks, runs = snapshot["tasks"], snapshot["runs"]
    now = time.time()
    active = next((run for run in runs if run["status"] == "running"), None)
    latest = next((run for run in reversed(runs) if run["status"] != "running"), None)
    schedules = [task for task in tasks if task["enabled"]]
    timed = [task for task in schedules if task["next_run"] is not None]
    upcoming = min(timed, key=lambda task: task["next_run"]) if timed else None
    paused = sum(task.get("auto_paused", False) for task in tasks)
    last_by_task = {run["task"]["id"]: run for run in runs}
    outcomes = [run_label(last_by_task[task["id"]]) for task in tasks if task["id"] in last_by_task]
    failed = sum(outcome in {"failed", "interrupted"} for outcome in outcomes)
    blocked = outcomes.count("blocked")
    drafts = sum(task.get("draft", False) for task in tasks)
    draft_label = f'{drafts} draft' + ('' if drafts == 1 else 's')
    saved_label = f'{len(tasks)} saved task' + ('' if len(tasks) == 1 else 's')
    failed_label = f'{failed} saved task' + ('' if failed == 1 else 's')
    cards = (
        ("Work queue", "1 running" if active else "Idle", f'{sum(task["queued"] for task in tasks)} queued · one run at a time', ""),
        ("Schedules", f'{sum(bool(repeat_seconds(task)) for task in schedules)} repeating', f'{draft_label} · {saved_label}' + _other_schedules(tasks), ""),
        ("Needs review", f'{paused} auto-paused', f'{failed_label} last failed or interrupted · {blocked} blocked · retained history', "warning" if paused or failed or blocked else ""),
        ("Latest finished run", run_label(latest).capitalize() if latest else "Not run",
         latest["task"]["title"] if latest else "No retained finished runs", "failed" if latest and run_failed(latest) else ""),
    )
    metrics = '<dl class="overview-grid">' + "".join(
        f'<div class="metric"><dt>{label}</dt><dd><span class="metric-value {tone}">{_escape(value)}</span><span class="metric-description">{_escape(note)}</span></dd></div>'
        for label, value, note, tone in cards
    ) + '</dl>'
    notes = []
    if manager.error:
        notes.append('<p class="endpoint"><strong>Scheduler needs attention.</strong> Open Agents for details; saved counts do not prove it is executing work.</p>')
    if active:
        notes.append(f'<p class="endpoint"><a class="refresh-link" href="/agents?run={active["id"]}#run-{active["id"]}">Running: {_escape(active["task"]["title"])}</a> · {running_time(active, now)}</p>')
    if upcoming:
        due = "Overdue; waiting for scheduler" if upcoming["next_run"] <= now else "Next scheduled"
        notes.append(f'<p class="endpoint">{due}: {_escape(upcoming["title"])} · {_time(upcoming["next_run"])}</p>')
    if latest:
        notes.append(f'<p class="endpoint"><a class="refresh-link" href="/agents?run={latest["id"]}#run-{latest["id"]}">Review latest run</a> · {_time(latest["finished_at"])} · {_duration(_run_seconds(latest, now))} duration</p>')
    notes.append('<a class="refresh-link" href="/agent-tools">Prepare a system checkup or data task →</a>')
    return heading + metrics + '<div class="agent-activity-notes">' + "".join(notes) + '</div></section>'


def _task_lists(tasks: list[dict[str, Any]], runs: list[dict[str, Any]], pending: dict[str, list[dict[str, Any]]]) -> str:
    attention = []
    for task in tasks:
        if not _task_needs_review(task, runs, pending):
            continue
        latest = next((run for run in reversed(runs) if run['task']['id'] == task['id']), None)
        proposals = pending.get(task["id"], [])
        if proposals:
            label = "Review follow-up" if len(proposals) == 1 else f"{len(proposals)} follow-ups to review"
            proposal = proposals[0].get("follow_up")
            preview = str(proposal.get("reason", "")) if isinstance(proposal, dict) else ""
        else:
            label = task.get("stop_reason") or (run_label(latest).capitalize() if latest else "Needs review")
            preview = (latest.get("summary") or latest.get("message")) if latest else ""
        attention.append(f'<li><a href="/agents?view=tasks#task-{task["id"]}"><strong>{_escape(task["title"])}</strong></a>'
                         f'<small>{_escape(_redact_log_message(label))}</small>'
                         + ('<p>' + _escape(_redact_log_message(preview)[:220]) + '</p>' if preview else '') + '</li>')
    recent = []
    for run in reversed(runs[-5:]):
        outcome = run_label(run)
        recent.append(f'<li><a href="/agents?run={run["id"]}#run-{run["id"]}"><strong>{_escape(run["task"]["title"])}</strong></a>'
                      f'<small>{_escape(outcome.capitalize())} · {_time(run["started_at"])}</small>'
                      '<p>' + _escape(_redact_log_message(run.get('summary') or run.get('message') or '')[:280]) + '</p></li>')
    left = '<section class="agent-dashboard-box"><div class="section-heading">' + render_heading('Needs attention', 'agents') + '<a href="/agents?view=tasks">Tasks</a></div>'
    left += '<ul class="agent-dashboard-list">' + ''.join(attention[:6]) + '</ul>' if attention else '<p class="endpoint">No saved tasks need review.</p>'
    if len(attention) > 6:
        remaining = len(attention) - 6
        label = "1 more task needs" if remaining == 1 else f"{remaining} more tasks need"
        left += f'<p class="endpoint">{label} review.</p>'
    left += '</section><section class="agent-dashboard-box"><div class="section-heading">' + render_heading('Recent runs', 'jobs') + '<a href="/agents?view=history">All run history</a></div>'
    left += '<ul class="agent-dashboard-list">' + ''.join(recent) + '</ul>' if recent else '<p class="empty">No runs recorded. Run a task to see its report here.</p>'
    return left + '</section>'


def render_dashboard(state: Any, style: str, tasks: list[dict[str, Any]], runs: list[dict[str, Any]],
                      pending: dict[str, list[dict[str, Any]]], *, worker_note: str, error: str, summary: str, storage_error: bool) -> str:
    """Summarize saved evidence without running tools or rendering other tabs."""
    from common.service_tools import web_panel_maintenance as maintenance
    from lib.agent.inbox import AgentInbox

    features = state.features()
    manager = state.agent_tasks
    workspace = render_workspace(state, compact=True)
    actions = '<a class="refresh-link" href="/agents">Refresh status</a>'
    metrics = active = ""
    if features.prompts:
        description = "Current work and reviews."
        actions += '<a class="refresh-link agent-primary" href="/agents?view=new">New task</a>'
        error = error or manager.error
        if storage_error:
            left = ('<section class="agent-dashboard-box"><p>Saved tasks and history are unavailable.</p>'
                    '<a href="/agents">Retry task storage</a></section>')
        elif not tasks and not runs:
            left = ('<section class="agent-dashboard-box">' + render_heading("Start your first task", "agents")
                    + '<p>Write a prompt or choose a template. You can save a draft, run once, or set a schedule.</p>'
                    '<p><a href="/agents?view=templates">Browse templates</a></p>'
                    '<p><a href="/agent-tools">Set up a guided system or data task</a></p></section>')
        else:
            metrics = _render_run_summary(tasks, runs, pending)
            active = render_active(tasks, runs, time.time())
            left = _task_lists(tasks, runs, pending)
    else:
        description = "Workspace access and runtime status." if features.t3 else "Runtime status and feedback."
    alert = '<aside class="status failed" role="alert">' + _escape(error) + '</aside>' if error else ''
    right = ''
    if 'maintenance-agent' in features.pages:
        right += '<section class="agent-dashboard-box">' + render_heading('Maintenance', 'maintenance')
        try:
            policy, records = maintenance.load_policy(), maintenance.load_reports()
            latest = records['reports'][-1] if records['reports'] else None
            right += '<p><strong>' + ('Automatic checks enabled' if policy['enabled'] else 'Manual checks only') + '</strong></p>'
            right += '<p class="endpoint">Automatic host checks ' + ('on' if policy['enabled'] and policy['host_checks'] else 'off') + ' · security audits ' + ('on' if policy['enabled'] and policy['security'] else 'off') + ' · housekeeping ' + ('on' if policy['enabled'] and policy['routines'] else 'off') + '</p>'
            if latest:
                count = len(latest["issues"])
                right += f'<p class="endpoint">Last check: {render_log_time(latest["checked_at"], compact=True)} · {count} finding{"s" if count != 1 else ""}</p>'
            else:
                right += '<p class="endpoint">No checks recorded.</p>'
            right += f'<form method="post" action="/actions/maintenance-agent"><input type="hidden" name="csrf" value="{_escape(state.csrf_token)}"><button name="submit" value="run">Check once now</button></form>'
        except (OSError, ValueError, RuntimeError):
            right += '<p class="empty">Maintenance state unavailable. Open its tab for recovery guidance.</p>'
        right += '<p><a href="/maintenance-agent">Settings and maintenance records</a></p></section>'
    if 'agent-inbox' in features.pages:
        right += '<section class="agent-dashboard-box">' + render_heading('Operator inbox', 'notifications')
        try:
            mail = AgentInbox(manager.home).list('operator')
            right += f'<p><strong>{len(mail)} unread message{"s" if len(mail) != 1 else ""}</strong></p><p class="endpoint">Agent environment feedback and account-local messages.</p>'
            if mail:
                right += '<p>' + _escape(_redact_log_message(mail[-1]['message'])[:180]) + '</p>'
        except (OSError, ValueError, RuntimeError):
            right += '<p class="empty">Inbox state unavailable.</p>'
        right += '<a href="/agent-inbox">Read and archive feedback</a></section>'
    diagnostics = state.agent_diagnostics.snapshot()
    right += '<section class="agent-dashboard-box">' + render_heading('Runtime readiness', 'diagnostics')
    if worker_note:
        right += '<p class="endpoint">' + _escape(worker_note) + '</p>'
    right += '<p class="endpoint">Readiness: ' + _escape(diagnostics['status'].replace('_', ' ')) + '</p>'
    right += '<a href="/agents?view=diagnostics">Installation and sign-in checks</a></section>'
    if features.prompts:
        panels = '<div>' + left + '</div><div>' + workspace + right + '</div>'
    else:
        panels = workspace + right
    return agent_document(state, style, title="Agents dashboard", current="dashboard", actions=actions,
        description=description, client="live" if summary else "static",
        content=alert + summary + metrics + active + '<div class="agent-dashboard-grid">' + panels + '</div>')
