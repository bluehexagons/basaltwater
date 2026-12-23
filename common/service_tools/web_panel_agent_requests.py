"""Agent task and cancellation form submissions after panel dispatch and CSRF checks."""

from __future__ import annotations

import urllib.parse
from http import HTTPStatus
from typing import TYPE_CHECKING

from common.service_tools.web_panel_agents import render_agents
from common.service_tools.web_panel_admin import render_admin
from common.service_tools.web_panel_agent_tools import FORM_FIELDS, prepare_tool, render_tools
from lib.agent.task_followups import ServiceApprovalPending, ServiceApprovalUnavailable
from common.service_tools.web_panel_styles import PAGE_STYLE

if TYPE_CHECKING:
    from common.service_tools.web_panel_service import WebPanelHandler


def handle_admin_cancel(handler: WebPanelHandler, values: dict[str, list[str]]) -> None:
    if set(values) != {"csrf", "id"} or any(len(entries) != 1 for entries in values.values()):
        handler._send(HTTPStatus.BAD_REQUEST, "Invalid administration action\n", "text/plain")
        return
    try:
        handler.state.admin.cancel(values["id"][0])
    except (OSError, ValueError, RuntimeError):
        handler._send(HTTPStatus.CONFLICT, render_admin(handler.state, PAGE_STYLE, {"view": "requests"}, error=
            "Cancellation was not confirmed. Check request status before trying again."), "text/html")
        return
    handler.send_response(HTTPStatus.SEE_OTHER)
    handler.send_header("Location", "/admin?view=requests")
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()


