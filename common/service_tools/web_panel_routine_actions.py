"""Routine editors and single-use reviews for independently approved workers."""

from __future__ import annotations

import html
import secrets
import threading
import time
from urllib.parse import urlencode

from common.service_tools import web_panel_storage as storage
from common.service_tools.web_panel_admin import _review_url, _timestamp
from common.service_tools.web_panel_templates import render_heading
from lib.privilege_client import exchange
from lib.samba_accounts import HEX_ID, HEX_REVISION
from lib.task_utils import MAX_RESTORE_POINTS, VALID_FREQUENCIES, BackupOptions, parse_backup_options
from lib.storage_routines import (
    SPEC_FIELDS, configured_routines, routine_effect, routine_identity, routine_label,
    validate_routine_action, validate_routine_snapshot,
)

KINDS = {"backup": "Backup", "sync": "Sync mirror", "scrub": "Scrub task"}
ROUTINE_TEMPLATES = {
    "daily-sync": {"kind": "sync", "interval": "daily", "title": "Daily sync",
                   "description": "Mirror a working directory to another disk each day."},
    "weekly-backup": {"kind": "backup", "interval": "weekly", "title": "Weekly backup", "keep": "4",
                      "description": "Keep four weekly restore points on a separate disk. Unchanged files take no extra space."},
    "weekly-scrub": {"kind": "scrub", "interval": "weekly", "redundancy": "10%", "title": "Weekly integrity check",
                     "description": "Verify files weekly with 10% repair parity, maintained daily when active."},
    "monthly-scrub": {"kind": "scrub", "interval": "monthly", "redundancy": "10%", "title": "Monthly archive check",
                      "description": "Verify a larger, rarely changed archive monthly with 10% repair parity."},
}
FAILURES = {
    "storage_busy": "Another storage or setup operation owns the lock. Inspect its status before preparing a new request.",
    "setup_recovery_required": "An unfinished setup operation needs administrator recovery before storage work can continue.",
    "review_changed": "The saved configuration or pause controls changed. Refresh the export and review the current routine again.",
    "tools_unavailable": "Required tools are missing. Use controller setup to provision rsync and unshare for mirrors, or PAR2 for scrubs, then prepare a new review.",
    "execution_rejected": "Execution was refused by the current configuration, mounts or integrity guards. Inspect storage job logs.",
    "routine_failed": "The operation failed. Inspect storage job logs, mount availability and any setup recovery guard before retrying.",
    "job_interrupted": "The worker stopped without a completed result. Inspect actual files, history and any setup recovery guard before retrying.",
}


def view_for(kind: str) -> str:
    return "scrubs" if kind == "scrub" else "routines"


def editor_url(kind: str, identifier: str = "") -> str:
    return "/shares-data?" + urlencode({"view": view_for(kind), **({"routine": identifier} if identifier else {"form": kind})})


def template_url(key: str) -> str:
    template = ROUTINE_TEMPLATES[key]
    return editor_url(template["kind"]) + "&" + urlencode({"template": key}) + "#routine-editor"


def unavailable_reason(status: dict) -> str:
    if status.get("error"):
        return status["error"]
    if not status.get("available"):
        return "Routine controls are unavailable. Check or update the privilege approval service."
    if status.get("blocked"):
        return "Setup recovery must finish before routine changes or runs. Inspect the setup operation marker through the administrator command line."
    if status.get("unit_state") not in {"inactive", "failed"} or status.get("other_active"):
        return "A data worker is running. Refresh its status after it finishes."
    if status.get("outstanding") or any(row.get("state") in {"pending", "approved", "executing"} for row in status.get("requests", [])):
        return "Review or cancel the outstanding data request before another routine change or run."
    return ""


