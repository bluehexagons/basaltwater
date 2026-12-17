"""Storage cleanup using the panel account and Basaltwater's existing guards."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import os
import re
import secrets
from threading import Lock, Thread
import time

from common.service_tools import web_panel_maintenance
from common.service_tools.web_panel_refresh import render_log_time, state_region
from common.service_tools.web_panel_storage_usage import STYLE as USAGE_STYLE, _escape, _size, storage_sections
from common.service_tools.web_panel_templates import render_document
from lib.agent_generated_cleanup import generated_cleanup
from lib.agent_project_cleanup import read_cleanup_policy
from lib.agent_storage_inventory import SESSION_AGE_DAYS, inspect_session_storage


URL = "/storage?view=cleanup"
ACTION = "/actions/storage-cleanup"
REVIEW_SECONDS = 300
CONFIRMATION = "REMOVE OUTPUT"
RUNNING_LABELS = {"inspect": "Inspecting cleanup candidates", "preview": "Checking selected output",
                  "apply": "Removing reviewed output", "managed": "Requesting managed cleanup"}
STYLE = """
.cleanup-section {margin:20px 0;padding:20px;border:1px solid var(--divider);border-radius:12px;background:var(--panel);font-size:.9375rem}
.cleanup-section h2,.cleanup-section h3 {margin-top:0}
.cleanup-section code {overflow-wrap:anywhere}
.cleanup-controls {display:flex;align-items:end;flex-wrap:wrap;gap:12px 18px;margin:12px 0}
.cleanup-controls form {margin:0;min-width:0}
.cleanup-controls a {display:inline-flex;align-items:center;min-height:44px}
.cleanup-controls :is(button,input,select) {min-height:44px;margin:0}
.cleanup-controls select {max-width:100%}
.cleanup-controls label {display:grid;gap:6px;min-width:0}
.cleanup-project {padding:12px 0;border-top:1px solid var(--divider)}
.cleanup-project > summary,.cleanup-section > details > summary {cursor:pointer;font-weight:650;min-height:44px;padding:10px 0;overflow-wrap:anywhere}
.cleanup-rule {margin:12px 0;padding-left:14px;border-left:2px solid var(--line)}
.cleanup-paths {display:grid;gap:6px;padding-left:20px}
.cleanup-ranges {display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,9rem),1fr));gap:12px 18px;margin:10px 0}
.cleanup-ranges dt {color:var(--muted);font-size:.85rem}
.cleanup-ranges dd {margin:4px 0;font-weight:650;font-variant-numeric:tabular-nums}
.cleanup-review {border-left:4px solid var(--warning)}
.cleanup-review.complete {border-left-color:var(--ok)}
.cleanup-review.failed {border-left-color:var(--bad)}
.cleanup-arm {display:flex;align-items:end;flex-wrap:wrap;gap:12px}
.cleanup-arm label {font-size:.9rem;font-weight:650;width:16rem;max-width:100%}
.cleanup-arm input {width:100%;min-width:0;font:inherit;padding:8px 12px;background:var(--bg);color:var(--text);border:1px solid var(--line);border-radius:8px}
.cleanup-arm button {background:var(--bad);color:var(--panel)}
.cleanup-controls button[value=cancel] {background:var(--panel);border:1px solid var(--line);color:var(--text)}
.cleanup-section .cleanup-controls {margin-bottom:0}
.cleanup-review .cleanup-paths {list-style:none;padding:12px;background:var(--bg);border-radius:8px}
.cleanup-review .cleanup-paths li {display:flex;flex-wrap:wrap;justify-content:space-between;gap:6px 16px}
.cleanup-review .cleanup-paths strong {font-variant-numeric:tabular-nums}
.cleanup-arm button:not(:disabled):hover,.cleanup-controls button[value=cancel]:hover {background:var(--text);color:var(--panel)}
@media(max-width:650px) {.cleanup-section {padding:16px}.cleanup-controls form button {white-space:normal}
.cleanup-review .cleanup-controls form,.cleanup-arm label {flex:1 1 100%}.cleanup-review button {width:100%}}
"""


def _selection(repository: str, rule: str) -> str:
    return hashlib.sha256(os.fsencode(repository) + b"\0" + rule.encode("ascii")).hexdigest()


def inspect_cleanup(home: str, report: dict | None) -> dict:
    """Read policies only for owned checkouts discovered by the Storage diagnostic."""
    projects = []
    repositories = os.path.join(home, "repos")
    rows = (report or {}).get("projects", [])
    for row in sorted(rows, key=lambda row: (-row["allocated_bytes"], row["label"])):
        path = row["path"]
        if os.path.dirname(path) != repositories or os.path.normpath(path) != path:
            continue
        try:
            if os.lstat(path).st_uid != os.geteuid():
                continue
            policy = read_cleanup_policy(path)
        except (OSError, ValueError):
            projects.append({"path": path, "label": row["label"], "error": "Cleanup policy unavailable or invalid."})
            continue
        if policy is None:
            continue
        rules = [{**rule, "id": _selection(path, rule["name"])} for rule in policy["rules"]
                 if rule["strategy"] == "generated"]
        projects.append({"path": path, "label": row["label"], "bytes": row["allocated_bytes"],
                         "complete": row["complete"], "rules": rules})
    return {"projects": projects, "report_at": (report or {}).get("generated_at"),
            "sessions": inspect_session_storage(home),
            "inspected_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def parse_cleanup_action(values: dict[str, list[str]]) -> dict[str, str]:
    if any(len(entries) != 1 for entries in values.values()):
        raise ValueError("Invalid cleanup request")
    fields = {key: entries[0] for key, entries in values.items() if key != "csrf"}
    command = fields.get("command")
    required = {"inspect": set(), "preview": {"selection"}, "apply": {"ticket", "confirmation"}, "cancel": {"ticket"},
                "managed": set()}.get(command)
    if required is None or set(fields) != required | {"command"}:
        raise ValueError("Invalid cleanup request")
    if command == "preview" and not re.fullmatch(r"[a-f0-9]{64}", fields["selection"]):
        raise ValueError("Invalid cleanup selection")
    if command in {"apply", "cancel"} and not re.fullmatch(r"[a-f0-9]{32}", fields["ticket"]):
        raise ValueError("Invalid cleanup review. Preview the rule again.")
    if command == "apply" and fields["confirmation"] != CONFIRMATION:
        raise ValueError(f"Type {CONFIRMATION} to confirm this cleanup.")
    return fields


class StorageCleanup:
    """One worker, one result and one expiring, single-use review per panel."""

    def __init__(self, home: str) -> None:
        self.home = home
        self._lock = Lock()
        self._review_deadline = 0.0
        self._state = {"running": None, "inventory": None, "result": None,
                       "started_at": None, "finished_at": None}

    def snapshot(self) -> dict:
        with self._lock:
            result = deepcopy(self._state)
            if result["result"] and time.monotonic() >= self._review_deadline:
                result["result"].pop("ticket", None)
            return result

    def status_summary(self) -> dict:
        """Expose only operation status and timestamps, without any review data."""
        with self._lock:
            return {"state": self._status(self._state), "operation": self._state["running"],
                    "started_at": self._state["started_at"], "finished_at": self._state["finished_at"]}

    @staticmethod
    def _status(snapshot: dict) -> str:
        if snapshot["running"]:
            return "running"
        if "error" in (snapshot["result"] or {}):
            return "failed"
        return "complete" if snapshot["finished_at"] else "idle"

    def start(self, fields: dict[str, str], *, diagnostics, managed: bool = False) -> None:
        command = fields["command"]
        with self._lock:
            if self._state["running"]:
                raise ValueError("Cleanup is busy. Refresh status before starting another action.")
            previous = self._state["result"] or {}
            if command == "inspect":
                args = (diagnostics.snapshot().get("report"),)
            elif command == "preview":
                inventory = self._state["inventory"] or {}
                target = next(((project["path"], rule["name"]) for project in inventory.get("projects", [])
                               for rule in project.get("rules", []) if rule["id"] == fields["selection"]), None)
                if target is None:
                    raise ValueError("This selection is unavailable. Inspect cleanup candidates again.")
                args = (*target, None)
            elif command in {"apply", "cancel"}:
                if previous.get("ticket") != fields["ticket"] or time.monotonic() >= self._review_deadline:
                    raise ValueError("This review expired or was already used. Preview the rule again.")
                if command == "cancel":
                    self._review_deadline = 0
                    self._state.update(result={"kind": "cancel"}, started_at=None, finished_at=time.time())
                    return
                args = (*previous["target"], previous["revision"])
            else:
                if not managed:
                    raise ValueError("Managed cleanup is unavailable on this host.")
                args = ()
            self._review_deadline = 0
            self._state.update(running=command, result=None, started_at=time.time(), finished_at=None)
            try:
                Thread(name="storage-cleanup", target=self._run, args=(command, args), daemon=True).start()
            except RuntimeError:
                self._state.update(running=None, finished_at=time.time(),
                                   result={"error": "Could not start the cleanup worker. Try again."})
                raise

    def _run(self, command: str, args: tuple) -> None:
        try:
            if command == "inspect":
                inventory = inspect_cleanup(self.home, args[0])
                with self._lock:
                    self._state.update(running=None, inventory=inventory, finished_at=time.time())
                return
            if command == "managed":
                web_panel_maintenance.request_check(cleanup=True)
                result = {"kind": "managed"}
            else:
                project, rule, revision = args
                outcome = generated_cleanup(project, rule, apply=command == "apply", expected_revision=revision)
                result = {"kind": command, "target": (project, rule), **outcome}
                if command == "preview" and outcome["ok"] and any(
                        item["status"] == "measured" for item in outcome["items"]):
                    result["ticket"] = secrets.token_hex(16)
        except (OSError, RuntimeError, ValueError):
            message = ("Cleanup outcome could not be confirmed. Inspect the targets before retrying."
                       if command in {"apply", "managed"} else "Inspection failed. Check local access and try again.")
            result = {"error": message}
        with self._lock:
            if "ticket" in result:
                self._review_deadline = time.monotonic() + REVIEW_SECONDS
                result["expires_at"] = datetime.fromtimestamp(time.time() + REVIEW_SECONDS, timezone.utc).isoformat()
            self._state.update(running=None, result=result, finished_at=time.time())


def _form(csrf: str, command: str, label: str, *, fields: str = "", disabled: bool = False,
          form_class: str = "") -> str:
    return (f'<form method="post" action="{ACTION}" class="{form_class}">'
            f'<input type="hidden" name="csrf" value="{_escape(csrf)}">{fields}'
            f'<button name="command" value="{command}"{" disabled" if disabled else ""}>{label}</button></form>')


def _sessions(report: dict) -> str:
    rows = []
    for row in report["transcripts"]:
        unavailable = row["status"] in {"unavailable", "absent"}
        def size(value: int) -> str:
            if unavailable:
                return {"unavailable": "Unavailable", "absent": "Not present"}[row["status"]]
            return ("≥ " if row["issues"] else "") + _size(value)

        ages = "".join(f'<div><dt>Over {days} days</dt><dd>{size(row["age_bytes"][days])}</dd></div>'
                       for days in SESSION_AGE_DAYS)
        rows.append(f'<div class="cleanup-project"><strong>{row["label"]}</strong><dl class="cleanup-ranges">'
                    f'<div><dt>Total allocated</dt><dd>{size(row["allocated_bytes"])}</dd></div>{ages}</dl></div>')
    state = report["state_bytes"]
    state_size = "Unavailable" if state is None else ("≥ " if report["partial"] else "") + _size(state)
    coverage = '<p class="storage-footnote">Some paths could not be fully inspected.</p>' if report["partial"] else ""
    return ("".join(rows) + f'<p>Codex, T3, and Antigravity state databases and sidecars · <strong>{state_size}</strong></p>' + coverage
            + '<p class="storage-footnote">Age uses file modification time. The cutoffs overlap and show observed usage. '
              'Review pinned threads, scheduled work and resume links in the owning app before retiring any sessions.</p>')


def _projects(inventory: dict, csrf: str, running: bool) -> str:
    if not inventory["report_at"]:
        return ('<p>Run the <a href="/storage?view=projects">Storage diagnostic</a> first to discover projects, '
                'then inspect cleanup candidates again.</p>')
    rows = []
    for project in inventory["projects"]:
        path = _escape(project["path"])
        rules = []
        for rule in project.get("rules", []):
            paths = "".join(f'<li><code>{_escape(relative)}</code></li>' for relative in rule["paths"])
            selection = f'<input type="hidden" name="selection" value="{rule["id"]}">'
            preview = _form(csrf, "preview", "Preview removal", fields=selection, disabled=running)
            rules.append(f'<div class="cleanup-rule"><strong>{_escape(rule["name"])}</strong>'
                         f'<p>{_escape(rule["instructions"])}</p><ul class="cleanup-paths">{paths}</ul>'
                         f'<div class="cleanup-controls">{preview}</div></div>')
        if "error" in project:
            detail = f'<p>{_escape(project["error"])}</p>'
        else:
            size = ("≥ " if not project["complete"] else "") + _size(project["bytes"])
            detail = f'<p class="storage-footnote">{size} used in the Storage report</p>'
            detail += "".join(rules) or '<p>No built-in generated-output rules.</p>'
        rows.append(f'<details class="cleanup-project"><summary>{_escape(project["label"])}</summary>'
                    f'<p><code>{path}</code></p>{detail}</details>')
    return (f'<p class="storage-footnote">Based on the <a href="/storage?view=projects">project report</a> from '
            f'{render_log_time(inventory["report_at"], compact=True)}.</p>' + ("".join(rows) or
            '<p>No discovered projects declare cleanup policies visible to this account.</p>'))


def _result_paths(result: dict) -> str:
    removed = set(result.get("removed", []))
    rows = []
    for item in result["items"]:
        if item["path"] in removed:
            label = f'Removed · {_size(item["allocated_bytes"])} before cleanup'
        elif item["status"] == "absent":
            label = "Not present at inspection"
        elif result["kind"] == "preview":
            label = _size(item["allocated_bytes"])
        elif result.get("effect") == "none":
            label = "Not removed"
        else:
            label = "Removal unconfirmed"
        rows.append(f'<li><code>{_escape(item["path"])}</code><strong>{label}</strong></li>')
    return f'<ul class="cleanup-paths">{"".join(rows)}</ul>' if rows else ""


def _result(result: dict, csrf: str) -> str:
    kind = result.get("kind")
    if kind == "cancel":
        return '<p class="storage-status" role="status">Review cancelled. No files were removed.</p>'
    if kind == "managed":
        return ('<div class="storage-status" role="status"><strong>Managed cleanup requested</strong>'
                '<p>Check <a href="/jobs?load=1">Scheduled jobs</a> for execution and results. '
                'Once the jobs finish, <a href="/storage#storage-scan">measure available space again</a>.</p></div>')
    if kind not in {"preview", "apply"}:
        return f'<div class="storage-status failed" role="alert">{_escape(result["error"])}</div>'
    project, rule = result["target"]
    review = ""
    if result.get("ticket"):
        ticket = f'<input type="hidden" name="ticket" value="{result["ticket"]}">'
        fields = (ticket + f'<label>Type {CONFIRMATION}<input name="confirmation" aria-describedby="removal-notice" '
                  f'autocomplete="off" spellcheck="false" required maxlength="{len(CONFIRMATION)}"></label>')
        apply_form = _form(csrf, "apply", "Remove reviewed output", fields=fields, form_class="cleanup-arm")
        cancel = _form(csrf, "cancel", "Cancel review", fields=ticket)
        review = ('<p id="removal-notice">Nothing has been removed. Confirm only if builds, reviews and previews '
                  'no longer need these paths.</p>'
                  f'<p class="storage-footnote">Review expires at {render_log_time(result["expires_at"], compact=True)}.</p>'
                  f'<div class="cleanup-controls">{apply_form}{cancel}</div>')
    elif kind == "preview" and result["ok"]:
        review = ('<p>Review expired. Preview the rule again.</p>' if any(
            item["status"] == "measured" for item in result["items"]) else '<p>The selected directories are absent.</p>')
    warning = "".join(f'<p class="storage-footnote">{_escape(item)}</p>' for item in result.get("coverage", []))
    if not result["ok"]:
        heading = "Cleanup could not be completed" if kind == "apply" else "Preview refused"
        message = f'<p role="alert">{_escape(result["error"])}</p>'
        if result.get("effect") == "partial":
            heading = "Some output was removed"
            message += '<p>Cleanup stopped before it finished. Inspect the paths before retrying.</p>'
        elif result.get("effect") == "unknown":
            message += '<p>Inspect the paths before retrying. Some changes may have occurred.</p>'
        elif kind == "apply" and result.get("effect") == "none":
            message += '<p>No files were removed. Preview the rule again before retrying.</p>'
        if result.get("recovery_path"):
            message += f'<p>Retained for recovery at <code>{_escape(result["recovery_path"])}</code>.</p>'
    elif kind == "apply":
        heading = "Generated output removed" if result.get("removed") else "No files were removed"
        message = '<p><a href="/storage?view=projects">Run another Storage diagnostic</a> to measure current available space.</p>'
    else:
        heading = "Review generated output"
        message = ""
    tone = "failed" if not result["ok"] else "complete" if kind == "apply" else "pending"
    return (f'<section class="cleanup-section cleanup-review {tone}" aria-labelledby="cleanup-result">'
            f'<h2 id="cleanup-result">{heading}</h2><p><code>{_escape(project)}</code> · {_escape(rule)}</p>'
            f'{message}{_result_paths(result)}{warning}{review}</section>')


def render_storage_cleanup(state, base_style: str, *, error: str = "") -> str:
    snapshot = state.storage_cleanup.snapshot()
    inventory = snapshot["inventory"]
    running = bool(snapshot["running"])
    csrf = state.csrf_token
    features = state.features()
    controls = _form(csrf, "inspect", "Inspect cleanup candidates", disabled=running)
    phase = StorageCleanup._status(snapshot)
    label = RUNNING_LABELS[snapshot["running"]] if running else {
        "idle": "Ready to inspect", "complete": "Results available", "failed": "Cleanup action needs attention",
    }[phase]
    loaded = snapshot["finished_at"]
    status = state_region(state, "storage-cleanup", "Cleanup progress",
                          f'<p class="panel-summary" data-panel-summary>{label}</p>'
                          '<span data-panel-elapsed hidden></span>'
                          f'<a href="{URL}" data-panel-results data-loaded-at="{loaded if loaded is not None else ""}" '
                          'hidden>Load latest cleanup results</a>')
    if error:
        status += f'<p class="storage-status failed" role="alert" tabindex="-1" autofocus>{_escape(error)}</p>'
    if running:
        status += '<noscript><p>Use Reload cleanup to check progress and see the result.</p></noscript>'
    if snapshot["result"]:
        status += _result(snapshot["result"], csrf)
    if inventory:
        sessions = _sessions(inventory["sessions"])
        projects = _projects(inventory, csrf, running)
        timestamp = f'<p class="storage-footnote">Inspected at {render_log_time(inventory["inspected_at"], compact=True)}.</p>'
    else:
        sessions = '<p>Inspect to measure saved transcripts, archived sessions and protected application state.</p>'
        projects = '<p>Inspect to load cleanup policies for projects found in the latest Storage diagnostic.</p>'
        timestamp = ""
    if features.maintenance:
        managed = ('<p>Run the installed package, log, temporary-file and user-cache jobs once under the current '
                   'maintenance policy. This can include APT autoremove where configured.</p><details>'
                   '<summary>Run managed cleanup once</summary><div class="cleanup-controls">'
                   + _form(csrf, "managed", "Request managed cleanup", disabled=running)
                   + '<a href="/jobs">Scheduled jobs</a><a href="/maintenance-agent">Maintenance settings</a></div></details>')
    else:
        managed = '<p>Managed housekeeping is unavailable on this host. <a href="/jobs">View installed jobs</a>.</p>'
    if features.prompts:
        managed += '<p><a href="/agents?template=storage">Prepare a read-only storage review task</a></p>'
    guide = ('<p>Inspection measures session storage and checks project cleanup policies. '
             'Preview the exact output paths before confirming removal.</p>'
             if not inventory else '')
    content = (storage_sections(cleanup=True) + '<section aria-labelledby="cleanup-start">'
               '<h2 id="cleanup-start" tabindex="-1">Cleanup</h2>'
               f'{guide}<div class="cleanup-controls">{controls}<a href="{URL}">Reload cleanup</a></div>'
               f'{status}</section><nav class="catalog-nav" aria-label="Cleanup sections">'
               '<a href="#project-output">Project output</a><a href="#sessions">Session storage</a>'
               '<a href="#managed-jobs">Managed jobs</a></nav>'
               f'<section class="cleanup-section"><h2 id="project-output" tabindex="-1">Generated project output</h2>{projects}</section>'
               f'<section class="cleanup-section"><h2 id="sessions" tabindex="-1">Session storage</h2>{timestamp}{sessions}</section>'
               f'<section class="cleanup-section"><h2 id="managed-jobs" tabindex="-1">Managed cleanup jobs</h2>{managed}</section>')
    header = f'<header class="dashboard-header"><div><p class="eyebrow">Inspect</p><h1>Storage</h1><p class="meta">{_escape(state.manifest["host"])}</p></div></header>'
    return render_document(client="live", title="Storage · Cleanup", style=base_style + USAGE_STYLE + STYLE, header=header,
                           content=content, navigation=state.navigation("storage"),
                           footer='<footer><a href="#cleanup-start">↑ Back to cleanup controls</a></footer>')
