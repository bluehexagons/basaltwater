"""Operator decisions and exact service prerequisites for inert follow-ups."""

from __future__ import annotations

import fcntl
import os
import stat
from contextlib import contextmanager
from typing import Any

from lib.agent.task_context import private_json, validate_follow_up
from lib.agent.task_policy import task_policy_issues
from lib.agent.tasks import AgentTasks, validate_task
from lib.atomic_io import write_json_atomic
from lib.privilege_client import PrivilegeBrokerUnavailable, PrivilegeRequestRejected, exchange
from lib.privilege_policy import load_policy


class ServiceApprovalPending(ValueError):
    """The proposal is valid but needs an operator decision or service result."""


class ServiceApprovalUnavailable(RuntimeError):
    """A broker operation failed while the task review must remain available."""


_CANCELLATION_NONRETRYABLE_STATES = frozenset({
    "cancelled", "expired", "denied", "invalidated",
    "executing", "running", "stopping", "dispatched", "succeeded", "failed", "uncertain",
})


def _request_key(identifier: str, run_id: str) -> str:
    return "follow-up-" + identifier + "-" + run_id


def _submission_intent(manager: AgentTasks, identifier: str, run_id: str,
                       state: dict[str, Any]) -> dict[str, Any] | None:
    submission = state.get("submission")
    if submission is None:
        return None
    if (state["status"] != "pending" or not isinstance(submission, dict)
            or set(submission) != {"task", "run_now", "draft", "request_key", "acknowledged_requirements"}
            or type(submission["run_now"]) is not bool or type(submission["draft"]) is not bool
            or submission["run_now"] == submission["draft"]
            or submission["request_key"] != _request_key(identifier, run_id)
            or not isinstance(submission["task"], dict)):
        raise RuntimeError("Invalid follow-up submission intent")
    try:
        task = validate_task(submission["task"], manager.home, check_directory=False,
                             check_existing_workspace=False)
    except (AttributeError, TypeError, ValueError) as exc:
        raise RuntimeError("Invalid follow-up submission task") from exc
    if (task != submission["task"] or task["source_task_id"] != identifier
            or task["source_run_id"] != run_id or task["interval"] != "once"
            or task["max_runs"] != 1 or task["continue_until_done"] or task["start_at"] != 0
            or not submission["draft"] and task["operator_requirements"]):
        raise RuntimeError("Follow-up submission intent does not match its source")
    acknowledged = submission["acknowledged_requirements"]
    if (not isinstance(acknowledged, list) or len(acknowledged) > 20
            or any(not isinstance(item, str) or not item.strip() or len(item) > 500 for item in acknowledged)):
        raise RuntimeError("Invalid follow-up submission checklist")
    if submission["draft"] and acknowledged:
        raise RuntimeError("A follow-up draft cannot confirm prerequisites")
    return {**submission, "task": task}


def _matching_child(manager: AgentTasks, identifier: str, run_id: str, request_key: str,
                    expected_task: dict[str, Any] | None = None) -> dict[str, Any] | None:
    matches = [task for task in manager.snapshot()["tasks"] if task.get("request_key") == request_key]
    if len(matches) > 1:
        raise RuntimeError("Multiple tasks match this follow-up submission")
    if not matches:
        return None
    child = matches[0]
    try:
        settings = validate_task(child, manager.home, check_directory=False, check_existing_workspace=False)
    except (AttributeError, TypeError, ValueError) as exc:
        raise RuntimeError("The saved follow-up task is invalid") from exc
    if (settings["source_task_id"] != identifier or settings["source_run_id"] != run_id
            or settings["interval"] != "once" or settings["max_runs"] != 1
            or settings["continue_until_done"]):
        raise RuntimeError("The matching saved task does not match this follow-up")
    if expected_task is not None and settings != expected_task:
        raise RuntimeError("The saved follow-up task does not match its submission intent")
    return child


def _publish_decision(path: str, state: dict[str, Any], child_id: str,
                      *, draft: bool, acknowledged: list[str]) -> str:
    state.update(status="draft" if draft else "approved", task_id=child_id,
                 acknowledged_requirements=acknowledged)
    state.pop("submission", None)
    write_json_atomic(path, state)
    return child_id


def _service_status(identifier: str) -> dict[str, Any]:
    try:
        return exchange({"action": "status", "id": identifier})
    except (OSError, ValueError, RuntimeError) as exc:
        raise ServiceApprovalUnavailable("Service approval status is unavailable. Check the existing request in the privilege portal before retrying; no task has been queued.") from exc


def follow_up_requires_review(proposal: dict[str, Any]) -> bool:
    """Older proposals need an explicit access review, not a synthetic blocker."""
    return not {"writable_directories", "operator_requirements", "service_restarts"} <= set(proposal)


