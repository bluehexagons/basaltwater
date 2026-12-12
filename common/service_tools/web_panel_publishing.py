"""Publishing management in the existing authenticated web panel."""

from __future__ import annotations

from datetime import datetime, timezone
import html
import os
from pathlib import Path
import time
from urllib.parse import quote, urlencode

from common.service_tools.web_panel_credentials import GITHUB_REPOSITORIES
from common.service_tools.web_panel_publishing_navigation import SCREENS, TOOL_SCREENS, href, record_href
from common.service_tools.web_panel_templates import render_document
from lib.diagnostic_redaction import redact_diagnostic_text
from lib.publishing import DestinationExists, editor_link, project_revision, steam_depots, target
from lib.publishing_build_reports import ACTIVE, STALE_AFTER
from lib.publishing_build_status import project_build_sources
from lib.publishing_itch import allow_retry_from_panel, failed_check, queue_check, queue_preview, status_build_id
from lib.publishing_steam import (
    BETA_REVIEW_SECONDS, api_key_saved, check_unknown_beta, prepare_beta, queue_beta, refresh_branches, set_api_key_from_panel,
)
from lib.publishing_steam_preview import queue_steam_preview
from lib.publishing_store import digest, identifier
from lib.validators import validate_steam_account_name


_RECONCILE = {"unknown", "uploaded-unverified"}
_IN_PROGRESS = {"queued", "running"}
_PROVIDERS = {"butler": "itch.io", "steamcmd": "Steam"}
_STEAM_BRANCH_CACHE_SECONDS = 86400
ACCOUNT_STATUS_PATH = "/publishing/account-status"
WORKFLOW_STATUS_PATH = "/publishing/workflow-status"
BUILD_STATUS_PATH = "/publishing/build-status"
IMPORT_PATH = "/publishing/import"
_RUN_STATES = {"queued": "Queued", "running": "In progress", "unknown": "Needs reconciliation",
               "uploaded-unverified": "Upload receipt missing", "uploaded": "Upload recorded",
               "operator-confirmed": "Operator confirmed", "not-submitted": "Not submitted",
               "preflight-failed": "Preflight failed", "processing-failed": "Processing failed · retry allowed",
               "promoted": "Beta promoted", "cancelled": "Cancelled"}
_ITCH_RESULTS = {"current": "This is the current processed build on the channel.",
                 "queued": "This build is queued for processing.", "processing": "This build is processing.",
                 "started": "itch.io reports that this upload has started.", "failed": "itch.io reports that processing failed for this build.",
                 "reported": "itch.io reports this BuildID. Check the channel again for processing status.",
                 "not-reported": "The channel did not report this BuildID as its current or pending build.",
                 "channel-missing": "itch.io did not return this channel."}
_ITCH_HISTORY = {"current": "Processed at last itch.io check", "queued": "Processing queued at last check",
                 "processing": "Processing at last check", "failed": "Processing failed at last check"}
_DRAFT_STATES = {"needs-review": "Needs review", "changes-requested": "Changes requested", "approved": "Approved",
                 "withdrawn": "Withdrawn",
                 "awaiting-editor": "Editor handoff ready", "operator-confirmed": "Publication recorded",
                 "superseded": "Replaced", "stale": "Re-review required", "window-expired": "Handoff window expired"}
_RELEASE_STATES = {"awaiting-steamworks": "Awaiting Steamworks", "prepared-beta": "Awaiting approval",
                   "promotion-queued": "Promotion queued", "verified": "Beta verified", "unknown": "Needs reconciliation"}


def utc_instant(value: str) -> float:
    if not value:
        return 0
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        raise ValueError("Publication time must include a UTC offset or Z")
    return instant.astimezone(timezone.utc).timestamp()


def _escape(value: object) -> str:
    return html.escape(str(value), quote=True)


def _input(name: str, label: str, value: str = "", *, kind: str = "text", required: bool = True, hint: str = "",
           suggestions: str = "", readonly: bool = False) -> str:
    help_text = '<small>' + _escape(hint) + '</small>' if hint else ""
    secret = ' autocomplete="off" spellcheck="false"' if kind == "password" else ""
    choices = f' list="{_escape(suggestions)}"' if suggestions else ""
    attributes = "readonly" if readonly else "required" if required else ""
    return f'<label><span>{_escape(label)}</span>{help_text}<input name="{name}" type="{kind}" value="{_escape(value)}" {attributes}{secret}{choices}></label>'


def _github_repository_field(value: str, *, browse: bool, required: bool = False, opened: bool = False) -> str:
    field = _input("github_repository", "GitHub repository", value, required=required, hint="Paste a GitHub URL or enter owner/repo.")
    if not browse:
        return field
    return f'''<div class="publishing-github-repository">{field}
<details class="publishing-disclosure" data-github-repository-picker="{GITHUB_REPOSITORIES}" hidden{" open" if opened else ""}>
<summary>Browse GitHub repositories</summary>
<div class="publishing-github-picker">
<label>Search repositories<input type="search" data-github-search autocomplete="off" disabled></label>
<label>Matching repositories<select size="5" data-github-results disabled></select></label>
<p data-github-results-status role="status"></p>
<div class="publishing-actions">
<button class="publishing-button primary" type="button" data-github-use disabled>Use selected repository</button>
<button class="publishing-button secondary" type="button" data-github-retry hidden>Reload repositories</button>
</div>
<a href="/credentials#github-token" target="_blank" rel="noopener">Manage GitHub sign-in in a new tab</a>
</div></details></div>'''


def _hidden(name: str, value: str) -> str:
    return f'<input type="hidden" name="{name}" value="{_escape(value)}">'


def _checkbox(name: str, label: str, *, required: bool = False, checked: bool = False) -> str:
    return f'<label class="publishing-checkbox"><input type="checkbox" name="{name}" value="yes" {"required" if required else ""} {"checked" if checked else ""}><span>{_escape(label)}</span></label>'


def _select(name: str, label: str, items: list[tuple[str, str]], *, optional: bool = False, selected: str = "",
            empty_label: str = "None") -> str:
    options = '<option value="">' + _escape(empty_label) + '</option>' if optional else ""
    options += "".join(f'<option value="{_escape(value)}"{" selected" if selected and value == selected else ""}>{_escape(text)}</option>'
                       for value, text in items)
    return f'<label>{_escape(label)}<select name="{name}" {"" if optional else "required"}>{options}</select></label>'


def _fieldset(legend: str, fields: str) -> str:
    return '<fieldset class="publishing-fields"><legend>' + _escape(legend) + '</legend>' + fields + '</fieldset>'


def _disclose(label: str, content: str, *, opened: bool = False) -> str:
    return f'<details class="publishing-disclosure"{" open" if opened else ""}><summary>{_escape(label)}</summary>{content}</details>' if content else ""


def _link(label: str, view: str = "projects", *, style: str = "", **selection: str) -> str:
    css = f' class="publishing-button {style}"' if style else ""
    return f'<a{css} href="{_escape(href(view, **selection))}">{_escape(label)}</a>'


def _panel(title: str, content: str) -> str:
    return f'<section class="publishing-card publishing-screen-card"><h2>{_escape(title)}</h2>{content}</section>'


def _screen_intro(back: str, context: str, actions: list[str]) -> str:
    return ('<div class="publishing-screen-intro"><p class="publishing-breadcrumb">' + back +
            (' <span aria-hidden="true">/</span> ' + context if context else "") + '</p>' +
            ('<div class="publishing-links">' + "".join(actions) + '</div>' if actions else "") + '</div>')


def _publishing_screen(state, page_style: str, title: str, view: str, content: str, *, steam: bool = False) -> str:
    active = view if view in {"builds", "history", "accounts", "releases"} else "tools" if (
        view in TOOL_SCREENS or view == "tools") else "projects"
    tabs = ["projects", "builds", "history", *(["releases"] if steam else []), "accounts", "tools"]
    navigation = '<nav class="publishing-nav" aria-label="Publishing screens">' + "".join(
        f'<a href="{_escape(href(tab))}"' + (' aria-current="page"' if tab == active else "") + f'>{SCREENS[tab]}</a>'
        for tab in tabs
    ) + '</nav>'
    return render_document(title=title + " · Publishing", style=page_style + _STYLE, navigation=state.navigation("publishing"),
                           header='<header class="dashboard-header"><div><p class="eyebrow">Publishing</p><h1>' + _escape(title) + '</h1></div></header>',
                           content='<div class="publishing publishing-screen" data-publishing-screen>' + navigation + content + '</div>',
                           footer="")


def _itch_channel_help() -> str:
    return '<div class="publishing-field-help">' + _disclose("Browser play or download?", (
        '<p><strong>Browser play.</strong> Use a channel such as <code>web</code> and a web export with '
        '<code>index.html</code> at its root. After the first upload, set the project to HTML in itch.io’s '
        'Edit game page and mark that upload as playable in the browser. '
        '<a href="https://itch.io/docs/creators/html5" target="_blank" rel="noopener">itch.io HTML5 guide (new tab)</a></p>'
        '<p><strong>Downloads.</strong> Use channels such as <code>windows</code>, <code>linux</code>, or <code>mac</code> '
        'with a packaged build for each platform. Verify the platform tags in Edit game. An HTML project can also offer downloads. '
        '<a href="https://itch.io/docs/butler/pushing.html#channel-names" target="_blank" rel="noopener">Butler channel guide (new tab)</a></p>'
    )) + '</div>'


def _web_build_check(entry: bool, settings: str) -> str:
    if entry:
        return '<p>Browser build · <code>index.html</code> found at the build root.</p>'
    return ('<p class="status">Browser play needs a lowercase <code>index.html</code> at the build root. '
            'Check the archive or enable <strong>Remove the outer archive folder</strong> in ' + settings + '.</p>')


def _time(value: float) -> str:
    instant = datetime.fromtimestamp(value, timezone.utc)
    return f'<time datetime="{instant.isoformat()}">{instant:%Y-%m-%d %H:%M} UTC</time>'


def _status(label: str, tone: str = "neutral") -> str:
    return f'<span class="publishing-status {tone}">{_escape(label)}</span>'


def _record(title: str, context: str, status: str, tone: str, *, timestamp: float | None = None) -> str:
    time = _time(timestamp) if timestamp is not None else ""
    return (f'<span class="publishing-record"><strong>{_escape(title)}</strong><span>{_escape(context)}</span></span>'
            f'<span class="publishing-record-status">{_status(status, tone)}{time}</span>')


def _record_start(fragment: str, summary: str, *, opened: bool = False) -> str:
    return (f'<details class="publishing-card publishing-record-card" data-publishing-card="{_escape(fragment)}"'
            f'{" open" if opened else ""}>'
            f'<summary class="publishing-summary">{summary}</summary>'
            f'<div class="publishing-record-content" id="{_escape(fragment)}">')


def _focused_build(fragment: str, summary: str) -> str:
    return (f'<article class="publishing-card publishing-record-card" data-publishing-card="{_escape(fragment)}">'
            f'<h2 class="publishing-focus-heading">{summary}</h2>'
            f'<div class="publishing-record-content" id="{_escape(fragment)}">')


def _fact(label: str, value: str) -> str:
    return f'<div><dt>{_escape(label)}</dt><dd>{value}</dd></div>'


_BUILD_JOB_STATES = {
    "building": ("Building", "active"), "packaging": ("Packaging and sending", "active"),
    "submitted": ("Sent to inbox", "success"), "failed": ("Build or handoff failed", "error"),
    "cancelled": ("Cancelled", "neutral"), "received": ("ZIP received", "success"),
    "rejected": ("Handoff rejected", "error"),
    "recording": ("Recording export", "active"), "completed": ("Export completed", "success"),
}
_GITHUB_JOB_STATES = {
    "requested": ("Queued", "active"), "queued": ("Queued", "active"),
    "pending": ("Queued", "active"), "waiting": ("Waiting", "active"),
    "in_progress": ("Running", "active"), "success": ("Passed", "success"),
    "failure": ("Failed", "error"), "timed_out": ("Timed out", "error"),
    "cancelled": ("Cancelled", "neutral"), "neutral": ("Neutral", "neutral"),
    "skipped": ("Skipped", "neutral"), "action_required": ("Action required", "attention"),
    "stale": ("Stale", "attention"), "startup_failure": ("Could not start", "error"),
}
_INBOX_RECEIPT_WAIT = 300


def render_build_jobs(state, projects: list[dict] | None = None, *, refresh: bool = False) -> str:
    if projects is None:
        with state.publishing.store.transaction() as db:
            projects = state.publishing.store.records(db, "projects", limit=200)
    sources = {}
    for project in projects:
        for source in project_build_sources(project):
            sources.setdefault(source, []).append(project.get("title") or project["id"])
    if refresh:
        state.publishing_build_status.request(sources)
    readings = state.publishing_build_status.readings()
    content = '<div data-build-job-list>'
    if not sources:
        content += '<p class="empty">Add a <a href="/publishing">project with a build source</a> to see its status.</p>'
    for source, names in sources.items():
        reading = readings.get(source, {})
        data = reading.get("data", {})
        title = {"github": "GitHub Actions · " + source.location, "archive": "Shared ZIPs · " + Path(source.location).name,
                 "local": "Completed export"}[source.kind]
        if source.workflow:
            title += " · " + source.workflow
        content += '<article class="publishing-card"><h3>' + _escape(title) + '</h3><p>' + _escape(", ".join(dict.fromkeys(names))) + '</p>'
        if not reading:
            content += '<p class="empty">Waiting for the first check.</p>'
        elif reading["error"]:
            content += '<p class="publishing-error">' + _escape(reading["error"]) + '</p>'
        if source.kind == "github":
            runs = data.get("runs", [])
            if runs:
                content += '<ul class="publishing-preparations">'
                for run in runs:
                    label, tone = _GITHUB_JOB_STATES.get(run["state"], ("Unknown", "neutral"))
                    context = f"Run #{run['number']}" + (" · " + run["ref"] if run["ref"] else "")
                    content += (f'<li><a href="{_escape(run["url"])}" data-build-run>'
                                + _record(run["name"], context, label, tone, timestamp=run["updated"]) + '</a></li>')
                content += '</ul>'
            elif reading.get("observed"):
                content += '<p class="empty">No recent workflow runs.</p>'
        elif reading.get("observed"):
            report = data.get("job")
            if report:
                label, tone = _BUILD_JOB_STATES[report["state"]]
                age = time.time() - report["updated"]
                if report["state"] in ACTIVE and age > STALE_AFTER:
                    label, tone = "Build status stale", "attention"
                elif report["state"] == "submitted" and age > _INBOX_RECEIPT_WAIT:
                    label, tone = "Inbox receipt overdue", "attention"
                content += '<div class="publishing-summary">' + _record(
                    report["version"], "Builder job " + report["job"][:12], label, tone, timestamp=report["updated"]) + '</div>'
            if data.get("job_error"):
                content += '<p class="publishing-error">' + _escape(data["job_error"]) + '</p>'
            version = data.get("version")
            label = "Latest received ZIP" if source.kind == "archive" else "Latest completed export"
            if data.get("completion_error"):
                content += '<p class="publishing-error">' + _escape(data["completion_error"]) + '</p>'
            else:
                content += '<p>' + label + (' <code>' + _escape(version) + '</code>' if version else ' · None recorded') + '</p>'
        if reading.get("checked"):
            checked = reading["observed"] if reading["error"] and reading["observed"] else reading["checked"]
            content += '<p class="muted">' + ("Last successful check " if reading["error"] and reading["observed"] else "Checked ") + _time(checked) + '</p>'
        content += '</article>'
    return content + '</div>'


