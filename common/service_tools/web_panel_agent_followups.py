"""Retained proposals, service approvals and follow-up recovery controls."""

from __future__ import annotations

import urllib.parse
from typing import Any

from common.service_tools.web_panel_agent_catalog import _render_storage_operation
from common.service_tools.web_panel_agent_display import _escape, _time
from lib.diagnostic_redaction import redact_diagnostic_text as _redact_log_message
from lib.agent.task_followups import (
    follow_up_has_retryable_cancellations, follow_up_requires_review, follow_up_state,
)
from lib.agent.tasks import AgentTasks


def pending_follow_ups(manager: AgentTasks, tasks: list[dict[str, Any]],
                       runs: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    pending_by_task = {}
    for task in tasks:
        try:
            pending_by_task[task["id"]] = manager.contexts.pending_follow_ups(task["id"])
        except (OSError, ValueError, RuntimeError):
            # Keep recent evidence usable if an older receipt is unavailable.
            pending_by_task[task["id"]] = [run for run in runs if run["task"]["id"] == task["id"]
                and run.get("follow_up") and _follow_up_status(manager, run)["status"] == "pending"]
    return pending_by_task


def _follow_up_status(manager: AgentTasks, run: dict[str, Any]) -> dict[str, Any]:
    try:
        return follow_up_state(manager, run['task']['id'], run['id'])
    except (OSError, ValueError, RuntimeError):
        return {"status": "unavailable", "requests": {}}


def _render_service_requests(status: dict[str, Any]) -> str:
    from common.service_tools.web_panel_admin import _review_url

    rows = []
    for unit, request in status.get('requests', {}).items():
        if not isinstance(request, dict):
            request = {}
        url = _review_url(request.get('review_url'))
        rows.append('<p class="agent-help">' + _escape(unit) + ': ' + _escape(request.get('state', 'unknown'))
            + (' · one-time exact command approval' if request.get('operation') == 'command.run' else '')
            + (f' · <a href="{_escape(url)}" target="_blank" rel="noopener noreferrer">Open service approval ↗</a>' if url else '') + '</p>')
    return ''.join(rows)


def _render_follow_up(run: dict[str, Any], manager: AgentTasks, csrf: str, *,
                      status: dict[str, Any] | None = None, source_link: bool = False) -> str:
    proposal = run.get("follow_up")
    if not isinstance(proposal, dict):
        return ""
    reference = urllib.parse.urlencode({"follow-up": run["task"]["id"] + "." + run["id"]})
    if status is None:
        status = _follow_up_status(manager, run)
    pending = status['status'] == 'pending'
    actions = ''

    def button(action: str, label: str) -> str:
        return f'''<form method="post" action="/actions/agent-task"><input type="hidden" name="csrf" value="{_escape(csrf)}"><input type="hidden" name="id" value="{_escape(run['task']['id'])}"><input type="hidden" name="run_id" value="{_escape(run['id'])}"><button name="action" value="{action}">{label}</button></form>'''

    if pending:
        legacy = follow_up_requires_review(proposal)
        recovering = status.get('submission') is not None
        if recovering:
            actions = button('follow-up-approve', 'Finish saved submission')
        elif not legacy and proposal.get('service_restarts') and not status['requests']:
            actions = button('follow-up-privilege', 'Request service approval')
            actions += '<p class="agent-help">First request the restarts. Review each service action separately, then return here to launch the follow-up.</p>'
        elif not legacy:
            actions = button('follow-up-approve', 'Check approval and launch' if status['requests'] else 'Approve once')
        if not recovering:
            actions += f'<a class="refresh-link" href="/agents?{_escape(reference)}">Review follow-up task</a>'
        actions += button('follow-up-block', 'Block')
        if status['requests'] and not recovering and not legacy:
            actions += button('follow-up-privilege', 'Refresh service requests')
        if recovering:
            actions += '<p class="agent-help">A submission is already saved. Finish it using its saved settings. If its task is missing, inspect retained history before preparing replacement work.</p>'
        if status["requests"] and not recovering and not legacy:
            actions += ('<p class="agent-help">Service states reflect the last saved check. Review each approval, '
                        'then use Check approval and launch to verify the requests and start the task if ready.</p>')
        if legacy and not recovering:
            actions += '<p class="agent-help">This older proposal needs an access review. Select Review follow-up task and check its permissions and prerequisites before approving.</p>'
        elif proposal.get('operator_requirements') and proposal.get('service_restarts') and not recovering:
            actions += '<p class="agent-help">Complete the listed prerequisites before launching. Launch confirms they are satisfied and authorizes one attempt.</p>'
        elif proposal.get('operator_requirements') and not recovering:
            actions += '<p class="agent-help">Approve once confirms that the prerequisites listed above are satisfied and authorizes this task. Complete any outside preparation first; service approvals remain separate.</p>'
    elif status['status'] == 'blocked':
        actions = '<p class="agent-help">Follow-up blocked by the operator. This proposal will not be submitted.</p>'
        if follow_up_has_retryable_cancellations(status):
            actions += button('follow-up-block', 'Retry service cancellation')
            actions += ('<p class="agent-help">This retries cancellation only for saved request IDs with unresolved states; '
                        'it cannot queue a task. Check the privilege approval page if cancellation remains unconfirmed.</p>')
        requests_state = status.get('requests', {})
        if any(not isinstance(request, dict) or not request.get('id') for request in requests_state.values()):
            actions += ('<p class="agent-help">A service request has no recorded ID, so its outcome is unknown and it '
                        'cannot be cancelled here. Check the existing request on the privilege approval page before retrying.</p>')
        has_saved_id = any(isinstance(request, dict) and request.get('id') for request in requests_state.values())
        if has_saved_id and not follow_up_has_retryable_cancellations(status):
            actions += ('<p class="agent-help">The saved broker states are terminal or already claimed. '
                        'Cancellation cannot undo an action the broker has claimed; review the request on the privilege approval page.</p>')
    elif status["status"] == "unavailable":
        actions = ('<p class="agent-help">Follow-up unavailable. Check access to the retained receipt and '
                   'refresh status before taking further action.</p>')
    else:
        actions = '<p class="agent-help">Follow-up ' + _escape(status['status']) + '.</p>'
    requests = _render_service_requests(status)
    evidence = ""
    if source_link and run.get("started_at") is not None:
        source = urllib.parse.urlencode({"receipt": run["task"]["id"] + "." + run["id"]})
        evidence = (f'<p class="agent-help">From the run started {_time(run["started_at"])} · '
                    f'<a href="/agents?{_escape(source)}">Review source evidence</a></p>')
    access_details = []
    for label, field in (('Additional writes', 'writable_directories'), ('Operator prerequisites', 'operator_requirements'), ('Service restarts', 'service_restarts')):
        if proposal.get(field):
            access_details.append('<p class="agent-help">' + label + ': ' + _escape(_redact_log_message(', '.join(proposal[field]))) + '</p>')
    return f'''<aside class="agent-panel agent-follow-up"><h3>{'Follow-up requested' if pending else 'Follow-up decision'}</h3>
<strong>{_escape(proposal.get('title', ''))}</strong>
{evidence}
<p>{_escape(_redact_log_message(str(proposal.get('reason', ''))))}</p>
<p class="agent-help">Requested access: {_escape(proposal.get('mode'))} · {_escape(proposal.get('workspace'))} · command network {'on' if proposal.get('network') else 'off'} · temporary writes {'on' if proposal.get('temporary_files') else 'off'} · <code>{_escape(proposal.get('directory'))}</code></p>
{_render_storage_operation(proposal.get('storage_operation', 'none'), approval=pending)}
{''.join(access_details)}{requests}<div class="agent-buttons">{actions}</div>
<details><summary>Proposed actions and verification</summary><pre>{_escape(_redact_log_message(proposal.get('prompt', '')))}</pre></details>
<p class="agent-help">Approval queues one attempt. Service requests need their own privilege review and must succeed before launch. Blocking stops this proposal; it cannot cancel a request without its recorded ID or undo an action already claimed.</p></aside>'''
