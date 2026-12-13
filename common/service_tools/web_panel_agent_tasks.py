"""Saved task queue, schedule timing and recovery actions."""

from __future__ import annotations

from typing import Any

from common.service_tools.web_panel_agent_catalog import _render_inspection_access, _render_storage_operation
from common.service_tools.web_panel_agent_display import (
    FILTERS, _duration, _escape, _other_schedules, _run_seconds, _task_needs_review, _time, filter_links, run_failed, run_label,
)
from common.service_tools.web_panel_agent_followups import _render_follow_up
from common.service_tools.web_panel_templates import render_heading
from lib.diagnostic_redaction import redact_diagnostic_text as _redact_log_message
from lib.agent_tasks import DEFAULT_FAILURE_LIMIT, repeat_seconds


def _action_form(csrf: str, identifier: str, action: str, label: str) -> str:
    return f'''<form method="post" action="/actions/agent-task"><input type="hidden" name="csrf" value="{_escape(csrf)}">
<input type="hidden" name="id" value="{_escape(identifier)}"><button class="agent-secondary" name="action" value="{action}">{label}</button></form>'''


def _next_run(task: dict[str, Any], now: float) -> str:
    # An explicit run takes precedence over a scheduled occurrence.
    if task["queued"]:
        if task["not_before"] > now:
            daily = task["daily_limit"] and task["daily_attempts"] >= task["daily_limit"]
            reason = "Daily limit reached" if daily else "Deferred"
            return f'{reason} · eligible {_time(task["not_before"])}'
        return "Waiting in queue"
    if not task["enabled"]:
        return "Not scheduled"
    if task["interval"] == "event":
        return "Waiting for an external event"
    due = max(task["next_run"], task["not_before"])
    if due <= now:
        return _time(due) + " · due, waiting for worker"
    return _time(due)


def _task_status(task: dict[str, Any], running: bool) -> str:
    if running:
        return "Cancellation requested" if task.get("cancel_requested") else "Running"
    if task["queued"]:
        return "Queued"
    if task["enabled"]:
        return "Scheduled"
    if task.get("draft"):
        return "Draft"
    if task.get("auto_paused"):
        return "Auto-paused"
    return "Paused" if repeat_seconds(task) or task["interval"] == "event" else "One-time"


def _task_controls(task: dict[str, Any], latest: dict[str, Any] | None, csrf: str,
                   now: float, running: bool) -> tuple[str, str]:
    if running or task["queued"]:
        controls = _action_form(csrf, task["id"], "cancel", "Cancel run" if running else "Cancel queued run")
    else:
        controls = _action_form(csrf, task["id"], "run", "Run once")
    if repeat_seconds(task) or task["interval"] == "event" or task["start_at"] > now or task["enabled"] and task["start_at"]:
        if task["enabled"]:
            controls += _action_form(csrf, task["id"], "pause", "Pause")
        else:
            controls += _action_form(csrf, task["id"], "resume", "Start schedule" if task.get("draft") else "Resume")
    if latest:
        controls += f'<a class="refresh-link" href="/agents?run={latest["id"]}#run-{latest["id"]}">{"View live run" if running else "View latest result"}</a>'
    elif task.get("last_run_id"):
        controls += f'<a href="/agents?receipt={task["id"]}.{task["last_run_id"]}">Inspect latest receipt</a>'
    more = f'<a href="/agents?copy={task["id"]}">Duplicate</a><a href="/agents?context={task["id"]}">Context and evidence</a>'
    if not running and not task["queued"]:
        controls += f'<a href="/agents?edit={task["id"]}">Edit</a>'
        more += _action_form(csrf, task["id"], "delete", "Remove")
        if task["persistence"] != "fresh":
            more += _action_form(csrf, task["id"], "reset-context", "Reset context")
    return controls, more