def _run_tone(run: dict) -> str:
    if run["state"] in _RECONCILE:
        return "attention"
    if run["state"] in {"processing-failed", "preflight-failed"} or run.get("itch_observation", {}).get("result") == "failed":
        return "error"
    if run["state"] in _IN_PROGRESS or run.get("itch_check", {}).get("state") in _IN_PROGRESS:
        return "active"
    if run.get("itch_check", {}).get("automatic_ended") or run.get("itch_observation", {}).get("result") in {"queued", "processing"}:
        return "neutral"
    return "success" if run["state"] in {"uploaded", "operator-confirmed", "promoted"} else "neutral"


def _source_label(source: dict | None) -> str:
    if source and source["kind"] == "github-depots":
        label = "Latest prerelease" if source.get("prerelease") else "Latest release"
        return source["repository"] + " / " + (source["tag"] or label) + " / " + str(len(source["depots"])) + " depots"
    if source and source["kind"] == "github":
        label = "Latest prerelease" if source.get("prerelease") else "Latest release"
        return source["repository"] + " / " + (source["tag"] or label) + " / " + source["asset"]
    if source and source["kind"] == "archive":
        return source.get("archive") or "Shared build ZIP"
    return "Completed export"


def _source_fact(source: dict | None) -> str:
    label = _escape(_source_label(source))
    if source and source["kind"] in {"github", "github-depots"} and source["tag"]:
        url = "https://github.com/" + source["repository"] + "/releases/tag/" + quote(source["tag"], safe="")
        return '<a href="' + _escape(url) + '">' + label + '</a>'
    return label


def _source_details(record: dict) -> str:
    source = record.get("source") or {}
    repository = source.get("repository")
    content = ""
    if source.get("kind") == "github-depots":
        for depot, archive in source["depots"].items():
            content += _fact("Depot " + depot, _escape(archive["asset"]) + " · <code>" + _escape(archive["sha256"]) + "</code>")
    if repository and (provenance := record.get("github_provenance")):
        base = "https://github.com/" + repository
        commit = provenance["commit"]
        content += _fact("Release commit", '<a href="' + _escape(base + "/commit/" + commit) + '"><code>' + _escape(commit[:12]) + '</code></a>')
        if verified := provenance.get("verified"):
            for depot, runs in verified.items():
                links = []
                for run in runs:
                    run_id, _, attempt = run.partition("/attempts/")
                    links.append('<a href="' + _escape(base + "/actions/runs/" + run) + '">Run ' +
                                 _escape(run_id) + ' · attempt ' + _escape(attempt) + '</a>')
                content += _fact("Verified attestation" + (" · Depot " + depot if depot != "archive" else ""),
                                 " · ".join(links) if links else "Signature verified")
        elif run := provenance.get("matched_run"):
            content += _fact("Actions run for tag and commit", '<a href="' + _escape(base + "/actions/runs/" + str(run)) + '">Run ' + str(run) + '</a>')
    return content


def _itch_preview(artifact: dict, form, fragment: str) -> str:
    saved = artifact.get("itch_preview", {})
    content = ""
    if saved.get("state") in _IN_PROGRESS:
        return '<p>Butler comparison ' + _escape(saved["state"]) + '.</p>'
    if saved.get("state") == "failed":
        content += '<p>' + _escape(saved["message"]) + '</p>'
    if saved.get("state") == "observed":
        parent = saved["parent"]
        content += '<p>' + (f'Compared with channel BuildID <code>{parent}</code>' if parent else 'First build on this channel')
        content += ' · ' + _time(saved["finished"]) + '</p><dl class="publishing-facts">'
        for kind, label in (("new", "Added"), ("modified", "Changed"), ("deleted", "Removed"), ("same", "Unchanged")):
            content += _fact(label, str(saved["counts"][kind]))
        content += '</dl>'
        for kind, label in (("new", "Largest additions"), ("modified", "Largest changes"), ("deleted", "Largest removals")):
            if names := saved["examples"].get(kind):
                content += _disclose(label, '<ul>' + ''.join('<li><code>' + _escape(name) + '</code></li>' for name in names) + '</ul>')
    return content + form("itch-preview", _hidden("artifact", artifact["id"]),
                          "Compare with current itch.io build", fragment=fragment)


def _steam_preview(artifact: dict, form, fragment: str) -> str:
    saved = artifact.get("steam_preview", {})
    state = saved.get("state")
    if state in _IN_PROGRESS:
        return '<p>SteamPipe preview ' + _escape(state) + '.</p>'
    content = '<p>Generate the SteamPipe manifests locally to check this build before upload.</p>'
    if state == "verified":
        content += '<p>SteamPipe preview passed · ' + _time(saved["finished"]) + '</p>'
    elif state == "failed":
        content += ('<p>SteamPipe preview failed · ' + _time(saved["finished"]) +
                    '. Check your SteamCMD sign-in, app, depots, and retained build.</p>')
    return content + form("steam-preview", _hidden("artifact", artifact["id"]),
                          "Run SteamPipe preview", fragment=fragment)


def _run_detail(run: dict) -> str:
    check = run.get("itch_check", {})
    observation = run.get("itch_observation")
    content = ""
    if check.get("state") == "queued" and check.get("next_at"):
        content += '<p>Next itch.io check after ' + _time(check["next_at"]) + '.</p>'
        if check.get("message"):
            content += '<p>' + _escape(check["message"]) + '</p>'
    elif check.get("state") in _IN_PROGRESS:
        content += '<p>itch.io check ' + _escape(check["state"]) + '.</p>'
    elif check.get("state") == "failed":
        content += '<p>' + _escape(check["message"]) + '</p>'
    if check.get("automatic_ended"):
        content += '<p>Automatic checks ended. You can check this BuildID again.</p>'
    if observation:
        content += '<p>' + _escape(_ITCH_RESULTS[observation["result"]]) + ' <span class="publishing-muted">Checked ' + _time(observation["at"]) + '.</span></p>'
        if observation.get("head_build_id") and observation["result"] != "current":
            content += '<p>Channel head BuildID <code>' + _escape(observation["head_build_id"]) + '</code></p>'
    return content


def _publishing_form(state, secure: bool):
    def form(action: str, fields: str, label: str, *, fragment: str = "", style: str = "secondary") -> str:
        if not secure:
            return ""
        # The browser carries this fragment through the panel's 303 redirect.
        url = "/actions/publishing/" + action + ("#" + fragment if fragment else "")
        return ('<form class="publishing-form" method="post" action="' + _escape(url) + '">' + _hidden("csrf", state.csrf_token) +
                fields + '<button class="publishing-button ' + style + '">' + _escape(label) + '</button></form>')
    return form


def render_publishing_account_status(state) -> str:
    """Read native login progress before the saved account it may have updated."""
    features = state.features()
    sessions = state.publishing_auth.views()
    return _account_cards(state.publishing.account_status(), sessions, _publishing_form(state, True),
                          features.tools, secure=True)


def _account_cards(snapshot, sessions, form, tools, *, secure: bool, account_error: str = "") -> str:
    sessions = [session for session in sessions if session["provider"] in tools]
    content = f'<div data-publishing-accounts="{ACCOUNT_STATUS_PATH}"><div data-publishing-list="sessions">'
    for session in sessions:
        service_label = _PROVIDERS[session["provider"]]
        waiting = session["state"] == "running"
        label, tone = ("In progress", "active") if waiting else ("Finished", "success") if session["state"] == "complete" else ("Sign-in failed", "error")
        content += (f'<article class="publishing-card publishing-session" data-publishing-card="{_escape(session["id"])}"'
                    f' data-state="{_escape(session["state"])}"><div class="publishing-heading"><h3>{service_label} sign-in</h3>')
        content += _status(label, tone) + '</div><p data-sign-in-message>' + _escape(session["message"]) + '</p>'
        if session.get("link"):
            content += ('<p><a href="' + _escape(session["link"]) + '" target="_blank" rel="noopener noreferrer">Open itch.io sign-in in a new tab</a></p>'
                        '<p>After approving, the new tab may show a connection error at <code>127.0.0.1</code>. '
                        'Copy the full address from that tab’s address bar and paste it below.</p>')
        if waiting:
            challenge = {"password": "Steam password", "guard": "Steam Guard code", "redirect": "Butler callback URL"}.get(session["challenge"])
            if challenge:
                content += form("login-input", _hidden("id", session["id"]) + _hidden("challenge", session["challenge"]) +
                                _input("response", challenge, kind="password"),
                                "Finish itch.io sign-in" if session["challenge"] == "redirect" else "Continue sign-in",
                                fragment="accounts", style="primary")
            content += form("login-cancel", _hidden("id", session["id"]), "Cancel sign-in", fragment="accounts")
        content += '</article>'
    content += '</div><div class="publishing-grid" data-publishing-list="providers">'
    accounts = {item["id"]: item for item in snapshot["accounts"]}
    available_accounts = False
    for tool in snapshot["tools"]:
        if not tool["installed"] or tool["provider"] not in tools:
            continue
        service = tool["provider"]
        available_accounts = True
        account = accounts.get(service, {})
        name = _PROVIDERS[service]
        local_session = tool["local_session"]
        if local_session == "unsafe-permissions":
            status, tone = "Fix session file permissions", "error"
        elif account.get("state") == "needs-login" or local_session == "absent":
            status, tone = "Sign-in needed", "attention"
        else:
            status, tone = "Local session saved", "neutral"
        content += (f'<article class="publishing-card" id="account-{service}" data-publishing-card="{service}">'
                    f'<div class="publishing-heading"><h3>{name}</h3>' + _status(status, tone) + '</div>')
        if local_session == "present-unverified":
            content += '<p class="publishing-muted">The provider checks the saved session when you upload.</p>'
        if account.get("observed_at"):
            content += '<p class="publishing-muted">Last sign-in attempt ' + _time(account["observed_at"]) + '</p>'
        fields = _hidden("provider", service)
        if service == "steamcmd":
            fields += _input("username", "Steam account name", account.get("username", ""))
        if secure and not any(session["provider"] == service and session["state"] == "running" for session in sessions):
            if service == "butler":
                key_form = ('<p><a href="https://itch.io/user/settings/api-keys" target="_blank" rel="noopener noreferrer">Open itch.io API keys in a new tab</a>. '
                            'Generate a key for this VM and paste it below. It carries your account’s API permissions.</p>' +
                            form("itch-key", _input("api_key", "itch.io API key", kind="password"),
                                 "Verify and save key", fragment="accounts", style="primary"))
                content += _disclose("Replace with an itch.io API key", key_form, opened=bool(account_error)) if status == "Local session saved" else key_form
                if local_session == "absent":
                    authorize = '<p>Grant Butler access on itch.io and paste the callback address here.</p>'
                    authorize += form("login", fields, "Start Butler authorization", fragment="accounts")
                else:
                    authorize = '<p>Remove the saved session to start a fresh browser authorization.</p>'
                content += _disclose("Authorize Butler in the browser", authorize)
            else:
                content += form("login", fields, "Sign in to " + name, fragment="accounts", style="primary")
        content += _disclose("Remove saved session", form("logout", _hidden("provider", service) +
                             _input("confirmation", "Type remove to confirm"), "Remove local session", fragment="accounts", style="danger"))
        link = "https://itch.io/docs/butler/login.html" if service == "butler" else "https://partner.steamgames.com/doc/sdk/uploading"
        content += '<p><a href="' + link + '">' + ("Butler sign-in guide" if service == "butler" else "SteamPipe upload guide") + '</a></p></article>'
    if not available_accounts:
        content += '<p class="empty" data-publishing-card="empty">Install Butler or SteamCMD on this VM to manage publishing accounts here.</p>'
    content += '</div>'
    return content + '</div>'


def _render_accounts(snapshot, sessions, form, tools, *, secure: bool, account_error: str, steam_key: bool) -> str:
    content = '<section id="accounts" class="publishing-section"><h2>Publishing accounts</h2>'
    if account_error:
        content += '<aside class="status failed" role="alert">' + _escape(account_error) + '</aside>'
    if any(session["state"] == "running" and session["provider"] in tools for session in sessions):
        content += ('<p class="publishing-error" data-publishing-update-error role="status"></p>'
                    '<span class="panel-announcement" data-publishing-announcement role="status"></span>'
                    '<noscript><form class="publishing-form" method="get" action="/publishing">'
                    '<input type="hidden" name="view" value="accounts"><button class="publishing-button secondary">Refresh sign-in status</button></form></noscript>')
    content += _account_cards(snapshot, sessions, form, tools, secure=secure, account_error=account_error)
    if "steamcmd" in tools and secure:
        content += _disclose("Steamworks API · " + ("Key saved" if steam_key else "Setup available"),
                             '<div id="steamworks-api"><p>A publisher API key lets this VM look up branches and promote approved beta builds. SteamCMD sign-in handles uploads.</p>'
                             '<p><a href="https://partner.steamgames.com/doc/webapi_overview/auth">Steamworks publisher key setup</a></p>' +
                             form("steam-api", _input("key", "Steam publisher API key", kind="password"), "Save API key", fragment="accounts") + '</div>',
                             opened=bool(account_error))
    return content + '</section>'


def _destination_error(values: dict[str, str], exc: Exception) -> str:
    from common.service_tools.web_panel_publishing_import import validate_destination_source
    from lib.publishing_project_import import DiscoveryError
    from lib.publishing_rollouts import RolloutError

    if isinstance(exc, (DestinationExists, DiscoveryError, RolloutError)):
        return str(exc)
    try:
        identifier(values.get("id"))
    except ValueError:
        return "Use 1–80 letters, numbers, hyphens or underscores for the destination ID. Start with a letter or number."
    service = values["provider"]
    try:
        target(values.get("target", ""), service)
        if service == "steamcmd":
            target(values.get("depot", ""), service)
    except ValueError:
        return ("Enter the itch.io channel as owner/game:channel in lowercase." if service == "butler" else
                "Enter the numeric Steam AppID and DepotID shown in Steamworks.")
    if service == "steamcmd" and not validate_steam_account_name(values.get("username", "")):
        return "Enter the Steam account name using 2–64 letters, numbers or underscores."
    if isinstance(exc, ValueError):
        try:
            validate_destination_source(values.copy())
        except DiscoveryError as error:
            return str(error)
    if values.get("extra_depots") or values.get("github_depot_assets"):
        return "Check the Steam depot IDs and GitHub build source. If you enter archive filenames, map each depot to a distinct file."
    return "Could not save the destination. Check the build source, repository settings and storefront details, then retry."