def follow_up_state(manager: AgentTasks, identifier: str, run_id: str) -> dict[str, Any]:
    """Read only local decision data; list rendering never polls the broker."""
    manager.contexts.receipt(identifier, run_id)  # Validate IDs and provenance first.
    path = manager.contexts.directory(identifier) / "runs" / (run_id + ".decision.json")
    try:
        value = private_json(path)
    except FileNotFoundError:
        return {"status": "pending", "requests": {}}
    if (not isinstance(value.get("status"), str)
            or value["status"] not in {"pending", "approved", "blocked", "draft"}
            or not isinstance(value.get("requests"), dict)):
        raise RuntimeError("Invalid follow-up decision record")
    _submission_intent(manager, identifier, run_id, value)
    return value


def follow_up_has_retryable_cancellations(state: dict[str, Any]) -> bool:
    """Whether a blocked decision has an unresolved cancellation for a saved request ID."""
    return any(_cancellation_retryable(request) for request in state.get("requests", {}).values())


def _cancellation_retryable(request: object) -> bool:
    if not isinstance(request, dict):
        return False
    identifier = request.get("id")
    if not isinstance(identifier, str) or not identifier:
        return False
    state = request.get("state")
    return not isinstance(state, str) or state not in _CANCELLATION_NONRETRYABLE_STATES


def _broker_request_state(reply: object) -> str | None:
    if not isinstance(reply, dict):
        return None
    state = reply.get("state")
    return state if isinstance(state, str) and state else None


def _cancel_known_requests(state: dict[str, Any]) -> None:
    """Cancel or reconcile only saved request IDs, preserving terminal outcomes."""
    for request in state["requests"].values():
        if not _cancellation_retryable(request):
            continue
        request_id = request["id"]
        try:
            reply = exchange({"action": "cancel", "id": request_id})
            current_state = _broker_request_state(reply)
        except (OSError, ValueError, RuntimeError):
            # A lost cancel response may follow a successful cancellation. A
            # read-only status request can recover the exact outcome; if that
            # also fails, the next Block may safely retry this same ID.
            try:
                reply = exchange({"action": "status", "id": request_id})
                current_state = _broker_request_state(reply)
            except (OSError, ValueError, RuntimeError):
                current_state = None
        request["state"] = current_state or "cancellation-unconfirmed"


def prepare_follow_up(manager: AgentTasks, identifier: str, run_id: str, *, review: bool = False) -> dict[str, Any]:
    receipt = manager.contexts.receipt(identifier, run_id)
    proposal = validate_follow_up(receipt.get("follow_up"))
    if proposal is None:
        raise ValueError("This run did not request a follow-up")
    settings = {key: value for key, value in proposal.items() if key not in {"reason", "service_restarts"}}
    settings.update(interval="once", max_runs=1, source_task_id=identifier, source_run_id=run_id)
    settings["prompt"] = (f"Follow-up to task {identifier}, run {run_id}. "
        "Recheck retained evidence; verify completed service prerequisites without repeating them.\n\n" + settings["prompt"])
    if review:
        # Receipt validation establishes the proposal's provenance and bounds.
        # Display invalid grants for correction; only submission validates them
        # as executable settings, after the operator has edited the form.
        defaults = validate_task({"title": proposal["title"], "prompt": settings["prompt"],
                                  "directory": manager.home, "mode": "inspect"}, manager.home)
        return {**defaults, **settings, "service_restarts": proposal.get("service_restarts", [])}
    return {**validate_task(settings, manager.home), "service_restarts": proposal.get("service_restarts", [])}