def parse_fields(values: dict[str, list[str]], action: str) -> dict[str, str]:
    """Reject unknown, repeated and oversized fields before preparing a review."""
    if any(len(entries) != 1 for entries in values.values()):
        raise ValueError("Invalid routine fields")
    fields = {key: entries[0] for key, entries in values.items() if key != "csrf"}
    if action == "review":
        expected = {"op", "kind", "original", "revision"}
        if fields.get("op") == "save":
            expected |= {"first", "second", "interval", "paused"}
            expected |= {"scrub": {"redundancy"}, "backup": {"keep", "git"}}.get(fields.get("kind", ""), set())
        if (set(fields) != expected or fields.get("op") not in {"save", "remove", "pause", "resume", "run"}
                or fields.get("kind") not in KINDS):
            raise ValueError("Invalid routine action")
        for key, value in fields.items():
            limit = 512 if key in {"first", "second"} else 64
            if len(value) > limit or any(ord(character) < 32 or ord(character) == 127 for character in value):
                raise ValueError("Invalid routine field length or characters")
    else:
        expected = {"ticket", "confirmation", "view"} if action == "submit" else {"id", "view"}
        if set(fields) != expected or fields["view"] not in {"routines", "scrubs"} or any(len(value) > 128 for value in fields.values()):
            raise ValueError("Invalid routine request")
    return fields


def _backup_fields(fields: dict[str, str]) -> list[str]:
    """Turn the backup form into declaration options."""
    keep, git = fields["keep"].strip() or "0", fields["git"]
    if not keep.isascii() or not keep.isdecimal() or int(keep) > MAX_RESTORE_POINTS or git not in {"0", "1"}:
        raise ValueError(f"Choose 0 to {MAX_RESTORE_POINTS} restore points and whether to copy .git directories")
    return BackupOptions(int(keep), git == "1").fields()


def kept_copies(keep: int) -> str:
    return f"{keep} dated restore point{'s' if keep != 1 else ''}" if keep else "One mirror, no earlier versions"


def confirmation_for(value: dict) -> str:
    return {"Run routine once": "RUN ROUTINE", "Remove routine": "REMOVE ROUTINE", "Create routine": "SAVE ROUTINE",
            "Update routine": "SAVE ROUTINE", "Pause routine": "PAUSE ROUTINE", "Resume routine": "RESUME ROUTINE"}[routine_label(value)]


