"""Single-use reviews for scrub recovery jobs."""

from __future__ import annotations

import html
import json
import secrets
import threading
import time

from common.service_tools.web_panel_admin import _timestamp
from common.service_tools.web_panel_data_compare import PanelPreviews
from common.service_tools.web_panel_findings import task_key
from common.service_tools.web_panel_templates import render_heading
from lib.data_actions import BATCH_LIMIT, DATA_ACTIONS, validate_data_action
from lib.data_client import exchange
from lib.data_preview import COMPARE_ACTION

VERIFY_ACTION = "/actions/data/verify"
FINDING_LABELS = {
    "unrepairable": "Damage detected", "repairable": "Repair available", "repair_failed": "Repair failed",
    "missing_parity": "No parity baseline", "invalid_parity": "Invalid parity", "missing_file": "File missing",
    "changed_unverified": "Content needs verification", "changed_during_scan": "Changed during check",
    "tool_error": "Verification error", "io_error": "Storage read error",
}

FAILURE_LABELS = {
    "batch_preflight": "This file passed preflight. No files were processed because another selected file failed its checks. Review the reported failures before selecting a new batch.",
    "read_only": "The filesystem or snapshot is read-only. Recovery needs write access to the source or parity storage. Use a writable copy or manage the snapshot through the administrator tools.",
    "permission_denied": "The filesystem refused access. Check its permissions and mount restrictions before reviewing the action again.",
    "no_space": "The filesystem has no space or quota available for recovery data or results. Free space before reviewing the action again.",
    "io_error": "Storage returned an I/O error during recovery. Check filesystem health and whether the source file and parity can be read.",
    "cross_device": "The filesystem refused an atomic move across a mount or subvolume boundary. Inspect the source and quarantine locations before retrying.",
    "unsafe_quarantine": "The quarantine directory has unsafe permissions, ownership, or a missing or invalid ownership marker. Inspect it from the administrator command line before retrying.",
    "mount_unavailable": "A required storage mount is unavailable. Restore the mount and verify the file before starting a fresh review.",
    "storage_busy": "A setup or storage operation held the lock. No recovery was started.",
    "setup_recovery_required": "An unfinished setup operation needs administrator recovery before file recovery can continue.",
    "finding_changed": "The recorded finding changed. Reload this task’s findings after the export refreshes, then start a new review.",
    "file_changed": "File metadata changed before recovery. Stop writers and review again. Quarantine verifies changed files automatically; other recovery actions require fresh verification first.",
    "identity_unavailable": "This older finding has no file identity. Verify it again before recovery.",
    "overlapping_scrubs": "Another scrub task covers this file. Quarantine and deletion require one protecting task; verification remains available. Coordinate recovery across the reports through the administrator command line.",
    "reserved_path": "The file is inside a configured parity database and cannot be quarantined or deleted as source data.",
    "execution_rejected": "Recovery could not complete. Inspect setup activity, configured mounts and the scrub report through the controller before retrying.",
    "job_interrupted": "The worker stopped without a confirmed result. Inspect the file and report before retrying.",
}


