"""View routing and shared page state for the authenticated Agents panel."""

from __future__ import annotations

import time
import urllib.parse
from typing import Any

from common.service_tools.web_panel_agent_catalog import (
    PROMPT_TEMPLATES, _render_inspection_access as _render_inspection_access, _render_templates,
)
from common.service_tools.web_panel_agent_dashboard import render_agent_activity as render_agent_activity, render_dashboard
from common.service_tools.web_panel_agent_diagnostics import AgentDiagnostics as AgentDiagnostics, _render_diagnostics
from common.service_tools.web_panel_agent_display import FILTERS, _escape, _task_needs_review as _task_needs_review, render_active
from common.service_tools.web_panel_agent_editor import editor_settings, render_editor
from common.service_tools.web_panel_agent_followups import _render_follow_up as _render_follow_up, pending_follow_ups
from common.service_tools.web_panel_agent_history import render_history
from common.service_tools.web_panel_agent_hub import agent_document
from common.service_tools.web_panel_agent_tasks import render_tasks
from common.service_tools.web_panel_features import PanelFeatures
from common.service_tools.web_panel_t3 import render_workspace
from lib.agent.cli import _tool_path
from lib.agent.task_api import worker_status
from lib.agent.task_policy import task_policy_issues
from lib.agent.task_templates import HOST_REVIEW_SETTINGS as HOST_REVIEW_SETTINGS
from lib.agent.tasks import AgentTasks, codex_models