class PanelRoutines:
    def __init__(self, admin) -> None:
        self.admin = admin
        self.lock = threading.Lock()
        self.tickets: dict[str, tuple[dict, float]] = {}

    def snapshot(self) -> dict:
        if not self.admin.approval_url:
            return {"error": "Routine approvals are disabled. Re-enable the panel approval service with --privilege-broker."}
        try:
            value = exchange({"action": "routine-status"})
            if (any(type(value.get(key)) is not bool for key in ("available", "blocked", "outstanding", "other_active"))
                    or not isinstance(value.get("requests"), list) or not isinstance(value.get("latest"), dict)
                    or value.get("unit_state") not in {"active", "activating", "deactivating", "inactive", "failed", "unavailable"}):
                raise ValueError("Invalid routine job status")
            return value
        except (OSError, ValueError, RuntimeError):
            return {"error": "Routine request status is unavailable. Check or update the privilege approval service."}

    def prepare(self, fields: dict[str, str]) -> tuple[str, dict]:
        snapshot = storage.load_storage_snapshot()
        control = validate_routine_snapshot(snapshot.get("routine_management"))
        if not snapshot.get("available") or not control.get("available") or fields["revision"] != control["revision"]:
            raise ValueError("Refresh the current complete routine snapshot before editing")
        original, kind, operation = fields["original"], fields["kind"], fields["op"]
        if original and not HEX_REVISION.fullmatch(original):
            raise ValueError("Invalid selected routine")
        rows = control["routines"]
        before = next((row for row in rows if routine_identity(row["kind"], row["spec"]) == original), None)
        if original and before is None or before and before["kind"] != kind or not original and operation != "save":
            raise ValueError("The selected routine is no longer in this snapshot")
        after = None
        if operation == "save":
            if fields["paused"] not in {"0", "1"}:
                raise ValueError("Choose an active or paused schedule")
            after = {"kind": kind, "paused": fields["paused"] == "1", "spec": [fields["first"], fields["second"],
                *([fields["redundancy"]] if kind == "scrub" else []), fields["interval"],
                *(_backup_fields(fields) if kind == "backup" else [])]}
        elif operation in {"pause", "resume"}:
            after = {**before, "paused": operation == "pause"}
        value = validate_routine_action({"action": "run" if operation == "run" else "change", "before": before,
            "after": after, "revision": fields["revision"], "job_id": secrets.token_hex(16)})
        if operation != "run":
            proposed = [row for row in rows if row is not before] + ([value["after"]] if value["after"] else [])
            saved = {key: [] for key in SPEC_FIELDS.values()}
            for row in proposed:
                saved[SPEC_FIELDS[row["kind"]]].append(row["spec"])
            configured_routines(saved, set())
        with self.lock:
            self.tickets = {key: row for key, row in self.tickets.items() if row[1] > time.monotonic()}
            if len(self.tickets) >= 32:
                self.tickets.pop(next(iter(self.tickets)))
            ticket = secrets.token_urlsafe(32)
            self.tickets[ticket] = value, time.monotonic() + 300
        return ticket, value

    def reviewed(self, ticket: str) -> dict:
        with self.lock:
            saved = self.tickets.get(ticket)
            if saved is None or saved[1] <= time.monotonic():
                self.tickets.pop(ticket, None)
                raise ValueError("This routine review expired or was already submitted")
            return saved[0]

    def submit(self, ticket: str, confirmation: str) -> None:
        value = self.reviewed(ticket)
        if confirmation != confirmation_for(value):
            raise ValueError("Type the exact confirmation shown in the review")
        if reason := unavailable_reason(self.snapshot()):
            raise ValueError(reason)
        # Retain a review after a typo or busy status; consume before crossing
        # the request socket. A lost response must never offer automatic replay.
        with self.lock:
            saved = self.tickets.pop(ticket, None)
        if saved is None or saved[1] <= time.monotonic():
            raise ValueError("This routine review expired or was already submitted")
        exchange({"action": "request", "operation": "data.routine", "parameters": value,
                  "reason": "Shares & Data: " + routine_label(value)})


def row_facts(row: dict) -> str:
    first, second, *rest = row["spec"]
    interval = rest[1] if row["kind"] == "scrub" else rest[0]
    pairs = [("Kind", KINDS[row["kind"]]), ("Scrub root" if row["kind"] == "scrub" else "Source", first),
             ("Parity directory" if row["kind"] == "scrub" else "Destination", second),
             ("Full scan interval" if row["kind"] == "scrub" else "Interval", interval),
             ("Schedule", "Paused" if row["paused"] else "Active")]
    if row["kind"] == "scrub":
        pairs.append(("Redundancy", rest[0]))
    elif row["kind"] == "backup":
        options = parse_backup_options(rest[1:])
        pairs += [("Keeps", kept_copies(options.keep)), (".git directories", "Copied" if options.include_git else "Skipped")]
    return '<dl class="job-facts">' + ''.join(f'<div><dt>{label}</dt><dd>{html.escape(text)}</dd></div>' for label, text in pairs) + '</dl>'