def handle_agent_action(handler: WebPanelHandler, path: str, values: dict[str, list[str]]) -> None:
    allowed = {
        "/actions/agent-tool/prepare": {"csrf", *FORM_FIELDS},
        "/actions/agent-diagnostics": {"csrf"},
        "/actions/agent-task": {"csrf", "id", "action", "run_id"},
        "/actions/agent-task/save": {
            "csrf", "id", "title", "prompt", "directory", "mode", "interval", "model",
            "custom_model", "network", "submit", "effort", "timeout_minutes",
            "web_search", "session_history", "temporary_files", "storage_operation",
            "failure_limit", "repeat_minutes",
            "persistence", "workspace", "continue_until_done", "completion_criteria",
            "continuation_minutes", "max_runs", "deadline_at", "token_budget", "daily_limit",
            "backoff_minutes", "history_limit", "start_at",
            "writable_directories", "operator_requirements", "service_restarts",
            "source_task_id", "source_run_id", "keep",
        },
    }[path]
    if set(values) - allowed or any(len(entries) != 1 for entries in values.values()):
        handler._send(HTTPStatus.BAD_REQUEST, "Invalid agent action\n", "text/plain")
        return
    if path == "/actions/agent-tool/prepare":
        inputs = {key: entries[0] for key, entries in values.items() if key != "csrf"}
        try:
            submitted = prepare_tool(inputs, handler.state.agent_tasks.home)
        except (OSError, ValueError, RuntimeError) as exc:
            handler._send(HTTPStatus.UNPROCESSABLE_ENTITY, render_tools(
                handler.state, PAGE_STYLE, {}, error=str(exc), submitted=inputs,
            ), "text/html")
            return
        handler._send(HTTPStatus.OK, render_agents(handler.state, PAGE_STYLE, {}, submitted=submitted, prepared=True), "text/html")
        return
    redirect = "/agents?view=tasks"
    if path == "/actions/agent-diagnostics":
        if not handler.state.agent_diagnostics.trigger():
            handler._send(HTTPStatus.CONFLICT, "Agent diagnostics are already running\n", "text/plain")
            return
        redirect = "/agents?view=diagnostics"
    else:
        manager = handler.state.agent_tasks
        if manager.error or not manager.available():
            handler._send(HTTPStatus.SERVICE_UNAVAILABLE, "Prompt task execution is unavailable\n", "text/plain")
            return
        submitted = {key: entries[0] for key, entries in values.items() if key != "csrf"}
        submitted["network"] = values.get("network") == ["1"]
        submitted["session_history"] = values.get("session_history") == ["1"]
        submitted["temporary_files"] = values.get("temporary_files") == ["1"]
        submitted["continue_until_done"] = values.get("continue_until_done") == ["1"]
        submitted["keep"] = values.get("keep") == ["1"]
        for field in ("writable_directories", "operator_requirements", "service_restarts"):
            if field in values:
                submitted[field] = [line.strip() for line in values[field][0].splitlines() if line.strip()]
        try:
            if path == "/actions/agent-task":
                identifier = values.get("id", [""])[0]
                action = values.get("action", [""])[0]
                if action in {"follow-up-approve", "follow-up-block", "follow-up-privilege"}:
                    from lib.agent.task_followups import decide_follow_up
                    decision = {
                        "follow-up-approve": "approve",
                        "follow-up-block": "block",
                        "follow-up-privilege": "request-privilege",
                    }[action]
                    decide_follow_up(manager, identifier, values.get("run_id", [""])[0], decision)
                    if decision == "request-privilege":
                        handler._send(HTTPStatus.OK, render_agents(handler.state, PAGE_STYLE, {
                            "follow-up": identifier + "." + values.get("run_id", [""])[0],
                        }), "text/html")
                        return
                    redirect = "/agents?" + urllib.parse.urlencode({
                        "receipt": identifier + "." + values.get("run_id", [""])[0],
                    })
                else:
                    manager.action(identifier, action)
            else:
                if submitted.get("workspace") == "worktree" and "git" not in handler.state.features().tools:
                    raise ValueError("Git must be selected and installed to use a task worktree")
                for option in ("network", "session_history", "temporary_files", "continue_until_done", "keep"):
                    if option in values and values[option] != ["1"]:
                        raise ValueError("Invalid checkbox option")
                if submitted.get("custom_model"):
                    submitted["model"] = submitted["custom_model"]
                identifier = values.get("id", [""])[0]
                choice = values.get("submit", [""])[0]
                source_task_id = submitted.get("source_task_id", "").strip()
                source_run_id = submitted.get("source_run_id", "").strip()
                if bool(source_task_id) != bool(source_run_id):
                    raise ValueError("Follow-up source task and run are both required")
                if source_task_id:
                    if identifier or choice not in {"run", "draft", "privilege"}:
                        raise ValueError("Select Approve once, Request service approval, or Save draft for a follow-up")
                    from lib.agent.task_followups import decide_follow_up
                    decide_follow_up(
                        manager, source_task_id, source_run_id, "request-privilege" if choice == "privilege" else "approve",
                        settings=submitted, run_now=choice == "run", draft=choice == "draft",
                    )
                    if choice == "privilege":
                        handler._send(HTTPStatus.OK, render_agents(handler.state, PAGE_STYLE, {}, submitted=submitted), "text/html")
                        return
                    redirect = "/agents?" + urllib.parse.urlencode({
                        "receipt": source_task_id + "." + source_run_id,
                    })
                elif submitted.get("service_restarts"):
                    raise ValueError("Service restart prerequisites are only available for follow-up tasks")
                elif identifier:
                    if choice != "save":
                        raise ValueError("Select Save changes for an existing task")
                    submitted.pop("service_restarts", None)
                    manager.update(identifier, submitted)
                else:
                    if choice not in {"run", "schedule", "draft"}:
                        raise ValueError("Select Start task, Create schedule, or Save draft")
                    submitted.pop("service_restarts", None)
                    manager.create(submitted, run_now=choice == "run", draft=choice == "draft")
        except (ServiceApprovalPending, ServiceApprovalUnavailable) as exc:
            query = {} if path.endswith("/save") else {
                "follow-up": submitted.get("id", "") + "." + submitted.get("run_id", ""),
            }
            unavailable = isinstance(exc, ServiceApprovalUnavailable)
            handler._send(HTTPStatus.SERVICE_UNAVAILABLE if unavailable else HTTPStatus.OK, render_agents(
                handler.state, PAGE_STYLE, query, **{"error" if unavailable else "notice": str(exc)},
                submitted=submitted if path.endswith("/save") else None,
            ), "text/html")
            return
        except ValueError as exc:
            handler._send(HTTPStatus.UNPROCESSABLE_ENTITY, render_agents(
                handler.state, PAGE_STYLE, {}, error=str(exc),
                submitted=submitted if path.endswith("/save") else None,
            ), "text/html")
            return
        except (OSError, RuntimeError):
            handler._send(HTTPStatus.SERVICE_UNAVAILABLE, "Prompt task storage is unavailable\n", "text/plain")
            return
    handler.send_response(HTTPStatus.SEE_OTHER)
    handler.send_header("Location", redirect)
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