_STYLE = """
.agent-columns { display: grid; gap: 16px; max-width: 960px; margin: 18px 0; }
.agent-panel { padding: 18px; border: 1px solid var(--line); border-radius: 12px; background: var(--panel); }
.agent-panel h2 { margin-bottom: 12px; }
.agent-form { display: grid; gap: 12px; }
.agent-form label { display: block; font-size: .85rem; font-weight: 650; }
.agent-form input:not([type=checkbox]), .agent-form textarea { display: block; width: 100%; min-height: 44px;
  margin-top: 5px; padding: 9px 10px; background: var(--bg); color: var(--text); border: 1px solid var(--line); border-radius: 8px; font: inherit; }
.agent-form textarea { resize: vertical; min-height: 160px; font-size: .85rem; }
.agent-form textarea[rows="2"] { min-height: 80px; }
.agent-form input:not([type=checkbox]), .agent-form textarea, .agent-form select { font-weight: 400; }
.agent-form textarea:focus-visible { outline: 3px solid var(--accent); outline-offset: 2px; }
.agent-form select { background: var(--bg); width: 100%; }
.agent-form details[open] { display: grid; gap: 12px; }
.agent-form fieldset { min-width: 0; margin: 0; padding: 16px; border: 1px solid var(--line); border-radius: 10px; display: grid; gap: 12px; }
.agent-form legend { font-weight: 700; padding: 0 6px; }
.agent-form > details { border-top: 1px solid var(--accent-soft); padding-top: 4px; margin: 0; }
.agent-form > details > summary { width: 100%; font-weight: 650; }
.agent-form > details > summary small { font-weight: 400; color: var(--muted); }
.agent-fields { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
.agent-check { display: flex !important; gap: 9px; align-items: start; font-weight: 400 !important; }
.agent-check input { margin-top: 4px; width: 18px; height: 18px; flex: none; accent-color: var(--accent); }
.agent-help { color: var(--muted); font-size: .78rem; margin: 0; }
.agent-panel > .agent-help + .agent-help { margin-top: 10px; }
.agent-panel > .agent-help { margin-bottom: 12px; }
.agent-buttons { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.agent-buttons form { margin: 0; }
.agent-buttons button { max-width: 100%; min-height: 44px; font-size: .8rem; white-space: normal; }
.agent-buttons button:disabled { cursor: not-allowed; }
.agent-buttons a { color: var(--accent); min-height: 44px; display: inline-flex; align-items: center; }
.agent-secondary { background: var(--accent-soft); color: var(--accent); }
.agent-primary { background: var(--accent); color: var(--panel) !important; text-decoration: none; }
.agent-primary:hover, header .agent-primary:hover { background: var(--text); }
.agent-task-list { display: grid; gap: 12px; list-style: none; padding: 0; margin: 12px 0; }
.agent-task { padding: 18px 20px; border: 1px solid var(--line); border-left: 4px solid var(--workspace); border-radius: 10px; background: var(--panel); }
.agent-task-head { display: flex; align-items: start; justify-content: space-between; gap: 16px; }
.agent-task h3 { font-size: 1rem; margin: 0; }
.agent-task p { margin: 6px 0; }
.agent-task small { display: block; color: var(--muted); margin-top: 4px; }
.agent-task-facts { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; margin: 16px 0; font-size: .85rem; }
.agent-task-facts dt { color: var(--muted); margin-bottom: 4px; }
.agent-task-facts dd { margin: 0; }
.agent-task > details { border-top: 1px solid var(--accent-soft); }
.agent-task > details > summary { font-size: .85rem; }
.agent-task-attention { border-left-color: var(--warning); }
.agent-task-active { border-left-color: var(--accent); }
.task-filters { display:flex; flex-wrap:wrap; gap:4px 8px; margin:8px 0 16px; }
.task-filters a { display:inline-flex; max-width:100%; min-height:44px; align-items:center; gap:8px;
  padding:6px 10px; border-radius:7px; font-size:.85rem; text-decoration:none; color:var(--text); }
.task-filters a:hover,.task-filters a[aria-current] { background:var(--workspace-soft); color:var(--workspace); }
.task-filters a[aria-current] { font-weight:700; box-shadow:inset 0 -3px currentColor; }
.task-filters span { font-variant-numeric:tabular-nums; color:var(--muted); }
.agent-follow-up .agent-buttons form:has([value=follow-up-block]) { margin-inline-start:auto; }
.agent-follow-up button[value=follow-up-block] { color:var(--bad); background:var(--panel); border:1px solid currentColor; }
.agent-follow-up ol { padding-inline-start:1.5em; }
.agent-follow-up h3 { margin-top:0; }
.agent-helper { padding: 12px 18px; }
.agent-helper > details { margin: 0; }
.agent-helper > details > summary { padding: 0; display: list-item; }
.agent-template { display: block; padding: 12px 0; border-top: 1px solid var(--accent-soft); text-decoration: none; color: var(--accent); }
.agent-template span { display: block; color: var(--muted); font-size: .8rem; margin-top: 4px; }
.agent-template small { display: block; color: var(--muted); font-size: .75rem; margin-top: 5px; }
.agent-template[aria-current=true] strong { text-decoration: underline; text-underline-offset: 3px; }
.agent-template-group { margin-top: 12px; }
.agent-template-group[open] { padding: 0 16px 8px; border: 1px solid var(--line); border-radius: 10px; }
.agent-template-group > summary { width: 100%; font-weight: 700; }
.agent-runtime { margin: 14px 0 0; display: grid; gap: 8px; }
.agent-runtime div { display: flex; justify-content: space-between; gap: 12px; }
.agent-runtime dt { color: var(--muted); }
.agent-runtime dd { margin: 0; text-align: right; }
.readiness-grid { grid-template-columns:repeat(auto-fit,minmax(min(100%,18rem),1fr)); margin:12px 0; }
.readiness-grid .agent-panel { min-width:0; border-color:var(--divider); overflow-wrap:anywhere; }
.readiness-grid .badge { margin-left:auto; }
.readiness-grid .agent-help { margin:8px 0; }
.readiness-grid .agent-buttons { column-gap:18px; }
@media(max-width:36rem) {
  .agent-runtime div { flex-direction:column; gap:2px; }
  .agent-runtime dd { text-align:left; }
  .readiness-grid .badge { margin-left:0; }
}
.agent-run summary { width: 100%; }
.agent-run .event-head { align-items: center; }
.agent-run p { margin: 4px 0; }
.agent-result-preview { display: block; color: var(--text); font-size: .85rem; line-height: 1.5; margin-top: 10px; overflow-wrap: anywhere; }
.agent-follow-up { border-left: 4px solid var(--warning); margin: 14px 0; }
.agent-completed { margin-top: 20px; }
.agent-summary { margin: 18px 0; }
.agent-history { display: grid; gap: 10px; }
.agent-history .agent-run { margin: 0; }
.agent-active { margin-bottom: 18px; border-left: 3px solid var(--accent); }
.agent-active p { margin: 6px 0; }
.agent-run:target { border-color: var(--accent); scroll-margin-top: 24px; }
@media (max-width: 700px) { .agent-task-facts { grid-template-columns: minmax(0, 1fr); } }
@media (max-width: 560px) {
  .agent-fields { grid-template-columns: minmax(0, 1fr); }
  .agent-buttons button { width: auto; }
  .agent-task-head { flex-direction: column; gap: 8px; }
  .agent-panel, .agent-task { padding: 14px; }
  .agent-form fieldset { padding: 12px; }
}
"""