def publishing_save_feedback(action: str, values: dict[str, str], exc: Exception) -> dict:
    """Redisplay editable fields only. A failed create must never turn into an edit."""
    from lib.publishing_rollouts import RolloutError

    draft = {}
    for key in FIELDS[action].intersection(values) - {"create", "provider", "github_private"}:
        value = values[key]
        if (key in {"github_repository", "gogs_repository"} and any(c in value for c in "@?#%")
                or len(value) > 4096 or redact_diagnostic_text(value) != value):
            value = ""
        draft[key] = value
    if action in {"group-save", "track-save"}:
        group, track = values.get("group", ""), values.get("track", "")
        view = "track-settings" if track else "project-settings" if group else "new-project"
        message = str(exc) if isinstance(exc, RolloutError) else "Could not save these settings. Check your entries and try again."
        return {"view": view, "group_id": group, "track_id": track, "error": message, "settings_draft": draft}
    creating = values.get("create") == "yes"
    for key in ("github_prerelease", "github_unwrap", "github_attest", "hidden"):
        draft[key] = values.get(key) == "yes"
    return {"error": _destination_error(values, exc), "settings_draft": draft, "storefront": values["provider"],
            "view": "new-destination" if creating else "destination-settings",
            "destination_id": "" if creating else values.get("id", "")}


def _destination_fields(service: str, project: dict, *, target_locked: bool, tools, snapshot: dict, steam_catalog,
                        draft: dict | None = None) -> str:
    draft = draft or {}
    creating = not project
    identity = _hidden("id", project["id"]) if project else _input(
        "id", "Destination ID", draft.get("id", ""), hint="Start with a letter or number. Hyphens and underscores are allowed.")
    if target_locked:
        draft = {**draft, "target": project["target"]}
    project = {**project, **draft}
    destination = identity + _hidden("provider", service) + _input(
        "title", "Destination name", project.get("title", ""), required=False)
    target_hint = "Unlink this destination from its release tracks to change the target." if target_locked else ""
    if service == "butler":
        destination += (_input("target", "itch.io channel", project.get("target", ""),
                               hint=target_hint or "Use owner/game:channel.", readonly=target_locked) +
                        _itch_channel_help())
        destination += _checkbox("hidden", "Create a new channel as hidden", checked=project.get("hidden", False))
    else:
        if steam_catalog and creating:
            destination += _select("target", "Steam app", [("", "Choose a Steam app"), *steam_catalog])
        else:
            destination += _input("target", "Steam AppID", project.get("target", ""), hint=target_hint, readonly=target_locked)
        destination += _input("depot", "Steam DepotID", project.get("depot", ""))
        extra_depots = project.get("extra_depots", [])
        destination += _input("extra_depots", "Additional Steam depot IDs",
                              extra_depots if isinstance(extra_depots, str) else ", ".join(extra_depots),
                              required=False, hint="Optional, comma-separated. Choose one GitHub release archive per depot.")
        destination += _input("username", "Steam account name", project.get("username", ""), hint="Use the account’s sign-in name.")
    exports = (_input("archive_root", "Shared ZIP directory", project.get("archive_root", ""), required=False,
                      hint="Use the mounted directory that contains publishing-archive.json.") +
               _input("build_root", "Completed export directory", project.get("build_root", ""), required=False,
                      hint="Use this for unpacked exports when the shared ZIP directory is blank.") +
               _input("record", "Completion record", project.get("record", ".basaltwater/publishing-complete.json"),
                      hint="For unpacked exports. Relative to the export directory or checkout."))
    setup_mount = snapshot.get("github_archive_default", "") if creating and not draft else ""
    storage_hint = ("Prefilled from VM setup. Clear to use local storage or enter another mount." if setup_mount
                    else "Optional. Keep compressed builds on a writable HDD or SMB mount. Leave blank for local storage.")
    github = (_github_repository_field(project.get("github_repository", ""), browse="gh" in tools) +
              _input("github_workflow", "GitHub Actions workflow", project.get("github_workflow", ""), required=False,
                     hint="Enter a filename such as release.yml, or leave blank to show all workflows.") +
              _input("github_asset", "Release asset filename", project.get("github_asset", ""), required=False,
                     hint="Use a .zip or .tar.gz filename. Use {tag} for v1.2.3 or {version} for 1.2.3.") +
              _input("github_storage", "Archive storage mount", project.get("github_storage", setup_mount), required=False,
                     hint=storage_hint) +
              '<div class="publishing-options">' +
              _checkbox("github_prerelease", "Track prereleases", checked=project.get("github_prerelease", False)) +
              _checkbox("github_unwrap", "Remove the outer archive folder", checked=project.get("github_unwrap", False)) +
              _checkbox("github_attest", "Require signed GitHub artifact attestations", checked=project.get("github_attest", False)) +
              '</div>')
    if service == "steamcmd":
        mappings = project.get("github_depot_assets", {})
        if isinstance(mappings, dict):
            mappings = "\n".join(depot + "=" + filename for depot, filename in mappings.items())
        github += ('<label class="publishing-wide">Steam depot archive filenames'
                   '<small>Optional for multiple depots. Enter one mapping per line, such as 1234=game-windows-{tag}.zip.</small>'
                   '<textarea name="github_depot_assets" rows="3" maxlength="1500">\n' + _escape(mappings) + '</textarea></label>')
    exports += (_input("repository", "Local project checkout", project.get("repository", ""), required=False,
                       hint="Optional. Use for release writing or as the base directory for completed exports.") +
                _input("gogs_repository", "Gogs repository URL", project.get("gogs_repository", ""), required=False,
                       hint="Optional. Link the builder’s repository or mirror."))
    return (_fieldset("Destination", destination) +
            '<p class="publishing-source-hint">Add at least one build source below. Saving a destination does not upload a build.</p>' +
            _fieldset("GitHub releases", github) + _fieldset("Local or shared builds", exports))


def _render_destination(snapshot, projects, organization, progress, form, tools, *, secure: bool, view: str,
                        destination_id: str, storefront: str, steam_key: bool, steam_catalog, draft: dict | None) -> tuple[str, str]:
    providers = [service for service in _PROVIDERS if service in tools]
    if view == "new-destination":
        title = "Add a destination"
        content = _screen_intro(_link("Projects"), "", [])
        if not secure:
            return title, content
        if storefront in providers:
            title = "Add " + _PROVIDERS[storefront] + " destination"
            if storefront == "steamcmd" and steam_key and not steam_catalog:
                content += form("steam-catalog", "", "Find Steam apps")
            fields = _destination_fields(storefront, {}, target_locked=False, tools=tools, snapshot=snapshot,
                                         steam_catalog=steam_catalog, draft=draft)
            return title, content + _panel("Destination and build source", form(
                "project", _hidden("create", "yes") + fields, "Save destination", style="primary"))
        options = []
        if "butler" in providers:
            options.append(f'<a class="publishing-button primary" href="{IMPORT_PATH}">Add from itch.io</a>')
        options.extend(_link("Configure " + _PROVIDERS[service] + " manually", view, storefront=service, style="secondary")
                       for service in providers)
        return title, content + '<div class="publishing-links">' + "".join(options) + '</div>'

    project = projects.get(destination_id)
    if not project:
        return "Destination unavailable", '<p>This destination is no longer available. ' + _link("Open projects") + '</p>'
    service = project["provider"]
    name = project.get("title", destination_id)
    target = _destination(project)
    fragment = "project-" + destination_id
    linked_tracks = [track for track in organization[1] if destination_id in track["destinations"]]
    group = next((row for row in organization[0] if linked_tracks and row["id"] == linked_tracks[0]["group"]), None)
    can_edit = secure and service in tools
    actions = []
    if view == "destination":
        back = _link(group["title"], "project", group=group["id"]) if group else _link("Projects")
        if can_edit:
            actions.append(_link("Destination settings", "destination-settings", destination=destination_id))
        content = _screen_intro(back, _escape(target), actions)
    else:
        content = _screen_intro(_link(name, "destination", destination=destination_id), _escape(target), [])
        fields = _destination_fields(service, project, target_locked=bool(linked_tracks), tools=tools,
                                     snapshot=snapshot, steam_catalog=(), draft=draft if service == storefront else None) if can_edit else ""
        return "Destination settings", content + (
            _panel("Destination and build sources", form("project", fields, "Save changes", style="primary")) if fields else "")

    repository = project.get("github_repository", "")
    github_only = project.get("github_attest") or project.get("extra_depots")
    archive = "" if github_only else project.get("archive_root", "")
    folder = "" if archive or github_only else project.get("build_root") or project["repository"]
    mappings = project.get("github_depot_assets", {})
    asset = project.get("github_asset", "")
    publish = progress[destination_id]
    if can_edit and repository:
        publish += form("browse-releases", _hidden("project", destination_id), "Choose GitHub release", style="primary")
        if mappings or asset and not project.get("extra_depots"):
            fields = _hidden("project", destination_id) + _hidden("revision", project.get("revision", "")) + _hidden("latest", "yes")
            publish += form("prepare", fields,
                            "Import latest GitHub prerelease" if project.get("github_prerelease") else "Import latest GitHub release")
    if can_edit and (archive or folder):
        publish += form("prepare", _hidden("project", destination_id),
                        "Prepare latest shared ZIP" if archive else "Prepare completed build",
                        style="secondary" if repository else "primary")
    if repository:
        publish += '<p>Build source <a href="https://github.com/' + _escape(repository) + '/releases">' + _escape(repository) + '</a></p>'
    if publish:
        content += '<div id="' + _escape(fragment) + '">' + _panel("Prepare a build", publish) + '</div>'
    if service == "steamcmd":
        storefront_links = '<p class="publishing-links"><a href="' + _escape(editor_link(project)) + (
            '">Steamworks App Admin</a><a href="https://partner.steamgames.com/apps/builds/' + _escape(project["target"]) +
            '">Steamworks Builds &amp; Betas</a></p>')
    else:
        storefront_links = '<p><a href="' + _escape(editor_link(project).removesuffix("/devlog")) + '">Open itch.io game</a></p>'
        if can_edit:
            storefront_links += form("itch-channels", _hidden("project", destination_id), "View itch.io channels")
    if gogs := project.get("gogs_repository"):
        storefront_links += '<p><a href="' + _escape(gogs.removesuffix(".git")) + '">Open Gogs repository</a></p>'
    if archive or folder:
        storefront_links += '<p>Build directory <code>' + _escape(archive or folder) + '</code></p>'
    if project["repository"]:
        languages = project.get("languages")
        storefront_links += '<p>' + (_escape("Writing languages · " + ", ".join(languages["supported"])) if languages else
                                     "Project manifest unavailable or invalid") + '</p>'
    content += _panel(_PROVIDERS[service] + " tools", storefront_links)
    jobs = [job for job in snapshot["jobs"] if job["project"] == destination_id and job["state"] != "removed"]
    if jobs:
        content += '<p>' + _link("Manage preparation schedule", "jobs", anchor="job-" + jobs[0]["id"]) + '</p>'
    elif can_edit and (mappings or not project.get("extra_depots") and (archive or folder or asset)):
        sources = (_select("source", "Build source", [("github", "GitHub release"), ("completed", "Completed local or shared build")])
                   if asset and (archive or folder) else "")
        content += _disclose("Schedule build preparation", form("schedule", _hidden("project", destination_id) + sources +
                             _input("interval", "Preparation interval (minutes)", "60", kind="number"), "Save preparation schedule"))
    return name, content