class PanelData:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.tickets: dict[str, tuple[dict, float]] = {}
        self.previews = PanelPreviews()

    def snapshot(self) -> dict:
        try:
            result = exchange({"action": "data-status"})
            if (any(type(result.get(key)) is not bool for key in ("available", "blocked", "other_active"))
                    or not isinstance(result.get("latest"), dict)
                    or result.get("unit_state") not in {"active", "activating", "deactivating", "inactive", "failed", "unavailable"}):
                raise ValueError("Unsupported recovery status")
            return result
        except (OSError, ValueError, RuntimeError):
            return {"error": "Recovery status is unavailable. Check the local recovery service or rerun the saved panel setup to install it."}

    def prepare(self, fields: dict) -> tuple[str, dict]:
        if "items" in fields:
            if isinstance(fields["items"], list) and fields["items"][:1] == [""]:
                fields = {**fields, "items": fields["items"][1:]}
            if not isinstance(fields["items"], list) or not 1 <= len(fields["items"]) <= BATCH_LIMIT:
                raise ValueError(f"Select between 1 and {BATCH_LIMIT} files")
            try:
                fields = {**fields, "items": [json.loads(item) for item in fields["items"]]}
            except (TypeError, ValueError, RecursionError) as exc:
                raise ValueError("Invalid selected finding; refresh and select again") from exc
        parameters = validate_data_action({**fields, "job_id": secrets.token_hex(16)})
        with self.lock:
            self.tickets = {key: value for key, value in self.tickets.items() if value[1] > time.monotonic()}
            if len(self.tickets) >= 32:
                self.tickets.pop(next(iter(self.tickets)))
            ticket = secrets.token_urlsafe(32)
            self.tickets[ticket] = (parameters, time.monotonic() + 300)
        return ticket, parameters

    def reviewed(self, ticket: str) -> dict:
        with self.lock:
            saved = self.tickets.get(ticket)
            if saved is None or saved[1] <= time.monotonic():
                self.tickets.pop(ticket, None)
                raise ValueError("This review expired or was already submitted. Check Recovery activity before reviewing again.")
            return saved[0]

    def submit(self, ticket: str, confirmation: str) -> None:
        parameters = self.reviewed(ticket)
        required = confirmation_phrase(parameters)
        if confirmation != required:
            raise ValueError("Type the exact confirmation phrase shown in the review")
        status = self.snapshot()
        reason = unavailable_reason(status)
        if reason:
            raise ValueError(reason)
        # Consume the ticket before crossing the socket: a lost response must
        # never cause automatic replay of an accepted recovery request.
        with self.lock:
            saved = self.tickets.pop(ticket, None)
        if saved is None or saved[1] <= time.monotonic():
            raise ValueError("This review expired or was already submitted. Check Recovery activity before reviewing again.")
        result = exchange({"action": "data-submit", "parameters": parameters})
        if result.get("job_id") != parameters["job_id"]:
            raise ValueError("Recovery service did not confirm the reviewed job")


def unavailable_reason(status: dict) -> str:
    if status.get("error"):
        return status["error"]
    if not status.get("available") or status.get("unit_state") == "unavailable":
        return "The recovery worker is unavailable. Check its service and installed source."
    if status.get("blocked"):
        return "Setup recovery must finish before file recovery. Inspect the setup operation marker through the administrator command line."
    if status.get("unit_state") not in {"inactive", "failed"}:
        return "A recovery job is running. Refresh status after it finishes."
    if status.get("other_active"):
        return "A storage routine job is running. Refresh its status in Backups & sync after it finishes."
    return ""


def _finding_fields(job: dict, finding: dict) -> str:
    fields = {"directory": job["directory"], "database": job["database"], "file": finding["path"], "finding": finding["revision"]}
    return ''.join(f'<input type="hidden" name="{key}" value="{html.escape(value, quote=True)}">' for key, value in fields.items())


def compare_form(job: dict, finding: dict, csrf: str) -> str:
    if not job.get("database") or not finding.get("revision"):
        return ""
    return (f'<form method="post" action="{COMPARE_ACTION}">{csrf}{_finding_fields(job, finding)}'
            '<button class="data-secondary">Compare versions</button></form>')