def parse_agent_query(raw: str) -> dict[str, str]:
    if len(raw) > 128:
        raise ValueError("Invalid agent view")
    query = urllib.parse.parse_qs(raw, keep_blank_values=True, max_num_fields=2)
    if not query:
        return {}
    if any(len(values) != 1 for values in query.values()):
        raise ValueError("Invalid agent view")
    if set(query) == {"view", "filter"} and query["filter"][0] in FILTERS.get(query["view"][0], {}):
        return {"view": query["view"][0], "filter": query["filter"][0]}
    if set(query) == {"template", "maintenance"} and query["template"][0] == "web-hosting":
        from common.service_tools.web_panel_maintenance import parse_maintenance_reference

        parse_maintenance_reference(query["maintenance"][0])
        return {key: values[0] for key, values in query.items()}
    if set(query) == {"view"} and query["view"][0] in {"new", "templates", "dashboard", "tasks", "history", "diagnostics", "t3"}:
        return {"view": query["view"][0]}
    if set(query) == {"template"} and query["template"][0] in PROMPT_TEMPLATES:
        return {"template": query["template"][0]}
    for name in ("receipt", "follow-up"):
        if set(query) == {name}:
            parts = query[name][0].split(".")
            if len(parts) == 2 and all(len(part) == 32 and all(c in "0123456789abcdef" for c in part) for part in parts):
                return {name: query[name][0]}
    for name in ("edit", "copy", "reuse", "run", "context"):
        if set(query) == {name} and len(query[name][0]) == 32 and all(c in "0123456789abcdef" for c in query[name][0]):
            return {name: query[name][0]}
    raise ValueError("Invalid agent view")


def _available_templates(manifest: dict[str, Any], home: str, selected: PanelFeatures) -> dict[str, dict[str, Any]]:
    """Use saved configuration and executable presence, without executing tools."""

    def labels(section: str) -> set[str]:
        return {row["label"] for row in manifest.get(section, [])
                if isinstance(row, dict) and isinstance(row.get("label"), str)}

    def installed(*names: str) -> bool:
        return any(_tool_path(name, home) for name in names)

    services, access = labels("services"), labels("access")
    features = manifest.get("features", {})
    capabilities = {
        "t3": "T3 Code configured" if selected.t3 else "",
        "containers": "Container CLI detected" if installed("docker", "podman") else "",
        "web_hosting": "Web server configured" if "Web server" in services else
                       "Web hosting command detected" if installed("basaltwater-web", "nginx") else "",
        "shared_storage": "Samba configured" if "Samba / SMB" in access else
                          "Shared storage command detected" if installed("smbd", "mount.cifs", "sshfs") else "",
        "remote_desktop": "Remote desktop configured" if "Remote desktop" in access else
                          "xrdp command detected" if installed("xrdp") else "",
        "homebox": "HomeBox configured" if "HomeBox" in services else "",
        "gogs": "Gogs configured" if "Gogs" in services else
                "Gogs command detected" if installed("gogs") else "",
        "antistatic": "Antistatic configured" if services & {"Antistatic lobby", "Antistatic DB"} else "",
        "notifications": "Notification ingest enabled" if features.get("notification_ingest") is True else "",
        "privilege": "Privilege approvals configured" if features.get("approvals") is True or "Privilege approvals" in services else "",
    }
    available = {key: {**template, "availability": capabilities.get(template.get("requires", ""), "")}
                 for key, template in PROMPT_TEMPLATES.items()
                 if "requires" not in template or capabilities[template["requires"]]}
    for template in available.values():
        issues = task_policy_issues(template)
        if issues:
            template["availability"] = " ".join(filter(None, (
                template["availability"], "Policy conflict: " + " ".join(issues),
            )))
    return available