def _guidance(task: dict[str, Any], latest: dict[str, Any] | None, running: bool) -> str:
    if running:
        return "Cancellation stops local work. It cannot undo changes or cancel external operations."
    if task["queued"]:
        return "Cancel queued run clears this request and any queued events. It leaves the schedule unchanged."
    if (task.get("context_recovery") or {}).get("status") == "pending":
        return "Check Context and evidence for missing records. Repair evidence storage before retrying."
    if task.get("token_budget") and task.get("usage_uncertain"):
        return "Check retained receipts and reconcile lifetime token usage before retrying. Resume cannot reset usage."
    if task.get("auto_paused") and (repeat_seconds(task) or task["interval"] == "event"):
        return "Review the latest result first. Run once keeps the schedule paused. Resume clears the failure count and enables the schedule."
    if latest and run_label(latest) == "waiting":
        if not task["enabled"]:
            return "No automatic retry is scheduled. Check the report for what must happen before running again."
        if task["interval"] == "event":
            return "This task waits for the next event even if the report suggests a retry time."
    if latest and run_failed(latest):
        if latest["status"] == "interrupted":
            return "Check for partial changes in the workspace and any external jobs still running before retrying."
        if run_label(latest) == "blocked":
            return "Check the report for missing access or prerequisites. Review any follow-up before retrying."
        return "Check the report and execution settings before retrying. Run once uses the saved settings."
    if repeat_seconds(task):
        if task["enabled"]:
            return "Run once keeps this schedule active."
        action = "Start schedule" if task.get("draft") else "Resume"
        return f"Run once keeps this schedule inactive. Use {action} to enable it."
    return ""


def _render_task(state: Any, task: dict[str, Any], latest: dict[str, Any] | None,
                 proposals: list[dict[str, Any]], attention: bool, now: float) -> str:
    running = bool(latest and latest["status"] == "running")
    task_status = _task_status(task, running)
    controls, more = _task_controls(task, latest, state.csrf_token, now, running)
    last = _escape(run_label(latest)) if latest else "Outside recent history" if task["attempts"] else "Not run"
    failure_count = task.get("consecutive_failures", 0)
    failure_limit = task.get("failure_limit", DEFAULT_FAILURE_LIMIT)
    failure_label = f'{failure_count} consecutive failure' + ('' if failure_count == 1 else 's')
    failure_note = f'{failure_label} · pause at {failure_limit}' if failure_limit else f'{failure_label} · auto-pause off'
    last_timing = f'{_time(latest["started_at"])} · {_duration(_run_seconds(latest, now))} {"elapsed" if running else "duration"}' if latest else ""
    interval_label = f'Every {task["repeat_minutes"]} minutes' if task["interval"] == "custom" else {"once": "Once", "event": "On external event", "hourly": "Every hour", "daily": "Every 24 hours", "weekly": "Every 7 days"}[task["interval"]]
    if task["continue_until_done"]:
        interval_label += " · until goal complete"
    stop_note = f'<p class="agent-help">{_escape(_redact_log_message(task["stop_reason"]))}</p>' if task.get("stop_reason") else ""
    tone = "warning" if attention or running or task["queued"] else "success" if task["enabled"] else ""
    due_label = _next_run(task, now)
    guidance = _guidance(task, latest, running)
    run_note = f'<p class="agent-help">{guidance}</p>' if guidance else ""
    return f'''<li><article class="agent-task{' agent-task-active' if running or task['queued'] else ' agent-task-attention' if attention else ''}" aria-labelledby="task-{task['id']}">
<div class="agent-task-head"><div><h3 id="task-{task['id']}">{_escape(task['title'])}</h3><p class="agent-help"><code>{_escape(task['directory'])}</code></p></div><span class="badge {tone}">{task_status}</span></div>
{('<p class="agent-help">Follow-up in <a href="/agents?context=' + _escape(task['source_task_id']) + '">original task history</a></p>') if task['source_task_id'] else ''}
{('<span class="badge warning">Review follow-up</span>') if proposals else ''}
{('<p class="agent-result-preview">' + _escape(_redact_log_message(latest.get('summary') or latest.get('output') or latest.get('message') or '')[:500]) + '</p>') if latest else ''}
{''.join(_render_follow_up(run, state.agent_tasks, state.csrf_token, source_link=True) for run in proposals)}
{stop_note}{_render_inspection_access(task)}<dl class="agent-task-facts"><div><dt>Schedule</dt><dd>{_escape(interval_label)}</dd></div><div><dt>Next run</dt><dd>{due_label}</dd></div><div><dt>Latest result</dt><dd>{last.capitalize()}<small>{last_timing}</small></dd></div></dl>
<div class="agent-buttons">{controls}</div>{run_note}
<details><summary>Task settings and more actions</summary><p class="agent-help">{'Inspect only' if task['mode'] == 'inspect' else 'Workspace changes'} · command network {"on" if task['network'] else "off"} · {_escape(task['timeout_minutes'])} min cap · {_escape(task['model'] or 'Configured model')} · effort {_escape(task['effort'] or 'default')}</p>
{_render_storage_operation(task.get('storage_operation', 'none'))}
<p class="agent-help">{failure_note} · {_escape(task['persistence'])} · {_escape(task['workspace'])} · {task['attempts']} attempts · {task['tokens_used']} reported tokens</p><div class="agent-buttons">{more}</div><p class="agent-help">Remove deletes the saved task; retained run history stays available. Reset context keeps workspace files and receipts.</p></details></article></li>'''