def recovery_form(job: dict, finding: dict, csrf: str, submitted: dict | None = None, *, comparison: str = "") -> str:
    if not job.get("database") or not finding.get("revision"):
        return '<p>Refresh the installed snapshot exporter before using browser recovery for this finding.</p>'
    identifier = secrets.token_hex(8)
    backup = html.escape((submitted or {}).get("backup", ""), quote=True)
    hidden = _finding_fields(job, finding)
    category = finding.get("category")
    parity_unavailable = category in {"missing_parity", "invalid_parity"}
    primary = "repair" if category in {"repairable", "missing_file"} else "verify"
    choices = {
        "verify": f'<button name="action" value="verify" formaction="{VERIFY_ACTION}">Verify against parity</button>',
        "repair": '<button name="action" value="repair">Review repair</button>',
        "accept": '<button name="action" value="accept">Review accepting current content</button>',
    }
    secondary = (["verify"] if primary != "verify" else []) + (["accept"] if parity_unavailable or category == "changed_unverified" else [])
    main = ''.join(choices[key] for key in (primary, *secondary))
    remaining = ([] if primary == "repair" or parity_unavailable else ["repair"])
    if "accept" not in secondary and category != "missing_file":
        remaining.append("accept")
    other = ''.join(choices[key] for key in remaining)
    if not submitted:
        main = (f'<form method="post" action="/actions/data/review" class="scrub-actions">{csrf}{hidden}'
                f'<input type="hidden" name="backup" value="">{main}</form>')
    else:
        main = ""
    rest = (f'<form method="post" action="/actions/data/review">{csrf}{hidden}'
            f'<input type="hidden" name="backup" value="">{other}</form>') if other and not submitted else ""
    restore = f'''<form method="post" action="/actions/data/review" class="data-recovery-form">{csrf}{hidden}
<label for="backup-{identifier}">Absolute path to the backup on this host</label>
<input id="backup-{identifier}" name="backup" value="{backup}" maxlength="1024" placeholder="/path/to/known-good-copy" required>
<button name="action" value="restore">Review restore</button></form>'''
    if submitted:
        return restore
    if parity_unavailable:
        return f'<div class="scrub-actions">{comparison}{main}</div>'
    return (f'<div class="scrub-actions">{comparison}{main}</div>'
            '<details class="event-disclosure scrub-other"><summary><span class="disclosure-title">Other recovery options</span></summary>'
            f'<div class="event-disclosure-body">{rest}'
            '<details class="event-disclosure event-disclosure-raw"><summary><span class="disclosure-title">Restore from backup</span></summary>'
            f'<div class="event-disclosure-body">{restore}</div></details></div></details>')


def render_review(manager: PanelData, fields: dict[str, str], csrf: str) -> str:
    ticket, parameters = manager.prepare(fields)
    return render_saved_review(ticket, parameters, csrf)


def render_failed_review(fields: dict, csrf: str) -> str:
    """Preserve editable recovery inputs only for a valid file/finding identity."""
    if "items" in fields:
        raise ValueError("Refresh and select the remaining files again")
    value = validate_data_action({**fields, "action": "verify", "backup": "", "job_id": secrets.token_hex(16)})
    draft = fields if fields["action"] == "restore" else None
    return ('<section class="event data-review" aria-labelledby="recovery-inputs">'
            + render_heading("Correct recovery inputs", "security", heading_id="recovery-inputs")
            + '<p>File: <strong>' + html.escape(value["file"]) + '</strong></p>'
            + recovery_form({"directory": value["directory"], "database": value["database"]},
                            {"path": value["file"], "revision": value["finding"]}, csrf, draft) + '</section>')


def confirmation_phrase(parameters: dict) -> str:
    if "items" in parameters and parameters["action"] == "delete":
        return f'DELETE {len(parameters["items"])} FILES'
    return "ACCEPT CURRENT CONTENT" if parameters["action"] == "accept" else "CHANGE FILE" if parameters["action"] != "verify" else ""


def batch_form(job: dict, csrf: str) -> str:
    hidden = ''.join(f'<input type="hidden" name="{key}" value="{html.escape(job[key], quote=True)}">'
                     for key in ("directory", "database"))
    return f'''<form id="scrub-batch" method="post" action="/actions/data/review" class="event scrub-batch">
{csrf}{hidden}<input type="hidden" name="items" value="">
<p>Select up to {BATCH_LIMIT} files on this page.</p>
<div class="scrub-actions"><button name="action" value="verify" formaction="{VERIFY_ACTION}">Verify selected files</button>
<button name="action" value="quarantine">Review quarantine</button></div>
<details class="event-disclosure event-disclosure-raw"><summary><span class="disclosure-title">Permanent deletion</span></summary><div class="event-disclosure-body"><button name="action" value="delete">Review permanent deletion</button></div></details></form>'''


def batch_checkbox(finding: dict) -> str:
    value = html.escape(json.dumps({"file": finding["path"], "finding": finding["revision"]}), quote=True)
    path = html.escape(finding["path"], quote=True)
    return f'<label class="scrub-select"><input type="checkbox" form="scrub-batch" name="items" value="{value}" aria-label="Select {path}"><span aria-hidden="true">Select</span></label>'


def _targets(parameters: dict) -> str:
    if "items" not in parameters:
        return '<p>' + html.escape(parameters.get("file", "")) + '</p>'
    return f'<p>{len(parameters["items"])} reviewed files</p><ol>' + ''.join(
        '<li>' + html.escape(item["file"]) + '</li>' for item in parameters["items"]) + '</ol>'