@contextmanager
def _decision_lock(manager: AgentTasks, identifier: str):
    path = manager.contexts.directory(identifier) / "follow-up.lock"
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
            raise RuntimeError("Unsafe follow-up lock")
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def _request_services(state: dict[str, Any], path: str, units: list[str], title: str) -> None:
    """Submit explicitly requested actions without replaying uncertain outcomes."""
    for unit in dict.fromkeys(units):
        previous = state["requests"].get(unit)
        if previous:
            if not previous.get("id"):
                raise ServiceApprovalPending("Service submission outcome is unknown. Review existing requests on the privilege approval page before requesting again: " + unit)
            reply = _service_status(previous["id"])
            previous["state"] = reply.get("state", "unknown")
            write_json_atomic(path, state)
            if reply.get("state") not in {"failed", "expired", "denied", "cancelled", "invalidated"}:
                continue
        # General one-time command approval is a separate, supported broker
        # contract. Select it from protected policy before submission, never by
        # retrying a rejected request through a different interface.
        try:
            policy = load_policy()
        except (OSError, ValueError):
            policy = None
        operation = "command.run" if policy is not None and unit not in policy["services"] else "service.restart"
        parameters = _restart_parameters(unit, operation)
        state["requests"][unit] = {"state": "submission-uncertain", "operation": operation}
        write_json_atomic(path, state)
        try:
            reply = exchange({"action": "request", "operation": operation, "parameters": parameters,
                              "reason": "Task follow-up: " + title})
        except PrivilegeRequestRejected as exc:
            del state["requests"][unit]
            write_json_atomic(path, state)
            raise ServiceApprovalUnavailable("The privilege broker rejected the restart request for " + unit
                + ": " + str(exc) + ". Your task has not been queued.") from exc
        except PrivilegeBrokerUnavailable as exc:
            del state["requests"][unit]
            write_json_atomic(path, state)
            raise ServiceApprovalUnavailable("The privilege broker could not be reached before submission for " + unit
                + ": " + str(exc) + ". Your task has not been queued.") from exc
        except (OSError, ValueError, RuntimeError) as exc:
            raise ServiceApprovalUnavailable("The service request submission was not confirmed (" + str(exc)
                + "). Check the privilege portal before requesting again; no task has been queued.") from exc
        state["requests"][unit] = {key: reply[key] for key in ("id", "state", "review_url") if key in reply}
        state["requests"][unit]["operation"] = operation
        write_json_atomic(path, state)


def _restart_parameters(unit: str, operation: str) -> dict[str, Any]:
    if operation == "service.restart":
        return {"unit": unit}
    if operation == "command.run":
        return {"argv": ["/usr/bin/systemctl", "--no-ask-password", "restart", "--", unit]}
    raise ValueError("Invalid service approval operation")