def _render_schedules(jobs: list[dict], projects: dict, artifact_ids: set[str], form, *, secure: bool) -> str:
    content = '<section id="jobs" class="publishing-section"><h2>Preparation schedules</h2><p>Schedules prepare completed builds for manual approval.</p>'
    if not jobs:
        content += '<p class="empty">No preparation schedules yet. Open a <a href="/publishing">destination</a> to schedule a build check.</p>'
    for job in jobs:
        fragment = "job-" + job["id"]
        enabled = job["state"] == "enabled"
        content += (f'<article class="publishing-card" data-publishing-schedule data-publishing-card="{_escape(fragment)}"'
                    f' id="{_escape(fragment)}"><div class="publishing-heading"><h3>{_escape(job["project"])}</h3>')
        content += _status(job["state"].capitalize(), "success" if enabled else "neutral") + '</div>'
        content += '<dl class="publishing-facts">' + _fact("Interval", str(job["interval"] // 60) + " minutes")
        if job.get("source") == "github":
            content += _fact("Build source", "GitHub prereleases" if projects[job["project"]].get("github_prerelease")
                             else "GitHub releases")
        if job.get("last_checked"):
            content += _fact("Last check", _time(job["last_checked"]))
        if build := job.get("last_build"):
            label = _escape(build["version"])
            if build["id"] in artifact_ids:
                label = '<a href="' + _escape(record_href("build-" + build["id"])) + '">' + label + '</a>'
            content += _fact("Last prepared", label)
        elif job.get("last_source"):
            content += _fact("Last prepared", _escape(_source_label(job["last_source"])))
        if enabled:
            content += _fact("Next preparation check", _time(job["next_at"]))
        content += _fact("Failures", str(job["failures"])) + _fact("Schedule ID", '<code>' + _escape(job["id"]) + '</code>') + '</dl>'
        if job.get("last_error"):
            css = 'publishing-error' if job["failures"] else 'publishing-muted'
            content += f'<p class="{css}">' + _escape(job["last_error"]) + '</p>'
        if job["state"] == "removed":
            content += '<p>Schedule removed. Prior upload history is retained.</p>'
        else:
            content += form("job", _hidden("job", job["id"]) + _hidden("action", "pause" if enabled else "resume"),
                            "Pause schedule" if enabled else "Resume with current project settings", fragment=fragment)
            if secure:
                content += _disclose("Edit interval", '<p>The next check moves to one full interval from now.</p>' +
                                     form("job-edit", _hidden("job", job["id"]) +
                                          _input("interval", "Preparation interval (minutes)", str(job["interval"] // 60),
                                                 kind="number", hint="Enter 5 to 43,200 minutes."),
                                          "Save interval", fragment=fragment))
            content += _disclose("Remove this schedule", form("job", _hidden("job", job["id"]) + _hidden("action", "remove"),
                                 "Remove schedule", fragment=fragment, style="danger"))
        content += '</article>'
    return content + '</section>'


def _steam_beta_controls(run: dict, form, *, steam_key: bool, saved: dict | None) -> str:
    if not steam_key:
        return '<p>' + _link("Save a Steam publisher API key", "accounts", anchor="steamworks-api") + ' to choose a beta branch here.</p>'
    fields = _hidden("run", run["id"])
    if not saved:
        return form("steam-branches", fields, "Load Steam beta branches", fragment="run-" + run["id"], style="primary")
    branches = saved["branches"]
    options = [(name, name + (" · BuildID " + entry["build_id"] if entry["build_id"] != "0" else " · No live build")
                + (" · Password required" if entry["password_required"] else ""))
               for name, entry in sorted(branches.items()) if not entry["default"]]
    content = '<p class="publishing-muted">Branches last checked ' + _time(saved["checked_at"]) + '.</p>'
    default_build = branches["public"]["build_id"]
    if default_build != "0":
        content += '<p>Default branch · BuildID <code>' + _escape(default_build) + '</code></p>'
    if options:
        content += form("beta-prepare", fields + _select("branch", "Beta branch", [("", "Choose a branch"), *options]),
                        "Review beta promotion", fragment="releases", style="primary")
    else:
        content += '<p>No eligible beta branches. Create a branch in Steamworks Builds &amp; Betas and check again.</p>'
    return content + form("steam-branches", fields, "Refresh Steam beta branches", fragment="run-" + run["id"])


def _destination(project: dict) -> str:
    if project["provider"] == "steamcmd":
        label = " / depots " if project.get("extra_depots") else " / depot "
        return project["target"] + label + ", ".join(steam_depots(project))
    return project["target"]


def _run_href(run_id: str) -> str:
    return record_href("run-" + run_id)


def _project_progress(snapshot: dict, projects: dict, preparing_projects: dict, unresolved_uploads: dict) -> dict[str, str]:
    """Link each destination to the exact preparation, build or upload."""
    current_builds = {}
    latest_preparations = {}
    latest_uploads = {}
    for artifact in sorted(snapshot["artifacts"], key=lambda item: item["created"], reverse=True):
        project = projects[artifact["project"]]
        if artifact["project_revision"] == project.get("revision"):
            current_builds.setdefault(project["id"], artifact)
    for request in sorted(snapshot.get("preparations", []), key=lambda item: item["created"], reverse=True):
        project = projects[request["project"]]
        if not request.get("restore_archive") and request["project_revision"] == project.get("revision"):
            latest_preparations.setdefault(project["id"], request)
    for run in sorted(snapshot["runs"], key=lambda item: item["created"], reverse=True):
        project = projects[run["project"]]
        config = run["project_config"]
        if run["operation"] == "upload" and (config["provider"], config["target"]) == (project["provider"], project["target"]):
            latest_uploads.setdefault(project["id"], run)

    progress = {}
    artifacts = {artifact["id"]: artifact for artifact in snapshot["artifacts"]}
    reservations = snapshot.get("artifact_uploads", {})
    for project_id, project in projects.items():
        build = current_builds.get(project_id)
        preparation = latest_preparations.get(project_id)
        if preparation and build and preparation.get("finished", preparation["created"]) < build["created"]:
            preparation = None
        upload = latest_uploads.get(project_id)
        target = (project["provider"], project["target"])
        label = href = ""
        if active := preparing_projects.get(project_id):
            label, href = "View preparation progress", record_href("preparation-" + active)
        elif unresolved := unresolved_uploads.get(target):
            label, href = "Reconcile previous upload", _run_href(unresolved)
        elif upload and upload["state"] in _IN_PROGRESS:
            label, href = "View upload progress", _run_href(upload["id"])
        elif preparation and preparation["state"] == "failed":
            label, href = "Review preparation failure", record_href("preparation-" + preparation["id"])
        else:
            if preparation and preparation["state"] == "prepared":
                prepared = artifacts.get(preparation.get("artifact"))
                if prepared and prepared["project_revision"] == project.get("revision"):
                    build = prepared
            previous = reservations.get(build["id"]) if build else None
            if previous:
                label, href = "View upload status", _run_href(previous["id"])
            elif build:
                label = ("Inspect prepared build " if build.get("invalid_snapshot") or build.get("archive_needs_restore")
                         else "Review prepared build ") + build["build_id"]
                href = record_href("build-" + build["id"])
            elif upload:
                label, href = "View latest upload", _run_href(upload["id"])
        link = f'<a href="{_escape(href)}">{_escape(label)}</a>' if href else ""
        progress[project_id] = (f'<div class="publishing-project-progress" data-publishing-project-progress="{_escape(project_id)}"'
                                f' aria-live="polite">{link}</div>')
    return progress


def _release_overview(snapshot: dict, projects: dict) -> str:
    groups = {}
    uploads = {run["id"]: run for run in snapshot["runs"] if run["operation"] == "upload"}

    def add(record: dict, source: dict, key: tuple, label: str, status: str, fragment: str, at: float) -> None:
        release = groups.setdefault((source["repository"].lower(), source["tag"]), {"source": source, "rows": {}})
        previous = release["rows"].get(key)
        if previous is None or previous[0] < record["created"]:
            release["rows"][key] = (record["created"], label, status, fragment, at)

    for artifact in snapshot["artifacts"]:
        source = artifact.get("source") or {}
        if source.get("kind") in {"github", "github-depots"}:
            project = projects[artifact["project"]]
            status = ("Destination changed" if artifact["project_revision"] != project.get("revision") else
                      "Prepare again" if artifact.get("invalid_snapshot") else
                      "Archive needs restoration" if artifact.get("archive_needs_restore") else "Prepared")
            add(artifact, source, ("prepared", project["id"]), "Prepared build · " + _destination(project), status,
                "build-" + artifact["id"], artifact["created"])
    for run in uploads.values():
        source = run.get("source") or {}
        if source.get("kind") in {"github", "github-depots"}:
            project = run["project_config"]
            provider_name = "Steam upload" if project["provider"] == "steamcmd" else "itch.io"
            if project["provider"] == "steamcmd":
                build_id = run.get("receipt") if run["state"] in {"uploaded", "operator-confirmed"} else ""
            else:
                build_id = status_build_id(run)
            recorded = run.get("itch_observation", {})
            if run["state"] == "processing-failed":
                build_id = recorded.get("build_id") or run.get("receipt")
            status = _ITCH_HISTORY.get(recorded.get("result"), _RUN_STATES.get(run["state"], run["state"]))
            if build_id:
                status += " · BuildID " + str(build_id)
            destination = _destination(project)
            add(run, source, ("upload", project["provider"], destination), provider_name + " · " + destination,
                status, "run-" + run["id"], recorded.get("at", run.get("confirmed_at", run.get("finished", run["created"]))))
    for release in snapshot["releases"]:
        upload = uploads.get(release["run"]) or release.get("upload", {})
        source = upload.get("source") or {}
        if source.get("kind") in {"github", "github-depots"}:
            label = "Steam branch · " + upload["project_config"]["target"] + " / " + release["branch"]
            status = _RELEASE_STATES.get(release["state"], _RUN_STATES.get(release["state"], release["state"]))
            add(release, source, ("branch", upload["project_config"]["target"], release["branch"]), label,
                status + " · BuildID " + release["build_id"], "release-" + release["id"],
                release.get("live_check", {}).get("at", release.get("confirmed_at", release.get("finished", release["created"]))))
    content = '<section id="release-overview" class="publishing-section"><h2>GitHub releases</h2>'
    if not groups:
        return content + '<p class="empty">Import a GitHub release to see its prepared builds and storefront receipts here.</p></section>'
    content += '<p>Latest panel records per destination. Open a receipt to check its status with the storefront.</p>'
    ordered = sorted(groups.values(), key=lambda group: max(row[0] for row in group["rows"].values()), reverse=True)
    for group in ordered[:10]:
        source = group["source"]
        fragment = "overview-" + digest([source["repository"].lower(), source["tag"]])
        count = len(group["rows"])
        summary = _record(source["tag"], source["repository"], f'{count} record' + ("s" if count != 1 else ""), "neutral")
        url = "https://github.com/" + source["repository"] + "/releases/tag/" + quote(source["tag"], safe="")
        content += (_record_start(fragment, summary) + '<p><a href="' + _escape(url) + '">View tag on GitHub</a></p>'
                    '<dl class="publishing-facts">')
        for _, label, status, destination, at in group["rows"].values():
            content += _fact(label, '<a href="' + _escape(record_href(destination)) + '">' + _escape(status) + '</a> · ' + _time(at))
        content += '</dl></div></details>'
    return content + '</section>'


def render_publishing(state, page_style: str, *, error: str = "", account_error: str = "", beta_review_error: str = "",
                      workflow_only: bool = False, read_only: bool = False, steam_catalog=(), run_id: str = "",
                      open_release_id: str = "", artifact_id: str = "", preparation_id: str = "", view: str = "",
                      group_id: str = "", track_id: str = "", destination_id: str = "", storefront: str = "",
                      settings_draft: dict | None = None) -> str:
    """Render saved observations and exact text only; GET never runs a tool."""
    secure = not read_only and state.credential_transport_available() and os.geteuid() != 0
    from common.service_tools.web_panel_publishing_rollouts import _STYLE_ROLLOUTS, render_projects, rollout_href
    from lib.publishing_rollouts import project_organization

    view = view or ("accounts" if account_error else "releases" if beta_review_error or open_release_id else
                    "history" if run_id else "builds" if artifact_id or preparation_id else "projects")
    features = state.features()
    steam = "steamcmd" in features.tools
    steam_key = steam and secure and api_key_saved(state.publishing)
    butler = "butler" in features.tools
    form = _publishing_form(state, secure)
    organization = ([], [], [], {})
    try:
        if view == "accounts" and not workflow_only:
            snapshot = state.publishing.account_status()
            sessions = state.publishing_auth.views() if secure else []
        else:
            snapshot = state.publishing.status(include_tools=False, include_uploads=True, run_id=run_id,
                                               artifact_id=artifact_id, preparation_id=preparation_id)
        if not workflow_only and view in {"projects", "project", "project-settings", "track-settings",
                                         "destination", "destination-settings", "history"}:
            organization = project_organization(state.publishing)
    except (OSError, RuntimeError, ValueError):
        if workflow_only:
            raise
        snapshot = {key: [] for key in ("projects", "tools", "accounts", "artifacts", "runs", "jobs", "drafts", "releases", "preparations")}
        sessions = []
        error = "Publishing state is unavailable. Check the VM account's private state directory and permissions."
    notice = '<aside class="status failed" role="alert" tabindex="-1" autofocus>' + _escape(error) + '</aside>' if error else ""
    if not secure:
        notice += '<p class="status">Read-only access. Open the panel over HTTPS as a non-root account to sign in or make changes.</p>'
    show_steam_releases = bool(steam or snapshot.get("releases") or view == "releases")

    def screen(title: str, content: str) -> str:
        return _publishing_screen(state, page_style + _STYLE_ROLLOUTS, title, view, notice + content,
                                  steam=show_steam_releases)

    if view == "accounts" and not workflow_only:
        content = _render_accounts(snapshot, sessions, form, features.tools, secure=secure, account_error=account_error,
                                   steam_key=steam_key)
        if "gh" in features.tools:
            content += _panel("GitHub", '<p>Publishing uses the VM’s GitHub login for repository and release access.</p>'
                                      '<p><a href="/credentials#github-token">Manage GitHub sign-in</a></p>')
        return screen("Accounts", content)
    if view == "tools" and not workflow_only:
        return screen("Publishing tools", '<div class="publishing-tool-grid">' + "".join(
            _panel(SCREENS[tool], _link("Open " + SCREENS[tool].lower(), tool)) for tool in TOOL_SCREENS
        ) + '</div>')
    drafts = {item["id"]: item for item in snapshot["drafts"]}
    draft_options = [(item["id"], item["title"] + " · " + item["language"] + " · " + item["id"][:8]) for item in snapshot["drafts"]]
    intro = ""
    attention = [run for run in snapshot["runs"] if run["state"] in _RECONCILE]
    active = [run["id"] for run in snapshot["runs"]
              if run["state"] in _IN_PROGRESS or run.get("itch_check", {}).get("state") in _IN_PROGRESS]
    preparations = snapshot.get("preparations", [])
    active_preparations = [request for request in preparations if request["state"] in _IN_PROGRESS]
    preparing_projects = {request["project"]: request["id"] for request in active_preparations
                          if not request.get("restore_archive")}
    pending_preparations = bool(active_preparations)
    pending_comparisons = [artifact["id"] for artifact in snapshot["artifacts"]
                           if artifact.get("itch_preview", {}).get("state") in _IN_PROGRESS]
    pending_steam_previews = [artifact["id"] for artifact in snapshot["artifacts"]
                              if artifact.get("steam_preview", {}).get("state") in _IN_PROGRESS]
    workflow_active = bool(active or pending_preparations or pending_comparisons or pending_steam_previews)
    schedules_enabled = any(job["state"] == "enabled" for job in snapshot["jobs"])
    selected = ({"run": run_id} if run_id else {"preparation": preparation_id} if preparation_id else
                {"build": artifact_id} if artifact_id else {})
    workflow_url = WORKFLOW_STATUS_PATH + ("?" + urlencode(selected) if selected else "")
    intro += (f'<div id="publishing-activity" data-publishing-workflow="{_escape(workflow_url)}"'
              f' data-active="{str(workflow_active).lower()}" data-watch-schedules="{str(schedules_enabled).lower()}">')
    if attention or workflow_active:
        intro += '<ul class="publishing-activity" aria-label="Release activity">'
        if attention:
            intro += '<li>' + _link(f'{len(attention)} to reconcile', "history", run=attention[0]["id"],
                                   anchor="run-" + attention[0]["id"]) + '</li>'
        if active:
            runs_label = "run" if len(active) == 1 else "runs"
            intro += '<li>' + _link(f'{len(active)} {runs_label} in progress', "history", run=active[0],
                                   anchor="run-" + active[0]) + '</li>'
        if pending_preparations:
            intro += '<li>' + _link("Build preparations in progress", "builds", anchor="build-preparations") + '</li>'
        if pending_comparisons:
            intro += '<li>' + _link("itch.io file comparison in progress", "builds", build=pending_comparisons[0]) + '</li>'
        if pending_steam_previews:
            intro += '<li>' + _link("SteamPipe preview in progress", "builds", build=pending_steam_previews[0]) + '</li>'
        intro += '</ul>'
    intro += '</div>'
    if not workflow_only and (workflow_active or schedules_enabled):
        intro += ('<p class="publishing-error" data-workflow-update-error role="status"></p>'
                  '<span class="panel-announcement" data-workflow-announcement role="status"></span>')
    projects = {item["id"]: item for item in snapshot["projects"]}
    providers = [service for service in _PROVIDERS if service in features.tools]
    unresolved_uploads = {(run["project_config"]["provider"], run["project_config"]["target"]): run["id"]
                          for run in reversed(attention) if run["operation"] == "upload"}
    existing_uploads = snapshot.get("artifact_uploads", {})
    progress = _project_progress(snapshot, projects, preparing_projects, unresolved_uploads)
    if not workflow_only:
        if view in {"projects", "project", "project-settings", "track-settings", "new-project"}:
            title, content = render_projects(organization, projects, progress, form, features.tools, secure=secure,
                                             view=view, group_id=group_id, track_id=track_id, draft=settings_draft)
            return screen(title, intro + content)
        if view in {"destination", "destination-settings", "new-destination"}:
            title, content = _render_destination(snapshot, projects, organization, progress, form, features.tools,
                                                 secure=secure, view=view, destination_id=destination_id, storefront=storefront,
                                                 steam_key=steam_key, steam_catalog=steam_catalog, draft=settings_draft)
            return screen(title, intro + content)
    focused_build = artifact_id
    if preparation_id:
        request = next((item for item in preparations if item["id"] == preparation_id), None)
        preparations = [request] if request else []
        focused_build = request.get("artifact", "") if request else ""
    elif artifact_id:
        preparations = []
    focused = bool(artifact_id or preparation_id)
    artifact_ids = {artifact["id"] for artifact in snapshot["artifacts"]}
    content = '<section id="builds" class="publishing-section">'
    if focused:
        content += '<p>' + _link("All prepared builds", "builds") + '</p>'
    content += '<div id="build-preparations">'
    if preparations and focused_build not in artifact_ids:
        content += ('<ul class="publishing-preparations">' if preparation_id else
                    '<div class="publishing-subheading"><h2>Recent preparations</h2></div><ul class="publishing-preparations">')
        visible_preparations = max(10, sum(item["state"] in _IN_PROGRESS for item in preparations))
        recent = {item["id"] for item in preparations[:visible_preparations]}
        preparations = sorted(preparations, key=lambda item: (item["id"] not in recent, -item["created"]))
        for index, request in enumerate(preparations):
            if index == visible_preparations:
                content += ('</ul><details class="publishing-disclosure publishing-older" data-publishing-card="older-preparations">'
                            '<summary>Older preparations</summary><ul class="publishing-preparations">')
            label, tone = {"queued": ("Queued", "active"), "running": ("Preparing", "active"),
                           "prepared": ("Prepared", "success"), "failed": ("Preparation failed", "error")}[request["state"]]
            project = projects[request["project"]]
            content += ('<li id="preparation-' + _escape(request["id"]) + '"><div class="publishing-heading"><strong>' +
                        _escape(project.get("title", project["id"])) +
                        '</strong>' + _status(label, tone) + '</div>')
            content += '<p class="publishing-muted">' + _source_fact(request.get("resolved_source") or request["source"]) + '</p>'
            if preparation_id and request["state"] in _IN_PROGRESS and not request.get("restore_archive"):
                content += '<p>Review and approve the upload here when preparation finishes.</p>'
            if preparation_id and request["state"] in _IN_PROGRESS:
                content += '<noscript>' + _link("Refresh preparation status", "builds", preparation=preparation_id) + '</noscript>'
            if request.get("restore_archive"):
                content += '<p>' + ("Restoring the reviewed archive from GitHub." if request["state"] in _IN_PROGRESS
                                   else "The reviewed archive was restored." if request["state"] == "prepared" else "Archive restore failed.") + '</p>'
            if request["state"] == "failed":
                if request.get("message"):
                    content += '<p>' + _escape(request["message"]) + '</p>'
                if secure and request.get("retry_source") and project.get("revision") == request["project_revision"]:
                    if active_id := preparing_projects.get(request["project"]):
                        content += _link("View current preparation", "builds", preparation=active_id)
                    else:
                        content += form("prepare-retry", _hidden("preparation", request["id"]), "Retry this archive selection",
                                        fragment="build-preparations")
                else:
                    content += _link("Return to destination", "destination", destination=project["id"])
                if (secure and not request.get("restore_archive") and project.get("github_repository")
                        and request["source"]["kind"] in {"github", "github-depots"}):
                    content += form("browse-releases", _hidden("project", project["id"]), "Choose another GitHub release")
            if request.get("artifact") in artifact_ids:
                content += _link("Review prepared build", "builds", build=request["artifact"], anchor="build-" + request["artifact"])
            content += '</li>'
        content += '</ul>'
        if len(preparations) > visible_preparations:
            content += '</details>'
    content += '</div>'
    visible_artifacts = [item for item in snapshot["artifacts"] if not focused or item["id"] == focused_build]
    if focused and (artifact_id and not visible_artifacts or preparation_id and not preparations):
        content += '<p class="empty">This prepared build or preparation is no longer available.</p>'
    elif preparation_id and focused_build and not visible_artifacts:
        content += '<p class="empty">The prepared build is no longer available.</p>'
    if not focused and not visible_artifacts:
        if projects:
            content += '<p class="empty">No prepared builds. <a href="/publishing">Choose a project’s build source</a> to prepare one.</p>'
        elif secure and providers:
            content += '<p class="empty">No publishing destinations yet. ' + _link("Add a destination", "new-destination") + ' to configure a build source.</p>'
        else:
            content += '<p class="empty">No prepared builds.</p>'
    for artifact in visible_artifacts:
        project = projects[artifact["project"]]
        service = project["provider"]
        destination = _destination(project)
        stale = project.get("revision") != artifact["project_revision"]
        damaged = artifact.get("invalid_snapshot")
        needs_restore = artifact.get("archive_needs_restore")
        reviews = artifact.get("text_reviews", {})
        missing_notes = {
            path for path in artifact["public_text"]
            if path not in reviews or not drafts.get(reviews[path], {}).get("review")
        }
        unresolved = unresolved_uploads.get((service, project["target"]))
        upload = existing_uploads.get(artifact["id"])
        if upload and upload["state"] in _RECONCILE:
            unresolved = unresolved or upload["id"]
        upload_blocked = bool(unresolved or upload)
        if stale:
            label, tone = "Reprepare for current destination", "attention"
        elif unresolved:
            label, tone = "Previous upload needs reconciliation", "attention"
        elif upload:
            label, tone = ("Upload in progress", "active") if upload["state"] in _IN_PROGRESS else ("Upload recorded", "success")
        elif damaged:
            label, tone = "Prepare again", "error"
        elif needs_restore:
            label, tone = "Archive needs restoration", "attention"
        elif missing_notes:
            label, tone = "Release notes need review", "attention"
        else:
            label, tone = "Prepared", "neutral"
        name = project.get("title", project["id"])
        summary = _record(artifact["build_id"], name if stale else name + " · " + destination, label, tone)
        fragment = "build-" + artifact["id"]
        if not focused:
            content += (f'<article class="publishing-list-row" id="{_escape(fragment)}">' + summary +
                        _link("Review build", "builds", build=artifact["id"], style="secondary") + '</article>')
            continue
        source = artifact.get("source") or {}
        content += _focused_build(fragment, summary) + '<dl class="publishing-facts">'
        content += _fact("Source", _source_fact(source)) + _fact("Files", str(artifact["file_count"]))
        if source.get("kind") == "github-depots":
            content += "".join(_fact("Depot " + depot, _escape(archive["asset"])) for depot, archive in source["depots"].items())
        content += '</dl>'
        if service == "butler" and "web_entry" in artifact:
            from lib.publishing_platforms import itch_browser_channel

            if itch_browser_channel(project["target"]):
                content += _web_build_check(artifact["web_entry"], _link("destination settings", "destination-settings", destination=project["id"]))
        details = '<dl class="publishing-facts">'
        if source.get("kind") == "archive":
            details += _fact("ZIP SHA-256", '<code>' + _escape(source["sha256"]) + '</code>')
        elif source.get("kind") == "github":
            details += _fact("Archive SHA-256", '<code>' + _escape(source["sha256"]) + '</code>')
        storage = artifact.get("archive_storage") or next(iter(artifact.get("depot_archives", {}).values()), None)
        if storage:
            details += _fact("Archive mount", '<code>' + _escape(storage["mount"]) + '</code>')
        details += _source_details(artifact) + _fact("SHA-256", '<code>' + _escape(artifact["digest"]) + '</code>') + '</dl>'
        previews = ""
        if not stale and upload_blocked:
            linked_run = unresolved or upload["id"]
            link = _run_href(linked_run)
            if unresolved:
                content += '<p><a href="' + _escape(link) + '">Reconcile the previous upload</a> before publishing to this destination.</p>'
            else:
                if upload["build_id"] and upload["build_id"] != artifact["build_id"]:
                    content += '<p>The same files were approved as <strong>' + _escape(upload["build_id"]) + '</strong>.</p>'
                content += '<p><a href="' + _escape(link) + '">View upload status</a></p>'
        elif stale or damaged:
            reason = "The destination configuration changed or is unavailable." if stale else "The retained snapshot changed or is unavailable."
            content += '<p>' + reason + ' ' + _link("Prepare the build again", "destination", destination=project["id"]) + ' before publishing.</p>'
        if not (stale or damaged):
            if service == "butler" and not needs_restore and (butler and secure or artifact.get("itch_preview")):
                previews = _disclose("itch.io file comparison", _itch_preview(artifact, form, fragment),
                                     opened=bool(artifact.get("itch_preview")))
            if service == "steamcmd" and not needs_restore and (steam and secure or artifact.get("steam_preview")):
                previews = _disclose("SteamPipe preview", _steam_preview(artifact, form, fragment),
                                     opened=bool(artifact.get("steam_preview")))
            if artifact["public_text"]:
                eligible = {item["id"] for item in snapshot["drafts"] if item["project"] == project["id"] and item["review"]
                            and item["project_revision"] == project.get("revision")}
                reviewed_options = [(key, label) for key, label in draft_options if key in eligible]
                content += '<div class="publishing-block"><h3>Bundled release notes</h3>'
                for path in artifact["public_text"]:
                    attached = drafts.get(reviews.get(path), {})
                    content += '<p><code>' + _escape(path) + '</code> · ' + ("Needs an exact text review" if path in missing_notes else "Review attached") + '</p>'
                    if path in missing_notes:
                        if attached and attached["state"] not in {"stale", "superseded", "withdrawn"}:
                            content += '<p>' + _link("Review the bundled text", "writing", anchor="draft-" + attached["id"]) + '</p>'
                        elif path in artifact.get("bundled_text", []):
                            content += form("artifact-draft", _hidden("artifact", artifact["id"]) + _hidden("path", path),
                                            "Prepare bundled text for review", fragment="writing")
                    if reviewed_options:
                        content += form("artifact-review", _hidden("artifact", artifact["id"]) + _hidden("path", path) +
                                        _select("draft", "Reviewed text revision", [("", "Choose a revision"), *reviewed_options]),
                                        "Attach reviewed release notes", fragment=fragment)
                if missing_notes.difference(artifact.get("bundled_text", [])) and not reviewed_options:
                    content += '<p>' + _link("Review the exact release text", "writing") + ' to attach it to this build.</p>'
                content += '</div>'
            if not (upload_blocked or missing_notes or needs_restore) and service in features.tools and secure:
                if service == "steamcmd":
                    visibility = "Steam uploads stage the build for a separate release step."
                elif project.get("hidden"):
                    visibility = "Butler will create this channel as hidden. Clear the hidden option in Projects before uploading to an existing channel."
                else:
                    visibility = "This upload can become available to players once itch.io processes it."
                content += '<div class="publishing-approval"><h3>Approve upload</h3><p>' + visibility + '</p>'
                content += form("upload", _hidden("artifact", artifact["id"]) +
                                _checkbox("confirmation", f'Approve {artifact["build_id"]} for {destination}', required=True),
                                "Publish to itch.io" if service == "butler" else "Upload to Steam", fragment="history", style="primary") + '</div>'
            elif not upload_blocked and service not in features.tools:
                content += '<p>' + _link("Check the publishing tool", "accounts") + ' for this destination.</p>'
        content += previews + _disclose("Checksums and build details", details)
        sibling_channels = [(candidate["id"], candidate["target"]) for candidate in projects.values()
                            if service == candidate["provider"] == "butler"
                            and candidate["target"] != project["target"]
                            and candidate["target"].split(":")[0] == project["target"].split(":")[0]]
        other_actions = ""
        if (artifact.get("archive_storage") or artifact.get("depot_archives")) and not stale:
            archives = "archives" if artifact.get("depot_archives") else "archive"
            restore_form = form("artifact-restore", _hidden("artifact", artifact["id"]),
                                "Restore reviewed " + archives + " from GitHub", fragment="build-preparations")
            if needs_restore and not upload_blocked:
                content += '<p>Restore the exact archive from GitHub or from your backup before approving again.</p>' + restore_form
            else:
                other_actions += restore_form
        if sibling_channels and not (stale or damaged or artifact["public_text"]):
            other_actions += form("promote-itch", _hidden("artifact", artifact["id"]) + _select("destination", "Destination channel", sibling_channels),
                                  "Prepare for another channel", fragment="builds")
        other_actions += form("artifact-remove", _hidden("artifact", artifact["id"]), "Remove unused prepared build", fragment="builds", style="danger")
        content += _disclose("Other build actions", other_actions) + '</div></article>'
    builds = content + '</section>'
    if view == "builds" and not workflow_only:
        return screen("Review build" if focused else "Prepared builds", intro + builds)
    content = '<section id="history" class="publishing-section">'
    if not snapshot["runs"]:
        content += '<p class="empty">No uploads or promotions yet.</p>'
    attention_ids = {run["id"] for run in attention}
    active_ids = set(active)
    history = sorted(snapshot["runs"], key=lambda row: (row["id"] != run_id,
        0 if row["id"] in attention_ids else 1 if row["id"] in active_ids else 2, -row["created"]))
    promotions = {run["release"]: run for run in reversed(history) if run["operation"] == "promote-beta"}
    unresolved_betas = {(run["project_config"]["target"], run["branch"].lower()): run
                        for run in promotions.values() if run["state"] in _RECONCILE}
    steam_reviews = {}
    seen_betas = set()
    branch_lists = {}
    rendered_at = time.time()
    by_recency = sorted(snapshot["releases"], key=lambda row: row["created"], reverse=True)
    visible_release_ids = {release["id"] for release in by_recency}
    for release in by_recency:
        if release.get("observed_at") and release["state"] in {"unknown", "promotion-queued"}:
            current = steam_reviews.get(release["run"])
            if not current or (release["state"] == "unknown" and current["state"] != "unknown"):
                steam_reviews[release["run"]] = release
    for release in by_recency:
        key = (release["run"], release["branch"].lower())
        if not release.get("observed_at") or key in seen_betas:
            continue
        seen_betas.add(key)
        if (release["state"] == "prepared-beta"
                and release["project_revision"] == projects[release["project"]].get("revision")):
            steam_reviews.setdefault(release["run"], release)
    for run in history:
        if saved := run.get("steam_branches"):
            app = run["project_config"]["target"]
            if (saved["checked_at"] >= rendered_at - _STEAM_BRANCH_CACHE_SECONDS
                    and saved["checked_at"] > branch_lists.get(app, {}).get("checked_at", 0)):
                branch_lists[app] = saved
    visible_runs = max(10, len(attention_ids | active_ids | ({run_id} if run_id else set())))
    for index, run in enumerate(history):
        if index == visible_runs:
            content += '<details class="publishing-disclosure publishing-older" data-publishing-card="older-runs"><summary>Older runs (' + str(len(history) - index) + ')</summary>'
        config = run["project_config"]
        fragment = "run-" + run["id"]
        location = config["target"] + " / " + run["branch"] if run.get("branch") else _destination(config)
        operation = "Steam beta promotion" if run["operation"] == "promote-beta" else "Steam upload" if config["provider"] == "steamcmd" else "itch.io upload"
        history_state = _RUN_STATES.get(run["state"], run["state"])
        if run["state"] == "running" and run.get("cancel_requested"):
            history_state = "Cancellation requested"
        if run["state"] in {"uploaded", "operator-confirmed"}:
            observed_state = run.get("itch_observation", {}).get("result")
            history_state = _ITCH_HISTORY.get(observed_state, history_state)
        summary = _record(run.get("build_id") or "Version unavailable", config.get("title", run["project"]) + " · " + location,
                          history_state, _run_tone(run), timestamp=run.get("finished", run["created"]))
        content += _record_start(fragment, summary, opened=run["id"] == run_id) + '<h3>' + operation + '</h3>'
        if run.get("message"):
            content += '<p>' + _escape(run["message"]) + '</p>'
        if run["operation"] == "upload" and run.get("needs_login") and secure and config["provider"] in features.tools:
            service = config["provider"]
            handoff = (" After signing in, reopen the prepared build and approve a new upload."
                       if run["state"] == "preflight-failed" and run.get("artifact") in artifact_ids else "")
            content += '<p>' + _link(f"Check {_PROVIDERS[service]} sign-in", "accounts", anchor="account-" + service) + '.' + handoff + '</p>'
        if run["operation"] == "upload" and run.get("artifact") in artifact_ids:
            content += '<p>' + _link("Return to the prepared build", "builds", build=run["artifact"]) + '</p>'
        if run["operation"] == "promote-beta" and run.get("release"):
            content += '<p>' + _link("View the Steam release", "releases", anchor="release-" + run["release"]) + '</p>'
        assigned = run.get("itch_assigned_build_id") if not run.get("receipt") else ""
        build_label = "BuildID assigned by Butler" if assigned else "Provider BuildID"
        content += '<dl class="publishing-facts">' + _fact(build_label, '<code>' + _escape(assigned or run.get("receipt") or "Unavailable") + '</code>')
        content += _fact("Run ID", '<code>' + _escape(run["id"]) + '</code>')
        if run.get("source"):
            content += _fact("Source", _source_fact(run["source"]))
            content += _source_details(run)
        if run.get("approved_by"):
            content += _fact("Approved by", _escape(run["approved_by"]))
        content += '</dl>'
        if config["provider"] == "steamcmd":
            content += '<p><a href="https://partner.steamgames.com/apps/builds/' + _escape(config["target"]) + '">Steamworks Builds &amp; Betas</a></p>'
        else:
            content += '<p><a href="' + _escape(editor_link(config).removesuffix("/devlog")) + '">Open itch.io game</a></p>'
            content += _run_detail(run)
            if status_build_id(run):
                if butler and run.get("itch_check", {}).get("state") not in _IN_PROGRESS:
                    content += form("itch-status", _hidden("run", run["id"]), "Check this BuildID on itch.io", fragment=fragment)
                content += ('<p class="publishing-muted">After the first upload, configure browser play or platform tags in '
                            '<a href="https://itch.io/dashboard" target="_blank" rel="noopener">the itch.io dashboard (new tab)</a>. '
                            'Open the game page to test browser play or download access.</p>')
            failure = failed_check(run)
            if failure:
                content += form("itch-allow-retry", _hidden("run", run["id"]) + _hidden("observed_at", str(failure["at"])),
                                "Record failed processing and allow retry", fragment=fragment, style="primary")
            if run.get("retry_authorized_by"):
                content += '<p>Retry allowed by ' + _escape(run["retry_authorized_by"]) + '.</p>'
                if run.get("artifact") in artifact_ids:
                    content += '<p>' + _link("Review the retained build for a new upload", "builds", build=run["artifact"]) + '</p>'
        if run["state"] in _IN_PROGRESS and not run.get("cancel_requested"):
            warning = ('<p>After dispatch, check the storefront for changes before approving another attempt.</p>'
                       if run["state"] == "running" else "")
            content += _disclose("Run controls", warning + form("cancel", _hidden("run", run["id"]),
                                 "Cancel beta promotion" if run["operation"] == "promote-beta" else "Cancel upload",
                                 fragment=fragment, style="danger"))
        if run["state"] in _RECONCILE and secure:
            content += '<div class="publishing-approval"><h4>Reconcile this run</h4>'
            if run["operation"] == "promote-beta":
                content += '<p>' + _link("Check the live beta in Steam releases", "releases", anchor="release-" + run["release"]) + ' before trying another promotion.</p>'
                outcomes = [("uploaded", "Promoted — I confirmed the BuildID"), ("not-submitted", "Not applied — I confirmed in Steamworks")]
            else:
                content += '<p>Check the provider before allowing another upload to this destination.</p>'
                outcomes = [("uploaded", "Uploaded — I checked the provider"), ("not-submitted", "Not submitted — safe to retry")]
            content += form("reconcile", _hidden("run", run["id"]) + _select("outcome", "Observed outcome", [
                ("", "Choose an outcome"), *outcomes]) + _input("receipt", "BuildID or evidence from provider"),
                "Record reconciliation", fragment=fragment, style="primary") + '</div>'
        if (steam and secure and config["provider"] == "steamcmd" and run["operation"] == "upload"
                and run["state"] in {"uploaded", "operator-confirmed"} and run.get("receipt")):
            project = projects[run["project"]]
            content += '<div class="publishing-block"><h4>Steam beta promotion</h4>'
            review = steam_reviews.get(run["id"])
            if review:
                labels = {"prepared-beta": "Open beta review", "promotion-queued": "View beta promotion status",
                          "unknown": "Reconcile beta promotion"}
                content += '<p>' + _link(labels[review["state"]] + ' · ' + review["branch"], "releases",
                                        anchor="release-" + review["id"]) + '</p>'
            if not project.get("revision") or project_revision(config, languages=project["languages"]) != project["revision"]:
                content += '<p>The destination settings changed after upload. Use Steamworks to manage this BuildID.</p>'
            else:
                controls = _steam_beta_controls(run, form, steam_key=steam_key, saved=branch_lists.get(config["target"]))
                content += _disclose("Check another beta branch", controls) if review else controls
                content += _disclose("Manual Steamworks handoff", form("release", _hidden("run", run["id"]) +
                                     _input("branch", "Branch in Steamworks", "default"), "Create Steamworks handoff",
                                     fragment="releases"))
            content += '</div>'
        content += '</div></details>'
    if len(history) > visible_runs:
        content += '</details>'
    history_section = content + '</section>'
    if view == "history" and not workflow_only:
        recent = organization[2]
        if recent:
            entries = "".join(f'<li><a href="{rollout_href(item["id"])}">{_escape(item["project"])} · '
                              f'{_escape(item["name"])} · {_escape(item["version"])}</a></li>' for item in recent)
            history_section += _panel("Track rollouts", '<ul class="publishing-track-targets">' + entries + '</ul>')
        return screen("Publish history", intro + history_section)
    releases = '<section id="releases" class="publishing-section"><h2>Steam releases</h2><p>Approve beta promotions here. Use Steamworks for default branch releases and rollbacks, then record the live BuildID here.</p>'
    if not snapshot["releases"]:
        releases += '<p class="empty">No Steam releases prepared. Start from a Steam upload in ' + _link("Publish history", "history") + '.</p>'
    for release in snapshot["releases"]:
        fragment = "release-" + release["id"]
        status = release["state"]
        project = projects[release["project"]]
        promotion = promotions.get(release["id"])
        prepared_beta = status == "prepared-beta"
        stale_beta = prepared_beta and release["project_revision"] != project.get("revision")
        missed_beta_review = release["id"] == beta_review_error
        expired_beta = prepared_beta and (missed_beta_review or rendered_at > release["observed_at"] + BETA_REVIEW_SECONDS)
        tone = "success" if status in {"verified", "operator-confirmed"} else "attention" if status in {"prepared-beta", "unknown", "awaiting-steamworks"} else "neutral"
        label = ("Destination changed" if stale_beta else "Branch check expired" if expired_beta
                 else _RELEASE_STATES.get(status, _RUN_STATES.get(status, status)))
        summary = _record("BuildID " + release["build_id"], project.get("title", project["id"]) + " · " + release["branch"], label, tone)
        releases += _record_start(fragment, summary, opened=missed_beta_review or release["id"] == open_release_id)
        if missed_beta_review:
            releases += '<p role="alert">The Steam beta review expired. Check the branch again and approve the new review.</p>'
        releases += '<p><a href="' + _escape(release["link"]) + '">Steamworks Builds &amp; Betas</a></p>'
        if prepared_beta:
            previous = release["previous_build"] if release["previous_build"] != "0" else "No live build"
            releases += '<dl class="publishing-facts">' + _fact("Previous BuildID", _escape(previous))
            access = "Password required" if release.get("audience") == "password-required" else "Check in Steamworks"
            releases += _fact("Branch checked", _time(release["observed_at"])) + _fact("Branch access", access) + '</dl>'
            blocking_beta = unresolved_betas.get((project["target"], release["branch"].lower()))
            if stale_beta:
                releases += '<p>The destination settings changed. Use Steamworks to manage this BuildID.</p>'
            elif blocking_beta:
                blocking_url = ("#release-" + blocking_beta["release"] if blocking_beta["release"] in visible_release_ids
                                else _run_href(blocking_beta["id"]))
                releases += ('<p><a href="' + _escape(blocking_url) + '">Reconcile the previous Steam promotion</a>'
                             ' for this branch before approving another.</p>')
            elif steam and secure and not steam_key:
                releases += '<p>' + _link("Save a Steam publisher API key", "accounts", anchor="steamworks-api") + ' to continue.</p>'
            elif steam_key and expired_beta:
                releases += '<p>Check the same beta branch again to review its current BuildID.</p>'
                releases += form("beta-prepare", _hidden("run", release["run"]) + _hidden("branch", release["branch"]),
                                 "Check branch again", fragment="releases", style="primary")
            elif steam_key:
                releases += '<div class="publishing-approval"><h3>Approve beta promotion</h3><p>The branch check is valid for five minutes after preparation.</p>'
                releases += '<p><a href="' + _escape(_run_href(release["run"])) + '">Return to the upload</a> to see its source and receipt.</p>'
                releases += form("beta-promote", _hidden("release", release["id"]) +
                                 _checkbox("confirmation", f'Approve BuildID {release["build_id"]} for {release["branch"]}', required=True),
                                 "Promote to Steam beta", fragment=fragment, style="primary") + '</div>'
        if check := release.get("live_check"):
            build = check["build_id"]
            seen = ("Live BuildID " + _escape(build) if build and build != "0" else
                    "Steam reports no live build" if build == "0" else "Steam did not report an eligible beta branch")
            releases += '<p>' + seen + ' · checked ' + _time(check["at"]) + '.</p>'
        if (status in {"preflight-failed", "not-submitted", "cancelled"} and release.get("observed_at") and steam_key
                and release["project_revision"] == project.get("revision")):
            releases += '<p>Check the branch again to prepare a fresh approval for this BuildID.</p>'
            releases += form("beta-prepare", _hidden("run", release["run"]) + _hidden("branch", release["branch"]),
                             "Check branch again", fragment="releases", style="primary")
        if status == "promotion-queued" and promotion:
            releases += '<p><a href="' + _escape(_run_href(promotion["id"])) + '">View promotion progress</a></p>'
        elif status == "unknown":
            if steam_key:
                releases += form("steam-beta-check", _hidden("release", release["id"]), "Check live BuildID on Steam", fragment=fragment)
            if promotion:
                releases += ('<p><a href="' + _escape(_run_href(promotion["id"])) + '">Record the outcome manually</a>'
                             ' after checking Steamworks.</p>')
        elif status == "awaiting-steamworks" and release.get("project_revision") == project.get("revision"):
            releases += '<p>Confirm the live BuildID after checking Steamworks. Linked posts stay held until confirmation.</p>'
            releases += form("release-confirm", _hidden("release", release["id"]) + _input("build_id", "BuildID now live on this branch"),
                             "Record Steamworks release", fragment=fragment, style="primary")
        elif status == "awaiting-steamworks":
            releases += '<p>The destination settings changed. Use Steamworks to verify this release.</p>'
        releases += '</div></details>'
    releases += '</section>'
    if workflow_only:
        return (intro + builds + history_section + releases + _release_overview(snapshot, projects) +
                _render_schedules(snapshot["jobs"], projects, artifact_ids, form, secure=secure) + "".join(progress.values()))
    if view == "releases":
        return screen("Steam releases", intro + releases)
    if view == "jobs":
        return screen("Preparation schedules", intro + _render_schedules(snapshot["jobs"], projects, artifact_ids, form, secure=secure))
    if view == "release-overview":
        return screen("GitHub release activity", intro + _release_overview(snapshot, projects))
    if view == "build-jobs":
        watch = f' data-publishing-build-jobs="{BUILD_STATUS_PATH}"' if any(
            project_build_sources(item) for item in snapshot["projects"]) else ""
        build_jobs = ('<section id="build-jobs" class="publishing-section"' + watch +
                      '><p>Check whether your builder or GitHub Actions has produced a build.</p>'
                      '<p class="publishing-error" data-build-job-error role="status"></p>'
                      + render_build_jobs(state, snapshot["projects"]) + '</section>')
        return screen("Build jobs", intro + build_jobs)
    project_options = [(item["id"], item.get("title", item["id"]) + " → " + item["target"]) for item in snapshot["projects"]]
    linked_reviews = {draft_id for artifact in snapshot["artifacts"] for draft_id in artifact.get("text_reviews", {}).values()}
    source_options = [(item["id"], item["title"] + " · " + item["language"]) for item in snapshot["drafts"] if not item["source"]]
    release_options = [(item["id"], item["build_id"] + " · " + item["branch"]) for item in snapshot["releases"]]
    release_ids = {key for key, _ in release_options}
    content = '<section id="writing" class="publishing-section"><h2>Writing and translations</h2><p>Review the final text for each language and destination before opening the storefront editor.</p>'
    if secure and project_options:
        content += '<div class="publishing-card">'
        content += _disclose("Import a draft or translation", form("draft", _select("project", "Project", project_options) +
                             _input("language", "Language", "en") + _input("title", "Final title") +
                             '<label class="publishing-wide">Final body<textarea name="body" rows="10" required></textarea></label>' +
                             _fieldset("Revision links", _select("source", "Source revision (required for translations)", source_options, optional=True) +
                                       _select("replaces", "Replaces revision", draft_options, optional=True)) +
                             _fieldset("Handoff options", _select("release", "Wait for release", release_options, optional=True) +
                                       _input("publish_at", "Scheduled handoff time", required=False,
                                              hint="Use ISO 8601 with Z or an offset. Leave blank for a manual handoff.") +
                                       _input("late_minutes", "Allowed lateness (minutes)", "60", kind="number")),
                             "Save draft for review", fragment="writing", style="primary"))
        if features.prompts:
            content += _disclose("Draft with an agent", form("writing-task", _select("project", "Project", project_options) +
                                 _input("language", "Draft or translation language", "es") +
                                 _select("source", "Source revision for translation", source_options, optional=True) +
                                 _input("instructions", "Writing instructions and facts to use"), "Prepare agent writing task"))
        content += '</div>'
    if not snapshot["drafts"]:
        content += '<p class="empty">No release drafts yet.</p>'
    recent_drafts = snapshot["drafts"][:40]
    referenced_drafts = [draft for draft in snapshot["drafts"][40:] if draft["id"] in linked_reviews]
    for draft in (*recent_drafts, *referenced_drafts):
        fragment = "draft-" + draft["id"]
        status = draft["state"]
        tone = "success" if status in {"approved", "operator-confirmed"} else "active" if status == "awaiting-editor" else "attention"
        summary = _record(draft["title"], draft["project"] + " · " + draft["destination"] + " · " + draft["language"],
                          _DRAFT_STATES.get(status, status), tone)
        content += _record_start(fragment, summary)
        content += '<div class="publishing-comparison">'
        if draft["source"] in drafts:
            source = drafts[draft["source"]]
            content += '<div><h3>Source (' + _escape(source["language"]) + ')</h3><pre>' + _escape(source["title"] + "\n\n" + source["body"]) + '</pre></div>'
        content += '<div><h3>Final text (' + _escape(draft["language"]) + ')</h3><pre>' + _escape(draft["title"] + "\n\n" + draft["body"]) + '</pre></div></div>'
        timing = _time(draft["publish_at"]) if draft["publish_at"] else "Manual handoff"
        content += '<dl class="publishing-facts">' + _fact("Revision ID", '<code>' + _escape(draft["id"]) + '</code>')
        if draft.get("bundled_path"):
            content += _fact("Bundled file", '<code>' + _escape(draft["bundled_path"]) + '</code>')
        else:
            content += _fact("Handoff", timing)
        if draft["publish_at"]:
            content += _fact("Allowed lateness", str(draft["late_minutes"]) + " minutes")
        if draft["release"] in release_ids:
            content += _fact("Required release", _link("View linked release", "releases", anchor="release-" + draft["release"]))
        elif draft["release"]:
            content += _fact("Required release", '<code>' + _escape(draft["release"]) + '</code>')
        if draft["review"]:
            content += _fact("Reviewed by", _escape(draft["review"]["principal"]))
        content += '</dl>'
        if draft["state"] not in {"superseded", "stale", "operator-confirmed", "withdrawn"}:
            review = form("review", _hidden("draft", draft["id"]) + _hidden("hash", draft["hash"]) +
                          _select("decision", "Human review decision", [("", "Choose a decision"),
                                  ("changes", "Request changes or revoke approval"), ("approve", "Approve this exact text and destination")]),
                          "Record human review", fragment=fragment, style="primary")
            content += _disclose("Change the review decision", review) if draft["review"] else review
        if draft["review"]:
            if draft["state"] == "approved" and not draft.get("bundled_path"):
                content += form("handoff", _hidden("draft", draft["id"]), "Begin storefront editor handoff", fragment=fragment, style="primary")
            content += form("export", _hidden("draft", draft["id"]), "Export reviewed text")
        if draft["state"] == "awaiting-editor":
            project = projects[draft["project"]]
            content += '<p><a href="' + _escape(editor_link(project)) + '">Open provider post editor</a>. Recheck any formatting or text you change before publishing.</p>'
            content += form("post-confirm", _hidden("draft", draft["id"]) + _input("url", "Published post address", kind="url") +
                            _input("confirmation", "Type reviewed to confirm the storefront text matches this revision"),
                            "Record published post", fragment=fragment, style="primary")
        content += '</div></details>'
    return screen("Writing and translations", intro + content + '</section>')


FIELDS = {
    "steam-branches": {"run"}, "steam-beta-check": {"release"},
    "steam-api": {"key"}, "beta-prepare": {"run", "branch"}, "beta-promote": {"release", "confirmation"}, "promote-itch": {"artifact", "destination"},
    "itch-key": {"api_key"}, "login": {"provider", "username"}, "login-input": {"id", "challenge", "response"},
    "login-cancel": {"id"}, "logout": {"provider", "confirmation"},
    "project": {"id", "repository", "provider", "target", "depot", "username", "record", "hidden", "build_root", "archive_root",
                "github_repository", "github_workflow", "github_asset", "github_private", "github_prerelease", "github_storage", "github_unwrap",
                "title", "gogs_repository", "extra_depots", "github_attest", "github_depot_assets", "create"},
    "prepare": {"project", "tag", "asset", "latest", "archive", "revision", "remember", "track"},
    "prepare-depots": {"project", "tag", "revision", "remember"},
    "prepare-retry": {"preparation"},
    "upload": {"artifact", "confirmation"}, "artifact-review": {"artifact", "path", "draft"},
    "artifact-draft": {"artifact", "path"}, "artifact-restore": {"artifact"}, "artifact-remove": {"artifact"}, "cancel": {"run"},
    "reconcile": {"run", "outcome", "receipt"}, "itch-status": {"run"}, "itch-allow-retry": {"run", "observed_at"},
    "itch-preview": {"artifact"}, "steam-preview": {"artifact"},
    "release": {"run", "branch"}, "release-confirm": {"release", "build_id"},
    "schedule": {"project", "interval", "source"}, "job": {"job", "action"}, "job-edit": {"job", "interval"}, "writing-task": {"project", "language", "source", "instructions"},
    "draft": {"project", "language", "title", "body", "source", "replaces", "release", "publish_at", "late_minutes"},
    "review": {"draft", "hash", "decision"}, "export": {"draft"}, "handoff": {"draft"}, "post-confirm": {"draft", "url", "confirmation"},
    "group-save": {"group", "title"}, "group-remove": {"group"},
    "track-save": {"group", "track", "revision", "name", "steam", "branch", "itch", "edition"},
    "track-remove": {"track", "revision"}, "rollout-start": {"track", "revision", "version", "source_revision", "remember"},
    "rollout-retry": {"rollout", "destination"}, "rollout-approve": {"rollout", "revision", "confirmation"},
    "rollout-steam": {"rollout", "build_id"}, "rollout-itch-check": {"rollout", "destination"},
    "rollout-restore": {"rollout", "artifact"}, "rollout-itch-allow-retry": {"rollout", "run", "observed_at"},
}
STEAM_LOOKUPS = frozenset({"steam-branches", "steam-beta-check", "beta-prepare"})
STEAM_API_ACTIONS = STEAM_LOOKUPS | {"steam-api", "beta-promote"}


def publishing_action(state, action: str, values: dict[str, str]) -> dict | None:
    dynamic_prefix = {"prepare-depots": "depot_", "rollout-start": "archive."}.get(action)
    fields = {key for key in values if not dynamic_prefix or not key.startswith(dynamic_prefix)}
    if action not in FIELDS or fields - FIELDS[action]:
        raise ValueError("Invalid publishing action")
    manager = state.publishing
    principal = state.manifest["username"]
    if action in {"upload", "beta-promote", "rollout-approve"} and values.get("confirmation") != "yes":
        raise ValueError("Approve the exact build and destination before publishing")
    if action in {"group-save", "group-remove", "track-save", "track-remove",
                  "rollout-start", "rollout-retry", "rollout-approve", "rollout-steam", "rollout-itch-check",
                  "rollout-restore", "rollout-itch-allow-retry"}:
        from lib import publishing_rollouts as rollouts

        tools = state.features().tools
        if action == "group-save":
            group = rollouts.save_group(manager, values["title"], values.get("group", ""))
            return {"fragment": "publishing-project-" + group["id"]}
        if action == "group-remove":
            rollouts.remove_group(manager, values["group"])
            return {"fragment": "projects"}
        if action == "track-save":
            steam = values.get("steam", "")
            branch = values.get("branch", "") if steam else ""
            track = rollouts.save_track(manager, values["group"], values["name"], steam, branch,
                                        values.get("itch", "").split(), track_id=values.get("track", ""),
                                        expected=values.get("revision", ""), edition=values.get("edition", ""))
            return {"fragment": "publishing-track-" + track["id"]}
        if action == "track-remove":
            return {"fragment": "publishing-project-" + rollouts.remove_track(manager, values["track"], values["revision"])}
        if action == "rollout-start":
            if "remember" in values and values["remember"] != "yes":
                raise ValueError("Invalid archive mapping preference")
            rollout = rollouts.start_rollout(manager, values["track"], values["revision"], values["version"], tools,
                                             source_revision=values.get("source_revision"),
                                             remember=values.get("remember") == "yes",
                                             archives={key: value for key, value in values.items() if key.startswith("archive.")})
            manager.start_worker(queue="preparation")
            return {"rollout": rollout["id"]}
        rollout_id = values["rollout"]
        if action == "rollout-retry":
            rollouts.retry_rollout_preparation(manager, rollout_id, values["destination"], tools)
            manager.start_worker(queue="preparation")
        elif action == "rollout-itch-check":
            rollouts.check_rollout_channel(manager, rollout_id, values["destination"], tools)
            manager.start_worker(queue="preparation")
        elif action == "rollout-restore":
            rollouts.restore_rollout_archive(manager, rollout_id, values["artifact"])
            manager.start_worker(queue="preparation")
        elif action == "rollout-itch-allow-retry":
            rollouts.allow_rollout_itch_retry(manager, rollout_id, values["run"], values["observed_at"], principal)
        elif action == "rollout-approve":
            rollouts.approve_rollout(manager, rollout_id, values["revision"], principal, tools)
            manager.start_worker()
        else:
            rollouts.confirm_steam(manager, rollout_id, values["build_id"], principal)
        return {"rollout": rollout_id}
    elif action == "steam-api":
        set_api_key_from_panel(manager, values["key"])
    elif action == "steam-branches":
        refresh_branches(manager, values["run"])
        return {"fragment": "run-" + values["run"]}
    elif action == "steam-beta-check":
        check_unknown_beta(manager, values["release"])
        return {"fragment": "release-" + values["release"]}
    elif action == "beta-prepare":
        release = prepare_beta(manager, values["run"], values["branch"])
        return {"fragment": "release-" + release["id"]}
    elif action == "beta-promote":
        run = queue_beta(manager, values["release"], principal=principal)
        manager.start_worker()
        return {"run": run["id"]}
    elif action == "promote-itch":
        artifact = manager.prepare_itch_promotion(values["artifact"], values["destination"])
        return {"fragment": "build-" + artifact["id"]}
    elif action == "itch-key":
        if "butler" not in state.features().tools:
            raise ValueError("Install Butler before saving an itch.io key")
        state.publishing_auth.save_butler_key(values["api_key"])
    elif action == "login":
        state.publishing_auth.begin(values["provider"], values.get("username", ""))
    elif action == "login-input":
        state.publishing_auth.respond(values["id"], values["challenge"], values["response"])
    elif action == "login-cancel":
        state.publishing_auth.cancel(values["id"])
    elif action == "logout":
        if values["confirmation"] != "remove":
            raise ValueError("Confirm removal")
        state.publishing_auth.logout(values["provider"])
    elif action == "project":
        from lib.publishing_project_import import github_repository

        github = github_repository(values["github_repository"]) if values.get("github_repository") else ""
        saved = manager.save_project(values["id"], values.get("repository", ""), values["provider"], values["target"],
                             depot=values.get("depot", ""), username=values.get("username", ""), record=values["record"],
                             hidden=values.get("hidden") == "yes", build_root=values.get("build_root", ""),
                             archive_root=values.get("archive_root", ""), github_repository=github,
                             github_workflow=values.get("github_workflow", "").strip() if "github_workflow" in values else None,
                             github_asset=values.get("github_asset", ""),
                             github_private=values["github_private"] == "yes" if "github_private" in values else None,
                             github_prerelease=values.get("github_prerelease") == "yes",
                             github_storage=values.get("github_storage") if values.get("github_repository") else None,
                             github_unwrap=values.get("github_unwrap") == "yes",
                             extra_depots=values.get("extra_depots"), github_attest=values.get("github_attest") == "yes",
                             github_depot_assets=values.get("github_depot_assets"),
                             title=values.get("title"), gogs_repository=values.get("gogs_repository"),
                             create_only=values.get("create") == "yes")
        return {"fragment": ("project-" if values.get("create") == "yes" else "destination-settings-") + saved["id"]}
    elif action == "prepare":
        from lib.publishing_preparation import queue_preparation

        pin, asset = "", values.get("asset", "")
        if "archive" in values:
            pin, separator, asset = values["archive"].partition("|")
            if not pin or not separator or not asset or "asset" in values:
                raise ValueError("Choose a GitHub release archive")
        request = queue_preparation(manager, values["project"], tag=values.get("tag", ""), asset=asset,
                                    latest=values.get("latest") == "yes", archive_pin=pin,
                                    expected_revision=values.get("revision", ""), remember=values.get("remember", ""),
                                    single_itch_track=values.get("track", ""))
        manager.start_worker(queue="preparation")
        return {"fragment": "preparation-" + request["id"]}
    elif action == "prepare-depots":
        from lib.publishing_preparation import queue_preparation

        request = queue_preparation(manager, values["project"], tag=values["tag"], expected_revision=values["revision"],
                                    depots={key.removeprefix("depot_"): value for key, value in values.items() if key.startswith("depot_")},
                                    remember=values.get("remember", ""))
        manager.start_worker(queue="preparation")
        return {"fragment": "preparation-" + request["id"]}
    elif action == "prepare-retry":
        from lib.publishing_preparation import retry_preparation

        request = retry_preparation(manager, values["preparation"])
        manager.start_worker(queue="preparation")
        return {"fragment": "preparation-" + request["id"]}
    elif action == "itch-preview":
        if "butler" not in state.features().tools:
            raise ValueError("Install Butler before comparing builds")
        queue_preview(manager, values["artifact"])
        manager.start_worker(queue="preparation")
    elif action == "steam-preview":
        if "steamcmd" not in state.features().tools:
            raise ValueError("Install SteamCMD before previewing a build")
        queue_steam_preview(manager, values["artifact"])
        manager.start_worker(queue="preparation")
    elif action == "upload":
        run = manager.upload(values["artifact"], principal=principal)
        if run["state"] == "queued":
            manager.start_worker()
        return {"run": run["id"]}
    elif action == "artifact-review":
        manager.authorize_artifact_text(values["artifact"], values["path"], values["draft"])
        return {"fragment": "build-" + values["artifact"]}
    elif action == "artifact-draft":
        draft = manager.prepare_bundled_text(values["artifact"], values["path"])
        return {"fragment": "draft-" + draft["id"]}
    elif action == "artifact-restore":
        from lib.publishing_preparation import queue_archive_restore

        request = queue_archive_restore(manager, values["artifact"])
        manager.start_worker(queue="preparation")
        return {"fragment": "preparation-" + request["id"]}
    elif action == "artifact-remove":
        manager.remove_artifact(values["artifact"])
        return {"fragment": "builds"}
    elif action == "cancel":
        manager.cancel(values["run"])
        return {"run": values["run"]}
    elif action == "reconcile":
        manager.reconcile_from_panel(values["run"], values["outcome"], values["receipt"], principal)
        return {"run": values["run"]}
    elif action == "itch-status":
        if "butler" not in state.features().tools:
            raise ValueError("Install Butler before checking itch.io status")
        queue_check(manager, values["run"])
        manager.start_worker(queue="preparation")
        return {"run": values["run"]}
    elif action == "itch-allow-retry":
        allow_retry_from_panel(manager, values["run"], values["observed_at"], principal)
        return {"run": values["run"]}
    elif action == "release":
        release = manager.create_release(values["run"], values["branch"])
        return {"fragment": "release-" + release["id"]}
    elif action == "release-confirm":
        manager.confirm_release_from_panel(values["release"], values["build_id"], principal)
        return {"fragment": "release-" + values["release"]}
    elif action == "schedule":
        job = manager.schedule(values["project"], int(values["interval"]), source=values.get("source", ""))
        return {"fragment": "job-" + job["id"]}
    elif action == "job":
        manager.job_action(values["job"], values["action"])
        return {"fragment": "jobs" if values["action"] == "remove" else "job-" + values["job"]}
    elif action == "job-edit":
        manager.edit_schedule(values["job"], int(values["interval"]))
        return {"fragment": "job-" + values["job"]}
    elif action == "writing-task":
        return manager.writing_task(values["project"], values["language"], values["instructions"], source=values.get("source", ""))
    elif action == "draft":
        draft = manager.draft(values["project"], values["language"], values["title"], values["body"], source=values.get("source", ""),
                      replaces=values.get("replaces", ""), release=values.get("release", ""), publish_at=utc_instant(values.get("publish_at", "")), late_minutes=int(values["late_minutes"]))
        return {"fragment": "draft-" + draft["id"]}
    elif action == "review":
        if values["decision"] not in {"approve", "changes"}:
            raise ValueError("Choose a review decision")
        manager.review_from_panel(values["draft"], values["hash"], principal, approve=values["decision"] == "approve")
        return {"fragment": "draft-" + values["draft"]}
    elif action == "export":
        return manager.export(values["draft"])
    elif action == "handoff":
        manager.export(values["draft"], dispatch=True)
        return {"fragment": "draft-" + values["draft"]}
    elif action == "post-confirm":
        if values["confirmation"] != "reviewed":
            raise ValueError("Confirm final provider text review")
        manager.confirm_post_from_panel(values["draft"], values["url"], principal)
        return {"fragment": "draft-" + values["draft"]}
    return None


_STYLE = '''
.publishing { --publishing-padding: clamp(12px, 2vw, 20px); }
.publishing a { color: var(--accent); text-underline-offset: .18em; }
.publishing-nav, .publishing-activity, .publishing-links, .publishing-actions {
  display: flex; flex-wrap: wrap; align-items: center; gap: 4px 14px;
}
.publishing-nav {
  gap: 4px; padding-bottom: 4px; border-bottom: 1px solid var(--divider);
}
.publishing-nav a, .publishing-activity a {
  display: inline-flex; align-items: center; min-height: 44px; padding: 6px 10px;
  border-radius: 6px; font-weight: 650;
}
.publishing-nav a { text-decoration: none; }
.publishing-nav a:hover { text-decoration: underline; background: var(--accent-soft); }
.publishing-nav a[aria-current="page"] { color:var(--workspace); background:var(--workspace-soft); box-shadow:inset 0 -2px var(--workspace); }
.publishing-links a, .publishing-breadcrumb a, .publishing-github-picker a {
  display:inline-flex; align-items:center; min-height:44px; max-width:100%;
}
.publishing-screen :is(label, .publishing-form, .publishing-card, .publishing-flow) { min-width:0; }
.publishing-screen .publishing-card { border-color:var(--divider); }
.publishing-screen .publishing-disclosure { border-color:var(--divider); }
.publishing-screen .publishing-disclosure > summary { min-height:44px; align-content:center; }
.publishing-screen .publishing-form :is(input:not([type=checkbox]),textarea,select) { min-width:0; font-weight:400; }
.publishing-screen .publishing-form select { width:100%; }
.publishing-fields > label:not(.publishing-checkbox) { align-self:end; }
.publishing-screen .publishing-form .publishing-actions { gap:10px; }
.publishing-screen .publishing-github-picker { grid-template-columns:minmax(0,1fr); padding:12px; background:var(--bg); border-radius:8px; }
.publishing-github-picker select[size] { padding:4px; background-image:none; }
.publishing-github-picker option { padding:5px 6px; }
.publishing-github-picker [data-github-results-status] { color:var(--muted); font-size:.9rem; }
.publishing-github-picker [data-github-results-status][data-error] { color:var(--bad); }
.publishing-github-picker :is(label,select)[hidden] { display:none; }
.publishing-github-picker [data-github-retry][hidden] { display:none; }
.publishing-screen [role=alert]:focus { outline:3px solid var(--accent); outline-offset:2px; }
@media(max-width:35rem) {
  .publishing-nav { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); font-size:.875rem; }
  .publishing-nav a { padding:5px 7px; }
  .publishing-screen .publishing-github-picker { padding:10px; }
}
.publishing-screen { max-width: 72rem; margin-inline: auto; overflow-wrap: anywhere; }
.publishing-screen > .publishing-nav { margin-bottom: 20px; }
.publishing-screen-intro, .publishing-list-row {
  display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 6px 16px;
}
.publishing-screen-intro { margin-bottom: 12px; }
.publishing-breadcrumb { margin: 0; color: var(--muted); }
.publishing-list-row { padding: 14px 16px; border-bottom: 1px solid var(--line); }
.publishing-list-row h2, .publishing-list-row h3 { margin: 0; font-size: 1.08rem; }
.publishing-list-row p { margin: 4px 0 0; color: var(--muted); }
.publishing-screen-card h2 { margin: 0; font-size: 1.12rem; }
.publishing-tool-grid { display: grid; grid-template-columns: repeat(auto-fit,minmax(min(100%,16rem),1fr)); gap: 12px; }
.publishing-tool-grid .publishing-card { margin: 0; }
.publishing-focus-heading {
  display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap;
  margin: 0; padding: 12px var(--publishing-padding); font-size: 1.1rem;
}
a.publishing-button { display: inline-flex; align-items: center; padding: 8px 12px; border-radius: 6px; text-decoration: none; font-weight: 700; }
.publishing a.publishing-button.primary { color: var(--bg); background: var(--accent); }
.publishing a.publishing-button:hover { text-decoration: underline; }
.publishing-activity { list-style: none; padding: 0; margin: 12px 0 0; }
.publishing-activity a { background: var(--accent-soft); }
.publishing-activity a.attention { color: var(--warning); background: color-mix(in srgb, var(--warning) 12%, var(--panel)); }
.publishing-section { margin-top: 30px; }
.publishing-section > h2 { margin-bottom: 12px; }
.publishing-section > p:not(.empty) { color: var(--muted); margin: 0 0 12px; }
.publishing [id] { scroll-margin-block-start: 18px; }
.publishing-card {
  min-width: 0; padding: var(--publishing-padding); margin: 10px 0;
  background: var(--panel); border: 1px solid var(--line); border-radius: 10px;
}
.publishing-card:is(:target, :has(> :target)) { outline: 2px solid var(--accent); outline-offset: 2px; }
.publishing-section:target > h2 { color: var(--accent); }
.publishing-card h3, .publishing-card h4 { margin: 0; }
.publishing-card p { margin: 8px 0; }
.publishing-card > :last-child, .publishing-record-content > :last-child { margin-bottom: 0; }
.publishing-grid, .publishing-comparison {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 280px), 1fr)); gap: 12px;
}
.publishing-grid > .publishing-card { margin: 0; }
.publishing-project-actions { display: flex; flex-wrap: wrap; gap: 8px; margin: 12px 0; }
.publishing-project-actions .publishing-form { margin: 0; }
.publishing-project-progress:not(:empty) { margin: 10px 0; }
.publishing-project-progress a {
  display: inline-flex; align-items: center; min-height: 44px; max-width: 100%;
  padding: 8px 12px; border-radius: 6px; background: var(--accent-soft);
  font-weight: 650; overflow-wrap: anywhere;
}
.publishing-session, .publishing-approval {
  padding: var(--publishing-padding); border: 1px solid var(--line); border-radius: 8px; background: var(--bg);
}
.publishing-session, .publishing-approval { border-inline-start: 3px solid var(--accent); }
.publishing-approval { background: color-mix(in srgb, var(--accent-soft) 45%, var(--panel)); }
.publishing-heading, .publishing-subheading {
  display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 6px 16px;
}
.publishing-subheading h3 { margin: 4px 0; font-size: 1rem; }
.publishing-destination { font: .9rem "DejaVu Sans Mono", monospace; }
.publishing-muted, .publishing-record > span, .publishing-record-status time { color: var(--muted); }
.publishing-muted, .publishing-activity, .publishing-record > span, .publishing-record-status time { font-size: .85rem; }
.publishing-error { color: var(--bad); }
.publishing-error:empty { margin: 0; }
.publishing-status {
  --status-ink: var(--muted);
  padding: 3px 8px; border-radius: 6px; color: var(--status-ink);
  background: color-mix(in srgb, var(--status-ink) 10%, var(--panel));
  font-size: .8rem; font-weight: 650;
}
.publishing-status.active { --status-ink: var(--accent); }
.publishing-status.attention { --status-ink: var(--warning); }
.publishing-status.error { --status-ink: var(--bad); }
.publishing-status.success { --status-ink: var(--ok); }
.publishing-preparations {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 245px), 1fr)); gap: 8px;
  list-style: none; padding: 0; margin: 8px 0 16px;
}
.publishing-preparations li { padding: 10px 12px; border: 1px solid var(--line); border-radius: 8px; background: var(--panel); }
.publishing-preparations li:target { outline: 2px solid var(--accent); outline-offset: 2px; }
.publishing-preparations p { margin: 4px 0; }
[data-build-job-list] { display: grid; gap: 12px; }
[data-build-job-list] article { min-width: 0; overflow-wrap: anywhere; }
[data-build-job-list] .publishing-preparations a { display: flex; justify-content: space-between; gap: 12px; }
[data-build-job-list] .publishing-preparations a:focus-visible { outline-offset: 4px; }
.publishing-record-card { padding: 0; }
.publishing-summary {
  width: 100%; display: grid; grid-template-columns: 12px minmax(0, 1fr) minmax(0, 42%);
  align-items: center; gap: 4px 12px; padding: 12px var(--publishing-padding);
  border-radius: 9px; color: var(--text); list-style: none;
}
.publishing-summary::-webkit-details-marker { display: none; }
.publishing-summary::before {
  content: ""; width: 7px; height: 7px; margin-left: 1px; color: var(--accent);
  border: solid currentColor; border-width: 0 2px 2px 0; transform: rotate(-45deg);
}
.publishing-record-card[open] > .publishing-summary::before { transform: translateY(-2px) rotate(45deg); }
.publishing-summary:hover, .publishing-record-card[open] > .publishing-summary { background: var(--accent-soft); }
.publishing-record { display: grid; gap: 2px; min-width: 0; }
.publishing-record-status { display: grid; justify-items: end; gap: 4px; text-align: end; }
.publishing-record-content { padding: var(--publishing-padding); border-top: 1px solid var(--line); }
.publishing-facts {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 190px), 1fr)); gap: 8px 16px;
  padding: 10px 12px; margin: 0 0 12px; border-radius: 8px; background: var(--bg);
}
.publishing-facts dt { color: var(--muted); font-size: .82rem; }
.publishing-facts dd { margin: 2px 0 0; }
.publishing-disclosure { margin-top: 4px; border-top: 1px solid var(--line); }
.publishing-disclosure > summary { font-weight: 650; }
.publishing-disclosure > summary:hover { text-decoration: underline; }
.publishing-card > .publishing-disclosure:first-child { border-top: 0; margin-top: -5px; }
.publishing-older { padding-inline: 4px; }
.publishing-block { margin-bottom: 12px; padding-bottom: 8px; }
.publishing-form {
  display: flex; flex-wrap: wrap; align-items: end; gap: 12px; margin: 12px 0 16px;
}
.publishing-form > label { flex: 1 1 210px; }
.publishing-form > .publishing-wide, .publishing-form > .publishing-checkbox { flex: 1 1 100%; }
.publishing-github-repository { grid-column:1/-1; min-width:0; }
.publishing-github-repository > label { display:grid; gap:4px; }
.publishing-github-picker { display:grid; gap:8px; margin-top:10px; }
.publishing-github-picker label { display:grid; gap:4px; }
.publishing-github-picker select { max-width:100%; }
.publishing-github-picker [data-github-results-status] { margin:0; }
.publishing-form label { min-width: 0; font-weight: 650; }
.publishing-form small { display: block; color: var(--muted); font-weight: 400; }
.publishing-form input:not([type="checkbox"], [type="hidden"]), .publishing-form textarea {
  display: block; width: 100%; min-height: 44px; margin-top: 6px; padding: 8px; font: inherit;
  background: var(--panel); color: var(--text); border: 1px solid var(--line); border-radius: 8px;
}
.publishing-form select { min-width: 0; }
.publishing-form textarea { resize: vertical; }
.publishing :is(summary, button, textarea):focus-visible { outline: 3px solid var(--accent); outline-offset: 2px; }
.publishing-fields {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 210px), 1fr)); gap: 10px;
  flex: 1 1 100%; min-width: 0; padding: 10px 12px 12px; margin: 0;
  border: 1px solid var(--line); border-radius: 8px;
}
.publishing-fields legend { padding: 0 4px; font-weight: 650; }
.publishing-form[action="/actions/publishing/project"] .publishing-fields {
  grid-template-columns:repeat(auto-fit,minmax(min(100%,16rem),1fr)); gap:14px 18px; padding:12px 16px 16px;
  border-color:var(--divider);
}
.publishing-source-hint { flex-basis:100%; margin:6px 0 0; }
.publishing-fields > :is(.publishing-wide,.publishing-options) { grid-column:1/-1; }
.publishing-options { display:grid; grid-template-columns:subgrid; align-items:center; }
.publishing-fields .publishing-wide textarea { font-family:monospace; }
.publishing-fields > .publishing-field-help { grid-column: 1 / -1; }
.publishing-checkbox { display: flex; align-items: center; min-height: 44px; gap: 9px; }
.publishing-checkbox input { flex: none; width: 18px; height: 18px; margin: 0; accent-color: var(--accent); }
.publishing-button { min-height: 44px; max-width: 100%; white-space: normal; overflow-wrap: anywhere; border: 1px solid var(--accent); }
.publishing-button.secondary { background: var(--panel); color: var(--accent); }
.publishing-button.danger { background: var(--panel); color: var(--bad); border-color: var(--bad); }
.publishing-button:hover { filter: brightness(.94); }
.publishing-comparison pre { max-height: 32rem; overflow-wrap: anywhere; margin-top: 6px; font-size: .875rem; }
@media (max-width: 700px) {
  .publishing-summary { grid-template-columns: 12px minmax(0, 1fr); }
  .publishing-record-status { grid-column: 2; display: flex; align-items: center; flex-wrap: wrap; gap: 4px 8px; text-align: start; }
}
'''