def render_draft(fields: dict) -> str:
    scrub = fields["kind"] == "scrub"
    pairs = [("Kind", KINDS[fields["kind"]]), ("Scrub root" if scrub else "Source", fields["first"]),
             ("Parity directory" if scrub else "Destination", fields["second"]),
             ("Full scan interval" if scrub else "Interval", fields["interval"]),
             ("Schedule", {"1": "Paused", "0": "Active"}.get(fields["paused"], fields["paused"]))]
    if scrub:
        pairs.append(("Redundancy", fields["redundancy"]))
    elif fields["kind"] == "backup":
        pairs += [("Restore points to keep", fields["keep"]), (".git directories", "Copied" if fields["git"] == "1" else "Skipped")]
    return ('<section class="event" aria-labelledby="routine-draft">'
            + render_heading("Unsaved routine draft", "data", heading_id="routine-draft")
            + '<p>Editing is unavailable or the snapshot changed. Copy this draft, refresh and review the current routine before editing again.</p>'
            + '<dl class="job-facts">' + ''.join(f'<div><dt>{label}</dt><dd>{html.escape(text)}</dd></div>' for label, text in pairs)
            + '</dl></section>')


def render_editor(control: dict, query: dict, csrf: str, submitted: dict | None = None) -> str:
    if submitted is not None and submitted["revision"] != control["revision"]:
        return render_draft(submitted)
    rows = control["routines"]
    selected = next((row for row in rows if routine_identity(row["kind"], row["spec"]) == query.get("routine")), None)
    if query.get("routine") and (selected is None or view_for(selected["kind"]) != query.get("view")):
        if submitted is not None:
            return render_draft(submitted)
        return '<p class="event" role="alert">That routine is no longer in this view. Refresh the routine list.</p>'
    kind = selected["kind"] if selected else query.get("form")
    if kind not in KINDS:
        kinds = ["scrub"] if query.get("view") == "scrubs" else ["backup", "sync"]
        choices = [f'<a class="refresh-link" href="{html.escape(editor_url(kind), quote=True)}#routine-editor">Add {KINDS[kind].lower()} →</a>' for kind in kinds]
        choices.append('<a class="refresh-link" href="/shares-data#data-setup">Browse paused templates →</a>')
        return '<div class="routine-actions">' + ''.join(choices) + '</div>'
    options = parse_backup_options(selected["spec"][3:]) if selected and kind == "backup" else BackupOptions(keep=7)
    fields = {"first": "", "second": "", "interval": "weekly" if kind == "scrub" else "daily", "paused": "1", "redundancy": "10%",
              "keep": str(options.keep), "git": "1" if options.include_git else "0"}
    if selected:
        fields.update(first=selected["spec"][0], second=selected["spec"][1], paused="1" if selected["paused"] else "0",
                      interval=selected["spec"][3 if kind == "scrub" else 2])
        if kind == "scrub":
            fields["redundancy"] = selected["spec"][2]
    template = ROUTINE_TEMPLATES.get(query.get("template")) if not selected else None
    if template and template["kind"] == kind:
        fields.update({key: template[key] for key in ("interval", "redundancy", "keep") if key in template})
    if submitted:
        fields.update({key: submitted[key] for key in fields if key in submitted})
    escape = html.escape
    original = routine_identity(kind, selected["spec"]) if selected else ""
    first_label, second_label = ("Scrub root", "Parity directory") if kind == "scrub" else ("Source directory", "Destination directory")
    body = '<section class="event" aria-labelledby="routine-editor">' + render_heading(('Edit ' if selected else 'Add ') + KINDS[kind].lower(), "data", heading_id="routine-editor")
    if template:
        body += f'<p class="data-notice">Template: <strong>{escape(template["title"])}</strong>. Choose your directories and review the settings. The new schedule starts paused.</p>'
    body += f'''<form method="post" action="/actions/routines/review" class="data-recovery-form">{csrf}
<input type="hidden" name="op" value="save"><input type="hidden" name="kind" value="{kind}">
<input type="hidden" name="original" value="{original}"><input type="hidden" name="revision" value="{control['revision']}">
<fieldset class="routine-step"><legend>1. Choose directories</legend>
<label for="routine-first">{first_label}</label><input id="routine-first" name="first" required maxlength="512" value="{escape(fields['first'], quote=True)}" placeholder="/srv/data" autocomplete="off">
<label for="routine-second">{second_label}</label><input id="routine-second" name="second" required maxlength="512" value="{escape(fields['second'], quote=True)}" placeholder="{'/srv/parity/data' if kind == 'scrub' else '/mnt/backup/data'}" autocomplete="off">
<p>Use absolute directory paths without a trailing slash or <code>..</code>. Mounts must already be configured and available.</p>'''
    if kind == "scrub":
        body += f'<label for="routine-redundancy">Parity redundancy</label><input id="routine-redundancy" name="redundancy" required maxlength="64" value="{escape(fields["redundancy"], quote=True)}" aria-describedby="routine-parity-help"><p id="routine-parity-help">For example, 10%. Parity uses additional disk space. Choose a separate directory; it cannot contain the scrub root or overlap another parity directory.</p>'
    elif kind == "backup":
        body += f'''<label for="routine-keep">Restore points to keep</label><input id="routine-keep" name="keep" type="number" min="0" max="{MAX_RESTORE_POINTS}" required value="{escape(fields['keep'], quote=True)}" aria-describedby="routine-keep-help">
<p id="routine-keep-help">Each run adds a dated copy and deletes the oldest beyond this number. Unchanged files are shared between copies. Use 0 for a single mirror without earlier versions. Restore points need an empty directory of their own on a Linux filesystem.</p>
<label for="routine-git">.git directories</label><select id="routine-git" name="git"><option value="0"{' selected' if fields['git'] != '1' else ''}>Skip</option><option value="1"{' selected' if fields['git'] == '1' else ''}>Copy</option></select>
<p>Skipped repositories lose commits that were never pushed. A repository copied during a commit can need repair with <code>git fsck</code>.</p>'''
    body += '</fieldset><fieldset class="routine-step"><legend>2. Set the schedule</legend>'
    intervals = ''.join(f'<option value="{frequency}"{" selected" if fields["interval"] == frequency else ""}>{frequency.capitalize()}</option>' for frequency in VALID_FREQUENCIES)
    body += f'''<label for="routine-interval">{'Full scan interval' if kind == 'scrub' else 'Interval'}</label><select id="routine-interval" name="interval" aria-describedby="routine-interval-help">{intervals}</select>
<p id="routine-interval-help">Biweekly means every 14 days; bimonthly means every 60 days. The hourly timer checks which routines are due.{' Active scrubs also maintain parity daily.' if kind == 'scrub' else ''}</p>
<label for="routine-paused">Schedule</label><select id="routine-paused" name="paused"><option value="1"{' selected' if fields['paused'] == '1' else ''}>Paused</option><option value="0"{' selected' if fields['paused'] == '0' else ''}>Active</option></select>
<p>Saving does not run the routine now. {'An active scrub verifies files, attempts staged repair while retaining originals, and maintains parity.' if kind == 'scrub' else 'Mirrors replace and delete destination files to match the source. Restore points keep earlier versions.'} Required tools must be provisioned through controller setup before activation or a manual run.</p>
<p>Keep it paused to test a single run before enabling the schedule.</p></fieldset>
<div class="routine-actions"><button>Review routine change</button><a href="/shares-data?view={view_for(kind)}">Cancel edit</a></div></form></section>'''
    return body