def decide_follow_up(manager: AgentTasks, identifier: str, run_id: str, decision: str, *,
                     settings: dict[str, Any] | None = None, run_now: bool = True, draft: bool = False) -> str | None:
    """Approval authorizes one task and confirms its displayed operator checklist.

    Service prerequisites execute via the isolated approval broker before
    provider launch; policy and write grants are still validated. Drafts retain
    unresolved requirements. An interrupted task submission resumes its saved
    intent or reconciles the exact idempotent child without replaying broker actions.
    """
    if decision not in {"approve", "block", "request-privilege"}:
        raise ValueError("Invalid follow-up decision")
    if decision == "block":
        receipt = manager.contexts.receipt(identifier, run_id)
        if not isinstance(receipt.get("follow_up"), dict):
            raise ValueError("This run did not request a follow-up")
    with _decision_lock(manager, identifier):
        state = follow_up_state(manager, identifier, run_id)
        if state["status"] in {"approved", "draft"}:
            if decision == "approve":
                return state["task_id"]  # Refresh/double-click is idempotent.
            raise ValueError("This proposal was already submitted; control its saved task instead")
        if state["status"] == "blocked":
            if decision == "block" and follow_up_has_retryable_cancellations(state):
                path = manager.contexts.directory(identifier) / "runs" / (run_id + ".decision.json")
                _cancel_known_requests(state)
                write_json_atomic(str(path), state)
                return None
            raise ValueError("This follow-up was blocked by the operator")
        path = manager.contexts.directory(identifier) / "runs" / (run_id + ".decision.json")
        request_key = _request_key(identifier, run_id)
        submission = _submission_intent(manager, identifier, run_id, state)
        child = _matching_child(manager, identifier, run_id, request_key,
                                submission["task"] if submission is not None else None)
        if submission is not None:
            if decision == "approve":
                if settings is not None:
                    raise ValueError(
                        "A follow-up submission is already saved. Use Finish saved submission in its run history "
                        "to finish it; its saved settings will be kept."
                    )
                if child is None:
                    raise ValueError(
                        "The saved follow-up submission has no matching task. Its creation outcome is "
                        "unconfirmed; inspect retained run history before blocking the proposal or "
                        "preparing replacement work. Approval will not queue it again."
                    )
                child_id = child["id"]
                return _publish_decision(str(path), state, child_id, draft=submission["draft"],
                                         acknowledged=submission["acknowledged_requirements"])
            if decision == "block":
                if child is not None:
                    raise ValueError(
                        "A matching follow-up task has already been saved. Finish saved submission to record it, "
                        "then manage the saved task."
                    )
                # No matching child remains. Blocking abandons the intent;
                # it cannot undo an earlier completed or removed child.
                state.pop("submission", None)
            else:
                raise ValueError(
                    "A follow-up submission is already saved. Finish saved submission before "
                    "requesting another service action."
                )
        elif child is not None:
            if decision == "approve":
                original = validate_follow_up(manager.contexts.receipt(identifier, run_id).get("follow_up"))
                acknowledged = [] if child["draft"] else original.get("operator_requirements", [])
                return _publish_decision(str(path), state, child["id"], draft=child["draft"],
                                         acknowledged=acknowledged)
            raise ValueError(
                "A matching follow-up task has already been saved. Approve once to record it, "
                "then manage the saved task."
            )
        if decision == "block":
            state["status"] = "blocked"
            write_json_atomic(str(path), state)
            _cancel_known_requests(state)
            write_json_atomic(str(path), state)
            return None
        if decision == "approve":
            if type(run_now) is not bool or type(draft) is not bool or draft and run_now:
                raise ValueError("A draft cannot run immediately")
            if not run_now and not draft:
                raise ValueError("A one-time prompt needs Run now or an explicit first-run time")
        prepared = prepare_follow_up(manager, identifier, run_id, review=settings is not None)
        candidate = dict(prepared if settings is None else settings)
        restarts = candidate.pop("service_restarts", [])
        if candidate.get("storage_operation", "none") not in {"none", "review"} and restarts:
            raise ValueError("Host cleanup cannot include service restarts")
        # Use the same exact-unit validation for edited reviews as reports.
        original = manager.contexts.receipt(identifier, run_id)["follow_up"]
        validate_follow_up({**original, "service_restarts": restarts})
        if set(state["requests"]) - set(restarts):
            raise ValueError("Service requests were already submitted for this proposal. Block it to cancel unclaimed requests, "
                             "then prepare a revised task; removing a unit here cannot withdraw its broker action.")
        if decision == "approve" and settings is None and follow_up_requires_review(original):
            raise ValueError("Review this older proposal before approval. Open Review follow-up task, "
                             "check its access and prerequisites, then select Approve once.")
        candidate.update(interval="once", continue_until_done=False, max_runs=1, start_at=0,
                         source_task_id=identifier, source_run_id=run_id)
        task = validate_task(candidate, manager.home)
        acknowledged = []
        if not draft:
            issues = task_policy_issues(task)
            if issues:
                raise ValueError("Resolve prerequisites before approval: " + "; ".join(issues))
            # The operator has just approved the displayed proposal or review
            # form. Do not require editing away its checklist to acknowledge it.
            # Keep the confirmation in the decision, leaving the source receipt
            # intact, and do not pass resolved blockers to the unattended runner.
            acknowledged = task["operator_requirements"]
            task["operator_requirements"] = []
        if decision == "request-privilege":
            if not restarts:
                raise ValueError("No service restarts were requested")
            _request_services(state, str(path), restarts, task["title"])
            return None
        missing = [unit for unit in dict.fromkeys(restarts) if unit not in state["requests"]]
        if missing and not draft:
            _request_services(state, str(path), missing, task["title"])
            raise ServiceApprovalPending("Open the service approval link below and authorize the exact action. "
                                         "After it finishes, select Check approval and launch. No task has been queued.")
        # Drafts must not lose these prerequisites and later bypass the check
        # through the ordinary Run control.
        waiting = []
        for unit in dict.fromkeys(restarts):
            request = state["requests"].get(unit, {})
            if "id" not in request:
                waiting.append(unit + ": " + request.get("state", "not requested"))
                continue
            reply = _service_status(request["id"])
            request["state"] = reply.get("state", "unknown")
            write_json_atomic(str(path), state)
            plan = reply.get("plan", {})
            if reply.get("state") != "succeeded":
                waiting.append(unit + ": " + request["state"])
            elif (plan.get("operation") != request.get("operation", "service.restart")
                  or plan.get("parameters") != _restart_parameters(unit, request.get("operation", "service.restart"))):
                raise ValueError("Service prerequisite has not succeeded with the exact requested plan: " + unit)
        if waiting:
            raise ServiceApprovalPending("Waiting for service approval or successful execution: " + "; ".join(waiting)
                + ". Review the status below. Failed or expired actions need an explicit new request; "
                  "uncertain actions need inspection in the privilege portal. No task has been queued.")
        state["submission"] = {"task": task, "run_now": run_now, "draft": draft,
                               "request_key": request_key,
                               "acknowledged_requirements": acknowledged}
        # Commit the exact validated task before creation. If publication of
        # the decision later fails, Approve once can safely finish this intent.
        write_json_atomic(str(path), state)
        child_id = manager.create(task, run_now=run_now, draft=draft, request_key=request_key)
        return _publish_decision(str(path), state, child_id, draft=draft,
                                 acknowledged=acknowledged)