def _worker_note(manager: AgentTasks) -> str:
    try:
        worker = worker_status(manager)
    except (OSError, ValueError, RuntimeError):
        return "Task worker status unavailable. Check the worker service before retrying."
    if worker.get("error"):
        return "Task worker status unavailable. Check the panel account and worker service."
    if worker["running"]:
        return "Task worker running independently" if worker["installed"] else "Task worker running"
    if worker["installed"]:
        return "Task worker installed, no active worker detected. Check the worker service and refresh status before retrying."
    return "Panel scheduling fallback. Run setup for independent scheduling."


def _overview(manager: AgentTasks, query: dict[str, str], history_view: bool, active_html: str) -> str:
    worker_html = f'<p class="agent-help">{_escape(_worker_note(manager))}</p>'
    refresh_href = "/agents?view=history" if history_view else "/agents?view=tasks"
    if query.get("filter"):
        refresh_href += "&filter=" + query["filter"]
    if "run" in query:
        refresh_href = "/agents?" + urllib.parse.urlencode({"run": query["run"]}) + "#run-" + query["run"]
    elif "context" in query or "receipt" in query:
        refresh_href = "/agents?" + urllib.parse.urlencode({key: value for key, value in query.items() if key in {"context", "receipt"}})
    return f'<div class="section-heading"><div>{worker_html}</div><a class="refresh-link" href="{_escape(refresh_href)}">Refresh status</a></div>{active_html}'