def render_review(manager: PanelRoutines, fields: dict, csrf: str) -> str:
    return render_saved_review(*manager.prepare(fields), csrf)


def render_saved_review(ticket: str, value: dict, csrf: str) -> str:
    escape = html.escape
    label = routine_label(value)
    row = value["after"] or value["before"]
    view = view_for(row["kind"])
    body = '<section class="event data-review" aria-labelledby="routine-review">' + render_heading("Review: " + label, "security", heading_id="routine-review")
    if value["action"] == "run":
        body += row_facts(row)
    else:
        body += '<div class="share-comparison">'
        for title, selected in (("Current", value["before"]), ("Proposed", value["after"])):
            body += f'<div><h3>{title}</h3>' + (row_facts(selected) if selected else '<p>Not configured</p>') + '</div>'
        body += '</div>'
    confirmation = confirmation_for(value)
    body += f'''<p>{escape(routine_effect(value))}</p><p>A changed configuration is rejected. The worker has a six-hour limit. After submitting, open its approval review to approve or deny the exact action. Approval and worker completion are separate steps. Reviews expire after five minutes.</p>
<form method="post" action="/actions/routines/submit" class="data-recovery-form">{csrf}<input type="hidden" name="ticket" value="{escape(ticket, quote=True)}"><input type="hidden" name="view" value="{view}">
<label for="routine-confirm">Type <code>{confirmation}</code> to confirm</label><input id="routine-confirm" name="confirmation" required autocomplete="off"><button>Create routine approval request</button></form>
<a href="/shares-data?view={view}">Cancel review</a></section>'''
    return body