def render_tasks(state: Any, tasks: list[dict[str, Any]], runs: list[dict[str, Any]],
                 pending_by_task: dict[str, list[dict[str, Any]]], now: float, *, storage_error: bool,
                 selected: str = "all") -> str:
    rows, completed_rows = [], []
    counts = dict.fromkeys(FILTERS["tasks"], 0)
    latest_by_task = {run["task"]["id"]: run for run in runs}
    review = {task["id"] for task in tasks if _task_needs_review(task, runs, pending_by_task)}

    def order(task: dict[str, Any]) -> int:
        if latest_by_task.get(task["id"], {}).get("status") == "running":
            return 0
        if task["queued"]:
            return 1
        return 2 if task["id"] in review else 3

    for task in sorted(tasks, key=order):
        identifier = task["id"]
        latest = latest_by_task.get(identifier)
        attention = identifier in review
        archive = (task["interval"] == "once" and not repeat_seconds(task)
                   and task["attempts"] and not task["keep"] and not task["draft"] and not task["enabled"]
                   and not task["queued"] and not attention
                   and (not latest or run_label(latest) in {"completed", "complete", "cancelled"}))
        groups = {"all"}
        if attention:
            groups.add("review")
        if latest and latest["status"] == "running":
            groups.add("running")
        if task["queued"]:
            groups.add("queued")
        if task["enabled"]:
            groups.add("scheduled")
        elif task["draft"]:
            groups.add("draft")
        elif task.get("auto_paused") or repeat_seconds(task) or task["interval"] == "event":
            groups.add("paused")
        elif task["attempts"] and "running" not in groups and "queued" not in groups:
            groups.add("finished")
        for key in groups:
            counts[key] += 1
        if selected not in groups:
            continue
        target_rows = completed_rows if archive and selected == "all" else rows
        target_rows.append(_render_task(state, task, latest, pending_by_task.get(identifier, []), attention, now))
    schedules = '<ul class="agent-task-list">' + "".join(rows) + '</ul>' if rows else '''<div class="agent-panel agent-start"><p><strong>No prompt tasks yet.</strong><br>Write a prompt, choose a starting template, or use Agent tools for a guided system or data task.</p><a class="refresh-link agent-primary" href="/agents?view=new">New task</a><a class="refresh-link" href="/agents?view=templates">Browse templates</a></div>'''
    if completed_rows and not rows:
        schedules = '<p class="empty">No active or saved routine tasks. Finished one-time tasks are below.</p>'
    if selected != "all" and not rows:
        schedules = '<p class="empty">No tasks match this filter. <a href="/agents?view=tasks">Show all tasks</a></p>'
    if storage_error:
        schedules = '<p class="empty">Saved tasks could not be loaded. Restore access to task storage, then retry to see schedules and results.</p>'
    elif completed_rows:
        schedules += '<details class="agent-completed"><summary>Finished one-time tasks · ' + str(len(completed_rows)) + '</summary><ul class="agent-task-list">' + ''.join(completed_rows) + '</ul></details>'
    if not storage_error and (tasks or selected != "all"):
        schedules = filter_links("tasks", selected, counts) + schedules
    task_count = "Unavailable" if storage_error else f"{len(tasks)} saved · {sum(run['status'] == 'running' for run in runs)} running · {sum(t['enabled'] and bool(repeat_seconds(t)) for t in tasks)} repeating · {sum(t['queued'] for t in tasks)} queued{_other_schedules(tasks)}"
    task_section = f'''<section aria-labelledby="agent-tasks-heading"><div class="section-heading">{render_heading("Prompt tasks", "agents", heading_id="agent-tasks-heading")}<span class="count">{task_count}</span></div>{schedules}</section>'''
    return task_section
