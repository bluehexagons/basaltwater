"""Run reports, saved task context and retained evidence for the Agents page."""

from __future__ import annotations

import json
from typing import Any

from common.service_tools.web_panel_agent_catalog import _render_inspection_access, _render_storage_operation
from common.service_tools.web_panel_agent_display import (
    FILTERS, _duration, _escape, _run_seconds, _time, filter_links, run_failed, run_label, running_time,
)
from common.service_tools.web_panel_agent_followups import _follow_up_status, _render_follow_up
from common.service_tools.web_panel_templates import render_heading
from lib.diagnostic_redaction import redact_diagnostic_text as _redact_log_message
from lib.agent_tasks import AgentTasks


def _render_task_context(manager: AgentTasks, identifier: str) -> str:
    try:
        context = manager.context_snapshot(identifier)
        history = manager.contexts.history(identifier)
    except (OSError, ValueError, RuntimeError):
        return '<aside class="status failed" role="alert">Task context is unavailable. Inspect its private storage and saved task ID.</aside>'
    workspace = context.get("workspace") or {}
    receipts = "".join(f'<li>{_time(run["started_at"])} · {_escape(run.get("outcome") or run["status"])} · {_escape(_redact_log_message(run.get("message", "")))} · <a href="/agents?receipt={identifier}.{_escape(run["id"])}">Inspect receipt</a><br><code>{_escape(run.get("log_path") or "No provider log")}</code></li>' for run in history)
    return f'''<section class="agent-panel" aria-label="Task context"><h2>Task context and evidence</h2>
<p class="agent-help">Task <code>{_escape(identifier)}</code> · {_escape(context['directory'])}</p>
<p>Conversation: <code>{_escape(context.get('session_id') or 'No saved conversation')}</code></p>
<p>Managed workspace: <code>{_escape(workspace.get('path') or 'Not selected')}</code></p>
{'<p class="agent-help">A persistence change will reset this context when its next run starts.</p>' if context.get('reset_pending') else ''}
<h3>Saved checkpoint</h3><pre>{_escape(_redact_log_message(context['checkpoint'])) if context['checkpoint'] else 'No checkpoint saved yet.'}</pre>
<h3>Retained evidence</h3><ol>{receipts}</ol><p class="agent-help">Resetting context keeps workspaces and receipts. Native T3 thread binding awaits stable-release qualification.</p></section>'''


def _render_receipt(manager: AgentTasks, reference: str, csrf: str = "") -> str:
    try:
        identifier, run_id = reference.split(".")
        run = manager.contexts.receipt(identifier, run_id)
    except (OSError, ValueError, RuntimeError):
        return '<aside class="status failed" role="alert">This retained run receipt is unavailable. Check its task and run IDs and evidence retention.</aside>'
    def display(value: object) -> str:
        return _escape(_redact_log_message(str(value)))
    return f'''<section class="agent-panel" aria-label="Run receipt"><h2>Retained run receipt</h2>
<p>Task <code>{_escape(identifier)}</code> · Run <code>{_escape(run_id)}</code></p>
<p>{display(run['task'].get('title', 'Task'))} · Process {display(run.get('status', 'unknown'))} · Outcome {display(run.get('outcome', 'not reported'))}</p>
<h3>Verification evidence</h3><pre>{display(json.dumps(run.get('evidence', []), ensure_ascii=False, indent=2))}</pre>
<h3>Checkpoint from this run</h3><pre>{display(run.get('checkpoint', ''))}</pre>
<h3>Output</h3><pre>{display(run.get('output', ''))}</pre>
{_render_inspection_access(run['task'], blocked=run.get('outcome') == 'blocked')}
{_render_follow_up(run, manager, csrf)}
<details><summary>Original task settings</summary><pre>{display(json.dumps(run['task'], ensure_ascii=False, indent=2))}</pre></details>
<p class="agent-help">Historical evidence does not change task permissions or reactivate removed work.</p></section>'''