def findings_url(parameters: dict, anchor: str = "findings-heading") -> str:
    if parameters.get("directory") and parameters.get("database"):
        return '/shares-data?view=scrubs&scope=' + task_key(parameters["directory"], parameters["database"]) + '#' + anchor
    return '/shares-data?view=scrubs'


def _task_context(parameters: dict) -> str:
    facts = ''.join('<div><dt>' + label + '</dt><dd>' + html.escape(parameters[key]) + '</dd></div>'
                    for key, label in (("directory", "Scrub root"), ("database", "Parity directory"))
                    if parameters.get(key))
    if not facts:
        return ''
    return ('<dl class="job-facts">' + facts + '</dl><p><a href="'
            + html.escape(findings_url(parameters), quote=True) + '">Browse this task’s findings</a></p>')


def render_saved_review(ticket: str, parameters: dict, csrf: str) -> str:
    action = parameters["action"]
    label, effect = DATA_ACTIONS[action]
    if "items" in parameters and action == "verify":
        label = "Verify selected files"
    required = confirmation_phrase(parameters)
    confirmation = (f'<label for="recovery-confirm">Type <code>{required}</code> to confirm</label><input id="recovery-confirm" name="confirmation" required autocomplete="off">'
                    if required else '<input type="hidden" name="confirmation" value="">')
    facts = ''.join(f'<div><dt>{label}</dt><dd>{html.escape(parameters[key])}</dd></div>'
                    for label, key in (("File", "file"), ("Scrub root", "directory"), ("Parity directory", "database"), ("Independent copy", "backup"))
                    if parameters.get(key))
    targets = _targets(parameters) if "items" in parameters else ""
    note = ('<p>Eligible files can proceed when another file is skipped. Check each result before retrying.</p>'
            if "items" in parameters else "")
    if action in {"repair", "restore"}:
        note += ('<p>Check the path and source before confirming. After submission, check Recovery activity '
                 'for the verification result and refresh the findings after the next export.</p>')
    elif action == "accept":
        note += '<p>Only accept a file you trust. Future verification will use the current content as its baseline.</p>'
    return f'''<section class="event data-review" aria-labelledby="recovery-review">{render_heading("Review: " + label, "security", heading_id="recovery-review")}
<p>{html.escape(effect)}</p>{targets}<dl class="job-facts">{facts}</dl>{note}
<form method="post" action="/actions/data/submit" class="data-recovery-form">{csrf}<input type="hidden" name="ticket" value="{html.escape(ticket, quote=True)}">{confirmation}<button>{html.escape(label)}</button></form>
<a href="{html.escape(findings_url(parameters), quote=True)}">Cancel review</a></section>'''


def finding_result(latest: dict, job: dict, finding: dict) -> tuple[str, bool]:
    """Apply a worker receipt only to its exact task, path and reviewed revision."""
    parameters = latest.get("parameters", {})
    if (parameters.get("directory"), parameters.get("database")) != (job["directory"], job.get("database")):
        return "", False
    action = parameters.get("action")
    result = latest
    if "items" in parameters:
        for index, item in enumerate(parameters["items"]):
            if item.get("file") == finding["path"] and item.get("finding") == finding.get("revision"):
                result = next((item for item in latest.get("items", []) if item.get("index") == index), {})
                break
        else:
            return "", False
    elif parameters.get("file") != finding["path"] or parameters.get("finding") != finding.get("revision"):
        return "", False
    status, category = result.get("status"), result.get("category")
    if status in {"completed", "succeeded"} and category in {"healthy", "quarantine", "delete"}:
        label = {"accept": "Parity baseline updated", "repair": "Repaired and verified", "restore": "Restored and verified",
                 "quarantine": "Moved to quarantine", "delete": "Source deleted"}.get(action, "Verified against parity")
        return ("Verified healthy and kept in place" if action == "quarantine" and category == "healthy" else label), True
    if status in {"running", "pending"}:
        return ("Recovery running" if status == "running" else "Queued for recovery"), False
    if failure := result.get("failure"):
        return "Latest attempt · " + FAILURE_LABELS.get(failure, "Inspect recovery activity before retrying."), False
    if category in FINDING_LABELS:
        return "Latest check · " + FINDING_LABELS[category], False
    return "", False