def render_controls(row: dict, revision: str, csrf: str) -> str:
    identifier = routine_identity(row["kind"], row["spec"])
    body = f'<div class="routine-actions"><a class="refresh-link" href="{html.escape(editor_url(row["kind"], identifier), quote=True)}">Edit routine →</a>'
    for operation, label in (("resume" if row["paused"] else "pause", "Resume schedule" if row["paused"] else "Pause schedule"), ("run", "Run once")):
        body += _action_form(row, identifier, revision, csrf, operation, label)
    body += '</div><details><summary>Remove routine</summary><p>Retain files, parity, reports and history. Removing a scrub also removes its findings safeguards for mirrors; pause keeps those protections.</p>'
    return body + _action_form(row, identifier, revision, csrf, "remove", "Review routine removal") + '</details>'


def _action_form(row: dict, identifier: str, revision: str, csrf: str, operation: str, label: str) -> str:
    return f'''<form method="post" action="/actions/routines/review" class="routine-action">{csrf}<input type="hidden" name="op" value="{operation}"><input type="hidden" name="kind" value="{row['kind']}"><input type="hidden" name="original" value="{identifier}"><input type="hidden" name="revision" value="{revision}"><button>{label}</button></form>'''


def history_entry(control: dict, row: dict) -> dict | None:
    history = control.get("history", {})
    if not history.get("available"):
        return None
    return history["routines"].get(routine_identity(row["kind"], row["spec"]))


def render_history(control: dict, row: dict) -> str:
    entry = history_entry(control, row)
    if entry is None:
        return '<p class="data-notice">Routine history unavailable. Configuration and pause state do not establish completion.</p>'
    label = "Scan cadence marker" if row["kind"] == "scrub" else "Last completed copy"
    body = f'<p class="event-meta">{label}: {_timestamp(entry["cadence_at"]) if entry["cadence_at"] is not None else "Not recorded"}</p>'
    if row["kind"] == "scrub":
        body += '<p class="event-meta">A scan cadence marker can record initial deferral. Check Task health for the last recorded full scan.</p>'
        body += f'<p class="event-meta">Last completed parity maintenance: {_timestamp(entry["parity_at"]) if entry["parity_at"] is not None else "Not recorded"}</p>'
    for key, label in (("retry", "Full scan" if row["kind"] == "scrub" else "Copy"), ("parity_retry", "Parity maintenance")):
        if retry := entry[key]:
            body += f'<p class="data-notice">{label} retry delay: {retry["failures"]} consecutive failure(s); failed {_timestamp(retry["failed_at"])}, retry after {_timestamp(retry["retry_after"])}. A run once request overrides this delay.</p>'
    return body