def _render_run(manager: AgentTasks, run: dict[str, Any], csrf: str, now: float, *,
                selected: bool, saved: bool) -> str:
    outcome_label = run_label(run)
    tone = "error" if run_failed(run) else "success" if outcome_label in {"complete", "completed"} else "warning"
    identifier = run["task"]["id"]
    status = _follow_up_status(manager, run) if run.get("follow_up") else None
    pending = status and status["status"] == "pending"
    if run["status"] == "running":
        timing = running_time(run, now)
        outcome = "Awaiting report"
    else:
        timing = f'{_duration(_run_seconds(run, now))} duration'
        if run.get("exit_code") is not None:
            timing += f' · exit code {_escape(run["exit_code"])}'
        timing += f' · Finished {_time(run["finished_at"])}'
        outcome = run.get("outcome") or "Not reported by this older run"
    links = ""
    if saved:
        links += f'<a href="/agents?view=tasks#task-{identifier}">Task controls</a>'
    if run["status"] != "running":
        links += f'<a href="/agents?receipt={identifier}.{run["id"]}">Inspect receipt</a>'
    links += f'<a class="refresh-link" href="/agents?reuse={run["id"]}">Reuse run settings</a>'
    return f'''<details id="run-{run['id']}" class="agent-panel agent-run"{' open' if selected else ''}><summary><span class="event-head"><strong>{_escape(run['task']['title'])}</strong><span><span class="badge {tone}">{_escape(outcome_label)}</span>{'<span class="badge warning">Follow-up requested</span>' if pending else ''}</span></span><span class="agent-help">{_time(run['started_at'])} · {_escape(run['task']['directory'])}</span><span class="agent-result-preview">{_escape(_redact_log_message(run.get('summary') or run.get('output') or run.get('message') or '')[:350])}</span></summary>
<p>{_escape(_redact_log_message(run['message']))}</p><p class="agent-help">{timing}</p>
<h3>Report</h3><pre>{_escape(_redact_log_message(run['output'])) if run['output'] else 'Output will appear when the run finishes.' if run['status'] == 'running' else 'No output recorded.'}</pre>
{_render_storage_operation(run['task'].get('storage_operation', 'none'))}
<details><summary>Execution settings</summary><p class="agent-help">{_escape(run['task']['mode'])} · model {_escape(run['task']['model'] or 'configured default')} · effort {_escape(run['task']['effort'] or 'default')} · {_escape(run['task']['timeout_minutes'])} min cap · command network {'on' if run['task']['network'] else 'off'} · temporary writes {'on' if run['task']['temporary_files'] else 'off'} · web search {_escape(run['task']['web_search'])} · Codex history {'kept' if run['task']['session_history'] or run['task']['persistence'] == 'conversation' else 'ephemeral'}</p></details>
<p class="agent-help">Process: {_escape(run['status'])} · Task outcome: {_escape(outcome)} · context {_escape(run['task']['persistence'])} · workspace {_escape(run.get('execution_directory') or run['task']['directory'])}</p>
<div class="agent-buttons">{links}</div>
{_render_inspection_access(run['task'], blocked=run.get('outcome') == 'blocked')}
{_render_follow_up(run, manager, csrf, status=status)}
{('<p class="agent-help">Environment feedback: ' + _escape(_redact_log_message(run['environment_feedback'])) + ' · <a href="/agent-inbox">Operator inbox</a></p>') if run.get('environment_feedback') else ''}
<details><summary>Prompt used for this run</summary><pre>{_escape(run['task']['prompt'])}</pre></details></details>'''


def render_history(state: Any, query: dict[str, str], tasks: list[dict[str, Any]],
                   runs: list[dict[str, Any]], now: float, *, storage_error: bool) -> str:
    manager = state.agent_tasks
    context_html = _render_task_context(manager, query["context"]) if "context" in query else ""
    if "receipt" in query:
        context_html += _render_receipt(manager, query["receipt"], state.csrf_token)
    saved_ids = {task["id"] for task in tasks}
    selected = query.get("filter", "all")
    counts = dict.fromkeys(FILTERS["history"], 0)
    counts["all"] = len(runs)
    history = []
    for run in reversed(runs):
        outcome = run_label(run)
        group = "issues" if run_failed(run) else "completed" if outcome == "complete" else outcome
        counts[group] += 1
        if selected in {"all", group}:
            history.append(_render_run(manager, run, state.csrf_token, now, selected=query.get("run") == run["id"],
                                       saved=run["task"]["id"] in saved_ids))
    history_count = "Unavailable" if storage_error else f"Latest {len(runs)} runs · {_duration(sum(_run_seconds(run, now) for run in runs if run['status'] != 'running'))} recorded runtime"
    history_empty = "Run history could not be loaded. Retry after restoring task storage." if storage_error else "No prompt runs have been recorded. Run a task to see its report here."
    filters = ""
    if not storage_error and (runs or selected != "all"):
        filters = filter_links("history", selected, counts)
        history_empty = 'No runs match this filter. <a href="/agents?view=history">Show all runs</a>'
    return context_html + f'''<section aria-labelledby="agent-history-heading"><div class="section-heading">{render_heading("Run history", "jobs", heading_id="agent-history-heading")}<span class="count">{history_count}</span></div>{filters}<div class="agent-history">{''.join(history) or '<p class="empty">' + history_empty + '</p>'}</div></section>'''