def render_status(status: dict) -> str:
    escape = html.escape
    body = '<section aria-labelledby="recovery-status">' + render_heading("Recovery activity", "maintenance", heading_id="recovery-status")
    if reason := unavailable_reason(status):
        body += f'<p class="data-notice" role="status">{escape(reason)}</p>'
    latest = status.get("latest", {})
    if not latest and not unavailable_reason(status):
        body += '<p class="data-notice">No recovery jobs recorded. Select an action from Scrub findings to get started.</p>'
    if latest:
        parameters = latest.get("parameters", {})
        label = DATA_ACTIONS.get(parameters.get("action"), ("Recovery job", ""))[0]
        result = latest.get("status", "unavailable")
        tone = {"succeeded": "success", "findings": "warning", "failed": "error", "interrupted": "error"}.get(result, "")
        if result == "failed" and any(item.get("status") == "completed" for item in latest.get("items", [])):
            result, tone = "partially completed", "warning"
        badge_class = "badge" + (" " + tone if tone else "")
        body += f'<article class="event"><h3>{escape(label)}</h3><p><span class="{badge_class}">{escape(result)}</span></p>' + _task_context(parameters)
        item_failures = set()
        if "items" in parameters:
            outcomes = {item["index"]: item for item in latest.get("items", []) if type(item.get("index")) is int}
            states = ("pending", "running", "completed", "skipped", "failed", "unresolved")
            counts = dict.fromkeys(states, 0)
            for index in range(len(parameters["items"])):
                state = outcomes.get(index, {}).get("status", "unresolved")
                counts[state if state in counts else "unresolved"] += 1
            summary = ' · '.join(f'{counts[state]} {state}' for state in states if counts[state])
            body += f'<p><strong>{len(parameters["items"])} reviewed files</strong>: {summary}.</p>'
            body += '<p>Completed means the action finished; verification can still report damage. Unresolved means the result needs inspection.</p>'
            if parameters.get("action") == "quarantine":
                body += '<p>Healthy files remain in place. Changed files are verified before quarantine; inconclusive checks are skipped and show their latest classification.</p>'
            body += '<ol aria-label="Per-file outcomes">'
            for index, item in enumerate(parameters["items"]):
                outcome = outcomes.get(index, {})
                state = outcome.get("status", "unresolved")
                if state not in counts:
                    state = "unresolved"
                body += f'<li><strong>{escape(item["file"])}</strong>: {escape(state)}'
                if category := outcome.get("category"):
                    body += ' · ' + escape(category.replace("_", " "))
                    if parameters.get("action") == "quarantine" and state == "completed":
                        if category == "healthy":
                            body += '<p>Verified healthy; kept in place.</p>'
                        elif category == "quarantine":
                            body += '<p>Moved into private quarantine; parity and mirror protection retained.</p>'
                if failure := outcome.get("failure"):
                    item_failures.add(failure)
                    body += '<p>' + escape(FAILURE_LABELS.get(failure, "Inspect before retrying.")) + '</p>'
                body += '</li>'
            body += '</ol><p>Partial or interrupted batches are never replayed. Inspect unresolved items; individually review remaining files before retrying.</p>'
        else:
            body += _targets(parameters)
        body += f'<p class="event-meta">Started: {_timestamp(latest.get("started"))} · Finished: {_timestamp(latest.get("finished")) if latest.get("finished") is not None else "Not recorded"}</p>'
        if category := latest.get("category"):
            body += f'<p>Recorded result: {escape(category.replace("_", " "))}</p>'
        failure = latest.get("failure")
        if failure and failure not in item_failures:
            body += f'<p>{escape(FAILURE_LABELS.get(failure, "Inspect the worker and scrub report before retrying."))}</p>'
        if result == "running":
            href = escape(findings_url(parameters, "recovery-status"), quote=True)
            body += f'<p><a href="{href}">Refresh recovery result</a></p>'
        elif result == "succeeded":
            body += '<p>Check the recorded result above. The findings list can lag behind until the next snapshot export.</p>'
        body += '</article>'
    return body + '</section>'
