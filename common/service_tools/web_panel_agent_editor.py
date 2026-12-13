"""Prepare and render a prompt task for review without submitting work."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

from common.service_tools.web_panel_agent_catalog import (
    _STORAGE_OPERATIONS, _render_inspection_access, _render_storage_operation, _render_templates,
)
from common.service_tools.web_panel_agent_display import _escape
from common.service_tools.web_panel_agent_followups import _render_service_requests
from common.service_tools.web_panel_features import PanelFeatures
from common.service_tools.web_panel_templates import render_heading
from lib.diagnostic_redaction import redact_diagnostic_text as _redact_log_message
from lib.agent_task_context import validate_follow_up
from lib.agent_task_followups import follow_up_requires_review, follow_up_state, prepare_follow_up
from lib.agent_task_policy import task_policy_issues
from lib.agent_tasks import (
    AgentTasks, DEFAULT_FAILURE_LIMIT, DEFAULT_TIMEOUT_MINUTES, EFFORTS, MAX_FAILURE_LIMIT,
    MAX_PROMPT_BYTES, MAX_REPEAT_MINUTES, MAX_TIMEOUT_MINUTES, WEB_SEARCH_MODES,
)


def editor_settings(manager: AgentTasks, query: dict[str, str], tasks: list[dict[str, Any]],
                    runs: list[dict[str, Any]], templates: dict[str, dict[str, Any]], *,
                    submitted: dict[str, Any] | None, prepared: bool) -> tuple[dict[str, Any], str, str]:
    """Resolve the source first so submitted corrections take precedence."""
    error = ""
    defaults: dict[str, Any] = {"title": "", "prompt": "", "directory": manager.home,
                               "mode": "inspect", "interval": "once", "model": "", "network": False, "id": "",
                               "storage_operation": "none",
                               "effort": "", "timeout_minutes": DEFAULT_TIMEOUT_MINUTES,
                               "web_search": "disabled", "session_history": False, "custom_model": "", "temporary_files": False,
                               "failure_limit": DEFAULT_FAILURE_LIMIT, "repeat_minutes": 60,
                               "persistence": "fresh", "workspace": "existing", "continue_until_done": False,
                               "completion_criteria": "", "continuation_minutes": 5, "max_runs": 0,
                               "deadline_at": 0, "start_at": 0, "token_budget": 0, "daily_limit": 0,
                               "backoff_minutes": 0, "history_limit": 100}
    defaults.update(writable_directories=[], operator_requirements=[], service_restarts=[],
                    source_task_id="", source_run_id="", keep=False)
    source_note = ""
    if "template" in query:
        template = templates.get(query["template"])
        if template is None:
            error = "This template is unavailable: its required feature or software was not detected. Choose another template or write a custom prompt."
        else:
            defaults.update(template)
            if "maintenance" in query:
                from common.service_tools.web_panel_maintenance import prepare_gateway_finding

                try:
                    defaults["prompt"] = prepare_gateway_finding(defaults["prompt"], query["maintenance"])
                    source_note = "Prepared from a recorded maintenance finding. Review its owner, route, evidence and current use before submitting. No task has been saved or queued."
                except (OSError, ValueError, RuntimeError) as exc:
                    defaults["prompt"] = ""
                    error = f"Maintenance finding unavailable: {exc}"
    if "edit" in query:
        task = next((task for task in tasks if task["id"] == query["edit"]), None)
        if task is None:
            error = "Prompt task was not found"
        else:
            defaults.update(task)
    if "copy" in query or "reuse" in query:
        if "copy" in query:
            source = next((task for task in tasks if task["id"] == query["copy"]), None)
            source_note = "Copied saved task settings. Choose a name and directory, then save a draft, run, or schedule the new task."
        else:
            source = next((run["task"] for run in runs if run["id"] == query["reuse"]), None)
            source_note = "Reusing the prompt and execution settings recorded for this run. Repetition defaults to Once; review the settings before submitting."
        if source is None:
            error = "The source task or run is no longer available"
            source_note = ""
        else:
            defaults.update(source)
            defaults["id"] = ""
            defaults["source_task_id"] = defaults["source_run_id"] = ""
            if "reuse" in query:
                defaults["interval"] = "once"
                defaults["continue_until_done"] = False
                defaults["start_at"] = 0
    if "follow-up" in query:
        try:
            identifier, run_id = query["follow-up"].split(".")
            receipt = manager.contexts.receipt(identifier, run_id)
            proposal = validate_follow_up(receipt.get("follow_up"))
            if proposal is None:
                raise ValueError("This run did not request a follow-up")
            defaults.update(prepare_follow_up(manager, identifier, run_id, review=True))
            defaults["id"] = ""
            source_note = ("Requested by a previous run: " + _redact_log_message(proposal["reason"])
                           + " Review the evidence, actions, directory, and requested access before submitting. "
                           "No task has been saved or queued. Privileged actions still require the configured Admin approval workflow.")
            if follow_up_requires_review(proposal):
                source_note += (" This older proposal did not record all access prerequisites. "
                                "Check its write targets and operator prerequisites below before approving. "
                                "Any service action still needs separate authorization.")
        except (OSError, ValueError, RuntimeError) as exc:
            error = f"Follow-up request unavailable: {exc}"
    if submitted:
        defaults.update(submitted)
    if prepared:
        source_note = "Prepared from Agent tools. No task has been saved or queued. Review the prompt, model, runtime, permissions, and repetition before submitting."
    return defaults, source_note, error


def _options(selected: str, choices: Iterable[tuple[str, str]]) -> str:
    return "".join(
        f'<option value="{_escape(key)}"{" selected" if key == selected else ""}>{_escape(label)}</option>'
        for key, label in choices
    )


def _date_field(value: str | float) -> str:
    if isinstance(value, str):
        return value  # Preserve a submitted value for correction.
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z") if value else ""


def _submit_buttons(*, editing: bool, follow_up: bool, approve_label: str,
                    disabled: str, save_disabled: str) -> str:
    if editing:
        return f'<button name="submit" value="save"{save_disabled}>Save changes</button>'
    label = approve_label if follow_up else "Start task"
    controls = f'<button name="submit" value="run"{disabled}>{label}</button>'
    if not follow_up:
        controls += f'<button class="agent-secondary" name="submit" value="schedule"{disabled}>Create schedule</button>'
    return controls + f'<button class="agent-secondary" name="submit" value="draft"{save_disabled}>Save draft</button>'


def render_editor(state: Any, features: PanelFeatures, defaults: dict[str, Any], source_note: str,
                  templates: dict[str, dict[str, Any]], models_cache: list[dict[str, Any]], *,
                  selected: str, prepared: bool, submitted: bool, ready: bool, codex_installed: bool) -> str:
    manager = state.agent_tasks
    editing = bool(defaults["id"])
    alert = ""
    policy_issues = task_policy_issues(defaults)
    if policy_issues:
        notices = "".join(f"<li>{_escape(issue)}</li>" for issue in policy_issues)
        alert += ('<aside class="status failed" role="alert"><strong>Execution policy conflict</strong>'
                  f'<ul>{notices}</ul><p>These settings cannot launch under the local policy. '
                  'Adjust the task settings or save a draft for review. The runner preserves administrator restrictions.</p></aside>')
    disabled = " disabled" if not ready or not codex_installed and defaults["storage_operation"] in {"none", "review"} else ""
    save_disabled = " disabled" if not ready else ""
    service_approval = ""
    approve_label = "Approve once"
    if defaults["source_task_id"] and defaults["service_restarts"] and not editing:
        try:
            decision = follow_up_state(manager, defaults["source_task_id"], defaults["source_run_id"])
        except (OSError, ValueError, RuntimeError):
            decision = {"requests": {}}
        service_approval = _render_service_requests(decision)
        if decision["requests"]:
            approve_label = "Check approval and launch"
            service_approval += '<p class="agent-help">Submitted service units cannot be removed here. Block the source proposal to cancel unclaimed requests before preparing a revised task.</p>'
        else:
            approve_label = "Check restarts and launch if approved"
        service_approval += ('<p class="agent-help">Request approval for each restart first. Open each service link '
            'to review the exact action. Return here and select Check approval and launch after all restarts succeed. '
            'This page checks approval only when you submit.</p>'
            '<button class="agent-secondary" name="submit" value="privilege"' + save_disabled
            + '>Request or refresh service approval</button>')
    buttons = _submit_buttons(editing=editing, follow_up=bool(defaults["source_task_id"]), approve_label=approve_label,
                              disabled=disabled, save_disabled=save_disabled)
    if editing:
        submit_help = "Saving changes preserves the current schedule and pause state."
    elif defaults["source_task_id"]:
        submit_help = "Launching authorizes one attempt. Save draft keeps the task inactive."
        if defaults["service_restarts"]:
            submit_help += " Both actions require the listed restarts to succeed first."
    else:
        submit_help = ("Start task runs now and activates the selected repetition, event trigger, or goal continuation. "
                       "Create schedule uses the first-run time or waits one interval. Save draft stays inactive.")
    options = _options(defaults["interval"], (
        ("once", "Once"), ("event", "On external event"), ("hourly", "Every hour"),
        ("daily", "Every 24 hours"), ("weekly", "Every 7 days"), ("custom", "Custom interval")))
    modes = _options(defaults["mode"], (("inspect", "Inspect only"), ("workspace", "Workspace changes")))
    storage_options = _options(defaults["storage_operation"],
                               ((key, label) for key, (label, _) in _STORAGE_OPERATIONS.items()))
    models = [("", "Configured default")] + [(model["slug"], model["name"]) for model in models_cache]
    if defaults["model"] and defaults["model"] not in {key for key, _ in models}:
        models.append((defaults["model"], "Custom · " + str(defaults["model"])))
    model_options = _options(defaults["model"], models)
    effort_labels = {"xhigh": "Extra high (xhigh)", "max": "Maximum (max)"}
    effort_options = _options(defaults["effort"], [("", "Configured default")] + [
        (level, effort_labels.get(level, level.capitalize())) for level in EFFORTS])
    search_options = _options(defaults["web_search"], zip(WEB_SEARCH_MODES, ("Disabled", "Cached results", "Live web search")))
    context_options = _options(defaults["persistence"], (
        ("fresh", "Fresh conversation each run"), ("checkpoint", "Carry forward a checkpoint"),
        ("conversation", "Resume the same conversation")))
    workspace_options = _options(defaults["workspace"], ((key, label) for key, label in (
        ("existing", "Use the selected directory"), ("directory", "Persistent task directory"),
        ("worktree", "Persistent Git worktree"), ("run-directory", "Empty directory for each run"))
        if key != "worktree" or "git" in features.tools))
    deadline = _date_field(defaults["deadline_at"])
    start = _date_field(defaults["start_at"])
    context_label = {"fresh": "Fresh conversation", "checkpoint": "Checkpoint", "conversation": "Same conversation"}.get(defaults["persistence"], defaults["persistence"])
    workspace_label = {"existing": "Selected directory", "directory": "Task directory", "worktree": "Git worktree", "run-directory": "New run directory"}.get(defaults["workspace"], defaults["workspace"])
    composer = f'''<div class="agent-panel">{render_heading("Edit prompt task" if editing else "Review prepared task" if prepared else "New prompt task", "agents")}
{f'<p class="agent-help">{_escape(source_note)}</p>' if source_note else ''}
{_render_inspection_access(defaults)}<form class="agent-form" method="post" action="/actions/agent-task/save">
<input type="hidden" name="csrf" value="{_escape(state.csrf_token)}"><input type="hidden" name="id" value="{_escape(defaults['id'])}">
{('<input type="hidden" name="source_task_id" value="' + _escape(defaults['source_task_id']) + '"><input type="hidden" name="source_run_id" value="' + _escape(defaults['source_run_id']) + '">') if defaults['source_task_id'] and not editing else ''}
<div class="agent-fields"><label>Task name<input name="title" value="{_escape(defaults['title'])}" maxlength="120" required placeholder="Weekly host review"></label>
<label>Working directory<input name="directory" value="{_escape(defaults['directory'])}" required placeholder="~/repos/project"></label></div>
<label>Prompt<textarea name="prompt" id="task-prompt" maxlength="{MAX_PROMPT_BYTES}" required placeholder="Describe the task and what a successful result should include.">{_escape(defaults['prompt'])}</textarea></label>
<fieldset><legend>Access and permissions</legend>
<label>Host storage operation<select name="storage_operation">{storage_options}</select></label>
{_render_storage_operation(defaults['storage_operation'], approval=bool(defaults['source_task_id']) and not editing)}
<details><summary>Storage targets and policy</summary>{''.join(_render_storage_operation(key) for key in _STORAGE_OPERATIONS if key != 'none')}</details>
<label>Execution mode<select name="mode">{modes}</select></label>
<label class="agent-check"><input type="checkbox" name="network" value="1"{" checked" if defaults['network'] else ""}><span>Allow command network access for workspace changes, including downloading dependencies.</span></label>
<label class="agent-check"><input type="checkbox" name="temporary_files" value="1"{" checked" if defaults['temporary_files'] else ""}><span>Allow temporary file writes for workspace changes (/tmp and TMPDIR). Needed by many test and package tools.</span></label>
<details{' open' if defaults['writable_directories'] or defaults['operator_requirements'] or defaults['source_task_id'] else ''}><summary>Additional write access and prerequisites</summary>
<label>Additional writable directories<textarea name="writable_directories" rows="2" placeholder="/home/agent/.nvm">{_escape(chr(10).join(defaults['writable_directories']))}</textarea></label>
<p class="agent-help">One existing account-owned directory per line. These grants accompany the execution directory; a private task directory does not grant writes to the source directory. Credential and task-control stores cannot be added.</p>
<label>Operator prerequisites<textarea name="operator_requirements" rows="2" placeholder="Actions needed before this task can run">{_escape(chr(10).join(defaults['operator_requirements']))}</textarea></label>
<p class="agent-help">{('Launching' if defaults['service_restarts'] else 'Approve once') + ' confirms that the prerequisites listed here are satisfied and authorizes this task. Complete any outside preparation first; you do not need to remove resolved lines. Save draft keeps them unresolved. Service approvals remain separate.' if defaults['source_task_id'] and not editing else 'One prerequisite per line. Complete these outside the unattended task, then remove resolved lines. Tasks with unresolved prerequisites cannot launch.'}</p>
{('<label>Service restart prerequisites<textarea name="service_restarts" rows="2">' + _escape(chr(10).join(defaults['service_restarts'])) + '</textarea></label><p class="agent-help">These actions execute before the agent starts, including before saving a draft. If a repair must happen first, remove its restart here and edit the prompt to perform only that preparation and propose a separate restart verification afterward.</p>' + service_approval) if defaults['source_task_id'] and not editing else ''}
</details>
<p class="agent-help">Inspection uses Codex's read-only sandbox and can block local service sockets and endpoint probes. Workspace changes may edit the execution directory inside this account's home, plus temporary directories when allowed. Host service reviews use command network access and a private run directory; their prompts prohibit host changes. Provider requests still use the network in either mode. Configured hooks and MCP integrations retain their own permissions.</p></fieldset>
<div class="agent-fields"><label>Maximum runtime (minutes)<input type="number" name="timeout_minutes" min="1" max="{MAX_TIMEOUT_MINUTES}" step="1" value="{_escape(defaults['timeout_minutes'])}" required></label><label>Repeat<select name="interval">{options}</select></label></div>
<p class="agent-help">1 minute to 7 days, including time spent waiting. A duration cap is not an exact spending limit.</p>
<details{' open' if submitted or defaults['model'] or defaults['effort'] or defaults['custom_model'] or defaults['web_search'] != 'disabled' else ''}><summary>Model and web search <small>· {_escape(defaults['custom_model'] or defaults['model'] or 'Configured model')} · effort {_escape(defaults['effort'] or 'default')} · search {_escape(defaults['web_search'])}</small></summary>
<div class="agent-fields"><label>Model<select name="model">{model_options}</select></label><label>Reasoning effort<select name="effort">{effort_options}</select></label></div>
<p class="agent-help">Model choices use Codex's local cache; availability and effort support depend on your account and model.</p>
<label>Custom model ID <span class="agent-help">(overrides the model selector when entered)</span><input name="custom_model" maxlength="100" value="{_escape(defaults['custom_model'])}" placeholder="Provider model ID"></label>
<label>Web search<select name="web_search">{search_options}</select></label>
<p class="agent-help">Controls Codex's web-search tool separately from shell-command network access.</p></details>
<details{' open' if submitted or defaults['persistence'] != 'fresh' or defaults['workspace'] != 'existing' or defaults['session_history'] else ''}><summary>Context and workspace <small>· {_escape(context_label)} · {_escape(workspace_label)}</small></summary>
<div class="agent-fields"><label>Context persistence<select name="persistence">{context_options}</select></label><label>Workspace<select name="workspace">{workspace_options}</select></label></div>
<p class="agent-help">Checkpoints carry findings and next steps into a new conversation. Conversation persistence resumes the same Codex session. Managed workspaces require Workspace changes; a worktree starts from the source repository's committed HEAD and keeps this task's unfinished changes. Task directories start empty. Context and run evidence are stored separately.</p>
<label class="agent-check"><input type="checkbox" name="session_history" value="1"{" checked" if defaults['session_history'] else ""}><span>Keep fresh Codex session history on this account. Conversation persistence always keeps its session. Run evidence is retained either way.</span></label></details>
<details{' open' if submitted or defaults['interval'] != 'once' or start or defaults['failure_limit'] != DEFAULT_FAILURE_LIMIT else ''}><summary>Scheduling options <small>· start time, custom interval and failure policy</small></summary>
<label>First run with timezone<input name="start_at" value="{_escape(start)}" placeholder="2026-11-01T09:00:00-06:00"></label>
<p class="agent-help">Optional start time for Create schedule. Once runs once at this time; repeating tasks use it to start their cadence. An overdue start produces one catch-up run. Start task starts immediately and consumes a one-time schedule. Event tasks wait for notifications and leave this blank.</p>
<label>Custom repeat interval (minutes)<input type="number" name="repeat_minutes" min="1" max="{MAX_REPEAT_MINUTES}" step="1" value="{_escape(defaults['repeat_minutes'] or 60)}" required></label>
<p class="agent-help">Applies when Repeat is Custom interval. 1 minute to 30 days; for example, 360 for every 6 hours or 20160 for every 2 weeks. Intervals missed during a run are skipped.</p>
<label>Pause schedule after failures<input type="number" name="failure_limit" min="0" max="{MAX_FAILURE_LIMIT}" step="1" value="{_escape(defaults['failure_limit'])}" required></label>
<p class="agent-help">Default 3 consecutive failed, blocked, or interrupted runs; 0 keeps repeating. Progress, verified completion, or Resume resets the count. Cancellation does not count as failure.</p></details>
<details{' open' if submitted or defaults['continue_until_done'] or defaults['history_limit'] != 100 or any(defaults[key] for key in ('max_runs', 'deadline_at', 'token_budget', 'daily_limit', 'backoff_minutes')) else ''}><summary>Goal and usage limits</summary>
<label class="agent-check"><input type="checkbox" name="continue_until_done" value="1"{' checked' if defaults['continue_until_done'] else ''}><span>Continue until the completion criteria are met, then stop this task.</span></label>
<label>Completion criteria<textarea name="completion_criteria" maxlength="{MAX_PROMPT_BYTES}" placeholder="What evidence proves this goal is done?">{_escape(defaults['completion_criteria'])}</textarea></label>
<div class="agent-fields"><label>Goal continuation interval (minutes)<input type="number" name="continuation_minutes" min="1" max="{MAX_REPEAT_MINUTES}" value="{_escape(defaults['continuation_minutes'])}" required></label><label>Maximum run attempts<input type="number" name="max_runs" min="0" max="1000000" value="{_escape(defaults['max_runs'])}" required></label></div>
<label>Deadline with timezone<input name="deadline_at" value="{_escape(deadline)}" placeholder="2026-11-01T18:00:00Z"></label>
<div class="agent-fields"><label>Token budget<input type="number" name="token_budget" min="0" max="1000000000000" value="{_escape(defaults['token_budget'])}" required></label><label>Run attempts per UTC day<input type="number" name="daily_limit" min="0" max="1000" value="{_escape(defaults['daily_limit'])}" required></label></div>
<div class="agent-fields"><label>Minimum failure backoff (minutes)<input type="number" name="backoff_minutes" min="0" max="{MAX_REPEAT_MINUTES}" value="{_escape(defaults['backoff_minutes'])}" required></label><label>Retained evidence runs<input type="number" name="history_limit" min="1" max="1000" value="{_escape(defaults['history_limit'])}" required></label></div>
<p class="agent-help">A goal needs completion criteria and at least one total limit: attempts, deadline, or tokens. A Once goal uses its continuation interval; other goals use their repeat cadence. Zero disables an individual usage limit. Token usage is checked after a run and can exceed the budget during that run; runtime and deadline caps stop active processes. Attempts include failed and interrupted runs. Retention applies to generated receipts and logs, preserving workspace files.</p></details>
<label class="agent-check"><input type="checkbox" name="keep" value="1"{' checked' if defaults['keep'] else ''}><span>Keep this one-time task in saved tasks after it finishes.</span></label>
<div class="agent-buttons">{buttons}
<a href="/agents?view=tasks">Back to tasks</a></div>
<p class="agent-help">Runs execute as {_escape(state.manifest['username'])}. {submit_help}</p></form></div>'''
    template_links = _render_templates(selected, templates)
    helper = f'''<aside class="agent-panel agent-helper">
<div class="agent-buttons"><a href="#task-prompt">Write a prompt</a>
<a href="/agent-tools">Guided system and data tasks →</a></div>
<details><summary>Start from a template</summary><p class="agent-help">Selecting a template replaces this form. Review its prompt, directory, permissions, and repetition before submitting.</p>{template_links}</details></aside>'''
    if editing or defaults["source_task_id"]:
        helper = ""
    return alert + f'<div class="agent-columns">{helper}{composer}</div>'
