"""Shared formatting and run state for the agent dashboard, tasks and history."""

from __future__ import annotations

import html
from datetime import datetime, timezone
from typing import Any

from lib.agent_tasks import repeat_seconds

FILTERS = {
    "tasks": {"all": "All tasks", "review": "Needs review", "running": "Running", "queued": "Queued",
              "scheduled": "Scheduled", "paused": "Paused", "draft": "Drafts", "finished": "Finished"},
    "history": {"all": "All runs", "running": "Running", "issues": "Failed or blocked",
                "completed": "Completed", "cancelled": "Cancelled"},
}


def filter_links(view: str, selected: str, counts: dict[str, int]) -> str:
    links = []
    for key, label in FILTERS[view].items():
        current = ' aria-current="page"' if key == selected else ''
        query = "" if key == "all" else "&amp;filter=" + key
        links.append(f'<a href="/agents?view={view}{query}"{current}>{label} <span>{counts[key]}</span></a>')
    return f'<nav class="task-filters" aria-label="Filter {view}">' + "".join(links) + '</nav>'


def _escape(value: object) -> str:
    return html.escape(str(value), quote=True)


def _time(value: object) -> str:
    try:
        stamp = datetime.fromtimestamp(float(value), timezone.utc)
        return f'<time data-local-time datetime="{stamp.isoformat()}" title="{stamp:%Y-%m-%d %H:%M:%S UTC}">{stamp:%Y-%m-%d %H:%M UTC}</time>'
    except (ValueError, TypeError, OverflowError, OSError):
        return "—"


def _duration(seconds: float) -> str:
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m" if hours else f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s"


def _run_seconds(run: dict[str, Any], now: float) -> float:
    if run["status"] != "running" and run.get("duration_seconds") is not None:
        return run["duration_seconds"]
    return max(0, (run["finished_at"] if run["finished_at"] is not None else now) - run["started_at"])


def _other_schedules(tasks: list[dict[str, Any]]) -> str:
    once = sum(task["enabled"] and task["interval"] == "once" and not repeat_seconds(task) for task in tasks)
    events = sum(task["enabled"] and task["interval"] == "event" for task in tasks)
    return f" · {once} one-time · {events} event" if once or events else ""


def run_label(run: dict[str, Any]) -> str:
    """Preserve process interruptions and show blocked outcomes even on a nonzero exit."""
    if run["status"] == "completed" or run["status"] == "failed" and run.get("outcome") == "blocked":
        return run.get("outcome") or run["status"]
    return run["status"]


def run_failed(run: dict[str, Any]) -> bool:
    return run_label(run) in {"failed", "blocked", "interrupted"}


def _task_needs_review(task: dict[str, Any], runs: list[dict[str, Any]], pending: dict[str, list[dict[str, Any]]]) -> bool:
    latest = next((run for run in reversed(runs) if run["task"]["id"] == task["id"]), None)
    recovery = task.get("context_recovery") or {}
    return bool(task.get("auto_paused") or pending.get(task["id"]) or recovery.get("status") == "pending"
                or task.get("token_budget") and task.get("usage_uncertain")
                or (run_failed(latest) if latest else task.get("consecutive_failures")))


def running_time(run: dict[str, Any], now: float) -> str:
    task = run["task"]
    elapsed = _run_seconds(run, now)
    remaining = task["timeout_minutes"] * 60 - elapsed
    limit = "runtime limit"
    if task.get("deadline_at") and task["deadline_at"] - now < remaining:
        remaining = task["deadline_at"] - now
        limit = "task deadline"
    if remaining <= 0:
        return f"{_duration(elapsed)} elapsed · {limit} reached · awaiting final status"
    return f"{_duration(elapsed)} elapsed · {_duration(remaining)} remaining at page load · {limit}"


def render_active(tasks: list[dict[str, Any]], runs: list[dict[str, Any]], now: float) -> str:
    active = next((run for run in runs if run["status"] == "running"), None)
    if not active:
        return ""
    identifier = active["task"]["id"]
    task = next((task for task in tasks if task["id"] == identifier), {})
    status = "Cancellation requested" if task.get("cancel_requested") else "Running"
    return f'''<aside class="agent-panel agent-active" role="status" data-active-start="{float(active['started_at'])}"><strong><span data-active-state>{status}</span>: {_escape(active['task']['title'])}</strong>
<p class="agent-help">{running_time(active, now)} · Started {_time(active['started_at'])} · <code>{_escape(active['task']['directory'])}</code></p>
<p class="agent-help" data-active-note>Other work stays queued until this run finishes. Refresh status for the latest report.</p>
<a hidden data-run-report href="/agents?run={active['id']}#run-{active['id']}">Check this run’s result →</a>
<div class="agent-buttons"><a href="/agents?run={active['id']}#run-{active['id']}">Open run</a>
<a href="/agents?view=tasks#task-{identifier}">Task controls</a></div></aside>'''