def render_agents(state: Any, style: str, query: dict[str, str], *, error: str = "", notice: str = "",
                  submitted: dict[str, Any] | None = None, prepared: bool = False, summary: str = "") -> str:
    """Render forms, diagnostics, schedules, and history without running agents."""

    features = state.features()
    if query.get("view") == "t3":
        return agent_document(state, style + _STYLE, title="T3 Code", current="t3",
            description="Your coding workspace, managed by T3 Code.",
            client="live" if summary else "static",
            content=summary + (render_workspace(state) or '<p class="empty">T3 Code is not configured on this host.</p>'))
    dashboard = (not query or query.get("view") == "dashboard") and submitted is None and not prepared
    if dashboard and not features.prompts:
        return render_dashboard(state, style + _STYLE, [], [], {}, worker_note="", error=error,
                                summary="", storage_error=False)
    if query.get("view") == "diagnostics" or not features.prompts:
        return agent_document(state, style + _STYLE, title="Agent readiness", current="diagnostics",
            description="Inspect installed runtimes, sign-in readiness, and maintenance holds.",
            actions='<a class="refresh-link" href="/agents?view=diagnostics">Refresh status</a>',
            content=_render_diagnostics(state.agent_diagnostics.snapshot(), state.csrf_token,
                                        maintenance="maintenance-agent" in features.pages))
    manager: AgentTasks = state.agent_tasks
    snapshot = {"tasks": [], "runs": []}
    storage_error = False
    try:
        snapshot = manager.snapshot()
    except (OSError, RuntimeError, ValueError) as exc:
        storage_error = True
        error = error or str(exc)
    tasks, runs = snapshot["tasks"], snapshot["runs"]
    if dashboard:
        pending = pending_follow_ups(manager, tasks, runs)
        return render_dashboard(state, style + _STYLE, tasks, runs, pending, worker_note=_worker_note(manager),
                                error=error, summary=summary, storage_error=storage_error)

    history_view = query.get("view") == "history" or bool(set(query) & {"run", "receipt", "context"})
    if "run" in query and not any(run["id"] == query["run"] for run in runs):
        error = error or "This run is no longer in retained history. Open a recent run below."
    composing = prepared or submitted is not None or bool(set(query) & {"template", "edit", "copy", "reuse", "follow-up"}) or query.get("view") == "new"
    account_ready = manager.available()
    ready = account_ready and not manager.error and not storage_error
    codex_installed = bool(_tool_path("codex", manager.home))
    if composing or query.get("view") == "templates":
        templates = _available_templates(state.manifest, manager.home, features)
    needs_codex = True
    new_task = '<a class="refresh-link agent-primary" href="/agents?view=new">New task</a>'
    if history_view or not composing and query.get("view") != "templates":
        actions = '<a class="refresh-link" href="/agents?view=templates">Templates</a>' + new_task
        now = time.time()
        main = _overview(manager, query, history_view, render_active(tasks, runs, now))
        if history_view:
            title = "Run history"
            description = "Reports, evidence, and follow-up decisions."
            main += render_history(state, query, tasks, runs, now, storage_error=storage_error)
        else:
            title = "Prompt tasks"
            description = "Run once, schedule a routine, or continue a bounded goal."
            pending = pending_follow_ups(manager, tasks, runs)
            main += render_tasks(state, tasks, runs, pending, now, storage_error=storage_error,
                                 selected=query.get("filter", "all"))
    elif query.get("view") == "templates":
        title = "Task templates"
        description = "Choose a starting point and review the prompt. Selecting a template never runs or schedules work."
        actions = new_task
        main = ('<p class="endpoint">Prefer step-by-step setup? <a href="/agent-tools">Open guided system and data tasks →</a></p>'
                + _render_templates("", templates))
    else:
        defaults, source_note, source_error = editor_settings(
            manager, query, tasks, runs, templates, submitted=submitted, prepared=prepared,
        )
        error = error or source_error
        needs_codex = defaults["storage_operation"] in {"none", "review"}
        title = "Edit prompt task" if defaults["id"] else "Review prepared task" if prepared else "New prompt task"
        description = "Review the prompt, permissions, and schedule before submitting."
        actions = ""
        main = render_editor(state, features, defaults, source_note, templates, codex_models(manager.home),
                             selected=query.get("template", ""), submitted=submitted is not None,
                             ready=ready, codex_installed=codex_installed)

    alert_title = "Task storage unavailable" if storage_error else "Agent tools need attention"
    retry = ""
    if storage_error:
        retry = ('<p>Your settings are shown below. Copy your prompt and settings before reloading to retry storage.</p>'
                 if composing else '<p><a class="inline-link" href="/agents">Retry task storage</a></p>')
    alert = f'<aside class="status failed" role="alert"><strong>{alert_title}</strong><p>{_escape(error or manager.error)}</p>{retry}</aside>' if error or manager.error else ""
    if notice:
        alert += f'<aside class="status" role="status"><strong>Service approval</strong><p>{_escape(notice)}</p></aside>'
    if not account_ready:
        alert += '<p class="empty">Prompt execution requires a non-root panel account with its own home directory. Diagnostics remain available.</p>'
    elif not codex_installed and needs_codex:
        alert += '<p class="empty">Install and sign in to Codex as the panel account to run prompts. T3 Code is optional.</p>'
    return agent_document(state, style + _STYLE, title=title, description=description,
        current="history" if history_view else "tasks", client="live" if summary else "static",
        content=alert + summary + main, actions=actions)