def render_status(status: dict, csrf: str) -> str:
    reason = unavailable_reason(status)
    rows = status.get("requests", [])[:10]
    latest = status.get("latest", {})
    if not rows and not latest and not reason:
        return ""
    escape = html.escape
    body = '<section aria-labelledby="routine-activity">' + render_heading("Routine activity", "maintenance", heading_id="routine-activity")
    if reason:
        body += f'<p class="data-notice" role="status">{escape(reason)}</p>'
    earlier, matched_latest, rendered = False, False, 0
    for request in rows:
        try:
            value = validate_routine_action(request.get("parameters"))
        except (AttributeError, ValueError, TypeError):
            continue
        identifier = request.get("id", "")
        if not isinstance(identifier, str) or not HEX_ID.fullmatch(identifier):
            continue
        if rendered == 1:
            body += '<details><summary>Earlier routine requests</summary>'
            earlier = True
        rendered += 1
        row, state = value["after"] or value["before"], request.get("state", "unavailable")
        body += f'<article class="event"><h3>{escape(routine_label(value))}: {escape(row["spec"][0])}</h3><p>Approval request: <strong>{escape(state)}</strong></p><p class="event-meta">Requested: {_timestamp(request.get("created"))}</p>'
        body += row_facts(row)
        if value["job_id"] == latest.get("job_id"):
            matched_latest = True
            result = latest.get("status", "unavailable")
            body += f'<p>Worker result: <strong>{escape(result)}</strong></p>'
            body += f'<p class="event-meta">Started: {_timestamp(latest.get("started"))} · Finished: {_timestamp(latest.get("finished"))}</p>'
            if result == "succeeded":
                body += ('<p>The selected run completed. Inspect exported history and integrity reports after the next five-minute export.</p>' if value["action"] == "run" else
                         '<p>The reviewed routine selection was saved. No copy or scrub was run by this change. The list updates on the next five-minute export.</p>')
            elif result == "warnings":
                body += '<p>The run completed with repairs or mirror precautions. Inspect storage job logs and the updated integrity report; repaired originals are retained.</p>'
            elif result == "findings":
                body += '<p>The full scan completed with unresolved findings. Browse findings below and inspect each file before choosing recovery.</p>'
            elif result in {"failed", "interrupted"}:
                body += f'<p>{escape(FAILURES.get(latest.get("failure"), FAILURES["routine_failed"]))}</p>'
        elif state in {"dispatched", "failed", "uncertain", "invalidated"}:
            body += '<p>Completion is not established by the current worker record. Inspect the approval, logs and actual routine state before preparing another request.</p>'
        if state in {"dispatched", "failed", "uncertain", "invalidated"}:
            body += '<details><summary>Inspect routine execution over SSH</summary><p>On this host, inspect the shared operation log. The scheduled service journal does not include this selected worker’s output. Correlate entries with this request’s times and paths.</p><pre><code>sudo tail -n 100 /var/log/basaltwater/operations/storage-ops.log</code></pre></details>'
        if url := _review_url(request.get("review_url")):
            body += f'<a class="refresh-link" href="{escape(url, quote=True)}" target="_blank" rel="noopener noreferrer">Open routine approval ↗</a>'
        if state in {"pending", "approved"}:
            body += f'<p class="event-meta">Approval expires: {_timestamp(request.get("expires"))}</p><form method="post" action="/actions/routines/cancel" class="data-recovery-form">{csrf}<input type="hidden" name="id" value="{identifier}"><input type="hidden" name="view" value="{view_for(row["kind"])}"><button>Cancel routine request</button></form>'
        body += '</article>'
    if earlier:
        body += '</details>'
    if latest and not matched_latest:
        result = latest.get("status", "unavailable")
        body += ('<article class="event"><h3>Latest routine worker</h3>'
                 + f'<p>Worker result: <strong>{escape(result)}</strong></p>'
                 + f'<p class="event-meta">Started: {_timestamp(latest.get("started"))} · Finished: {_timestamp(latest.get("finished"))}</p>'
                 + '<p>Approval details are unavailable for this worker record. Inspect storage job logs and current configuration to identify the operation before retrying.</p>')
        if result in {"failed", "interrupted"}:
            body += f'<p>{escape(FAILURES.get(latest.get("failure"), FAILURES["routine_failed"]))}</p>'
        body += '</article>'
    return body + '</section>'
