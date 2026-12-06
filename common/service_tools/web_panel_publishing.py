"""Publishing management in the existing authenticated web panel."""

from __future__ import annotations

from datetime import datetime, timezone
import html
import os

from common.service_tools.web_panel_templates import render_document
from lib.publishing import editor_link
from lib.publishing_itch import allow_retry_from_panel, failed_check, queue_check, status_build_id


_RECONCILE = {"unknown", "uploaded-unverified"}
_IN_PROGRESS = {"queued", "running"}
_RUN_STATES = {"unknown": "Needs reconciliation", "uploaded-unverified": "Upload receipt missing",
               "uploaded": "Upload recorded", "operator-confirmed": "Operator confirmed",
               "not-submitted": "Not submitted", "preflight-failed": "Preflight failed",
               "processing-failed": "Processing failed · retry allowed"}
_ITCH_RESULTS = {"current": "This is the current processed build on the channel.",
                 "queued": "This build is queued for processing.", "processing": "This build is processing.",
                 "started": "itch.io reports that this upload has started.", "failed": "itch.io reports that processing failed for this build.",
                 "reported": "itch.io reports this BuildID. Check the channel again for processing status.",
                 "not-reported": "The channel did not report this BuildID as its current or pending build.",
                 "channel-missing": "itch.io did not return this channel."}
_ITCH_HISTORY = {"current": "Processed at last itch.io check", "queued": "Processing queued at last check",
                 "processing": "Processing at last check", "failed": "Processing failed at last check"}


def utc_instant(value: str) -> float:
    if not value:
        return 0
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        raise ValueError("Publication time must include a UTC offset or Z")
    return instant.astimezone(timezone.utc).timestamp()


def _escape(value: object) -> str:
    return html.escape(str(value), quote=True)


def _input(name: str, label: str, value: str = "", *, kind: str = "text", required: bool = True) -> str:
    return f'<label>{_escape(label)}<input name="{name}" type="{kind}" value="{_escape(value)}" {"required" if required else ""}></label>'


def _hidden(name: str, value: str) -> str:
    return f'<input type="hidden" name="{name}" value="{_escape(value)}">'


def _checkbox(name: str, label: str, *, required: bool = False, checked: bool = False) -> str:
    return f'<label class="publishing-checkbox"><input type="checkbox" name="{name}" value="yes" {"required" if required else ""} {"checked" if checked else ""}> {_escape(label)}</label>'


def _select(name: str, label: str, items: list[tuple[str, str]], *, optional: bool = False) -> str:
    options = '<option value="">None</option>' if optional else ""
    options += "".join(f'<option value="{_escape(value)}">{_escape(text)}</option>' for value, text in items)
    return f'<label>{_escape(label)}<select name="{name}">{options}</select></label>'


def _source_label(source: dict | None) -> str:
    if source and source["kind"] == "github":
        return source["repository"] + " / " + source["tag"] + " / " + source["asset"]
    return "Completed export"


def _run_detail(run: dict) -> str:
    check = run.get("itch_check", {})
    observation = run.get("itch_observation")
    content = ""
    if check.get("state") in _IN_PROGRESS:
        content += '<p role="status">itch.io check ' + _escape(check["state"]) + '. <a href="/publishing#run-' + _escape(run["id"]) + '">Refresh this run</a></p>'
    elif check.get("state") == "failed":
        content += '<p>' + _escape(check["message"]) + '</p>'
    if observation:
        timestamp = datetime.fromtimestamp(observation["at"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        content += '<p>' + _escape(_ITCH_RESULTS[observation["result"]] + " Checked " + timestamp + ".") + '</p>'
        if observation.get("head_build_id") and observation["result"] != "current":
            content += '<p>Channel head BuildID <code>' + _escape(observation["head_build_id"]) + '</code></p>'
    return content


def render_publishing(state, page_style: str, *, error: str = "") -> str:
    """Render saved observations and exact text only; GET never runs a tool."""
    try:
        snapshot = state.publishing.status()
    except (OSError, RuntimeError, ValueError):
        snapshot = {key: [] for key in ("projects", "tools", "accounts", "artifacts", "runs", "jobs", "drafts", "releases", "preparations")}
        error = "Publishing state is unavailable. Check the VM account's private state directory and permissions."
    secure = state.credential_transport_available() and os.geteuid() != 0
    features = state.features()
    steam = "steamcmd" in features.tools
    butler = "butler" in features.tools
    def form(action: str, fields: str, label: str, *, fragment: str = "") -> str:
        if not secure:
            return '<p class="count">' + _escape(label) + ': requires HTTPS and a non-root panel account.</p>'
        # The browser carries this fragment through the panel's 303 redirect.
        url = "/actions/publishing/" + action + ("#" + fragment if fragment else "")
        return ('<form method="post" action="' + _escape(url) + '">' + _hidden("csrf", state.csrf_token) +
                fields + '<button>' + _escape(label) + '</button></form>')
    project_options = [(item["id"], item["id"] + " → " + item["target"]) for item in snapshot["projects"]]
    draft_options = [(item["id"], item["title"] + " · " + item["language"] + " · " + item["id"][:8]) for item in snapshot["drafts"]]
    source_options = [(item["id"], item["title"] + " · " + item["language"]) for item in snapshot["drafts"] if not item["source"]]
    release_options = [(item["id"], item["build_id"] + " · " + item["branch"]) for item in snapshot["releases"]]
    content = '<aside class="status failed" role="alert">' + _escape(error) + '</aside>' if error else ""
    if not secure:
        content += '<p class="empty">Publishing changes and logins require the panel HTTPS address. Use the VM CLI over SSH for recovery.</p>'
    releases_link = '<a href="#releases">Releases</a>' if steam or snapshot["releases"] else ""
    intro = content + f'''<nav class="catalog-nav" aria-label="Publishing sections"><a href="#builds">Builds</a><a href="#history">History</a><a href="#projects">Projects</a><a href="#accounts">Accounts</a><a href="#jobs">Preparation schedules</a><a href="#writing">Writing &amp; translations</a>{releases_link}</nav>'''
    attention = [run for run in snapshot["runs"] if run["state"] in _RECONCILE]
    active = [run["id"] for run in snapshot["runs"]
              if run["state"] in _IN_PROGRESS or run.get("itch_check", {}).get("state") in _IN_PROGRESS]
    preparations = snapshot.get("preparations", [])
    pending_preparations = any(request["state"] in _IN_PROGRESS for request in preparations)
    if attention or active or pending_preparations:
        intro += '<ul class="publishing-activity" aria-label="Release activity">'
        if attention:
            intro += f'<li><a href="#run-{_escape(attention[0]["id"])}">Runs needing reconciliation ({len(attention)})</a></li>'
        if active:
            intro += f'<li><a href="#run-{_escape(active[0])}">Publish operations or status checks in progress ({len(active)})</a></li>'
        if pending_preparations:
            intro += '<li><a href="#build-preparations">Build preparations in progress</a></li>'
        intro += '</ul>'
    content = '<section id="accounts"><h2>Publishing accounts</h2><div class="grid">'
    accounts = {item["id"]: item for item in snapshot["accounts"]}
    for tool in snapshot["tools"]:
        if not tool["installed"] or tool["provider"] not in features.tools:
            continue
        service = tool["provider"]
        account = accounts.get(service, {})
        label = "itch.io / Butler" if service == "butler" else "Steam / SteamCMD"
        status = account.get("state", "not checked")
        content += '<article class="publishing-card"><h3>' + label + '</h3><p>' + _escape(status) + '</p>'
        content += '<p>Native session: ' + _escape(tool["local_session"]) + '. File presence does not prove provider acceptance.</p>'
        if account.get("observed_at"):
            content += '<p class="count">Saved observation: ' + _escape(datetime.fromtimestamp(account["observed_at"], timezone.utc).isoformat()) + '</p>'
        fields = _hidden("provider", service)
        if service == "steamcmd":
            fields += _input("username", "Steam account name", account.get("username", ""))
        content += form("login", fields, "Sign in / verify session")
        content += form("logout", _hidden("provider", service) + _input("confirmation", "Type remove to erase the local session"), "Remove local session")
        link = "https://itch.io/docs/butler/login.html" if service == "butler" else "https://partner.steamgames.com/doc/sdk/uploading"
        content += '<p><a href="' + link + '">Authentication and upload guide</a></p></article>'
    for session in state.publishing_auth.views():
        content += '<article class="publishing-card"><h3>' + _escape(session["provider"]) + ' sign-in</h3><p>' + _escape(session["message"]) + '</p>'
        if session.get("link"):
            content += '<p><a href="' + _escape(session["link"]) + '" rel="noreferrer">Open itch.io sign-in</a></p>'
        if session["state"] == "running":
            if session["challenge"] in {"password", "guard", "redirect"}:
                content += form("login-input", _hidden("id", session["id"]) + _input("response", "Login response", kind="password"), "Submit response")
            content += form("login-cancel", _hidden("id", session["id"]), "Cancel sign-in")
        content += '</article>'
    if steam:
        content += '<details class="publishing-card"><summary>Optional Steam beta promotion API access</summary><p>A separate Steam publisher API key enables observed beta branch promotion. It stays on the VM. Default/public releases always use Steamworks.</p>'
        content += form("steam-api", _input("key", "Steam publisher API key", kind="password"), "Save VM-local API key") + '</details>'
    content += '</div><p class="count">Credentials stay in the VM account’s native store. Removing a local session does not revoke provider access; revoke compromised access on the provider website.</p></section>'
    content += '<section id="projects"><h2>Projects and destinations</h2>'
    projects = {item["id"]: item for item in snapshot["projects"]}
    providers = [(name, label) for name, label in [("butler", "itch.io / Butler"), ("steamcmd", "Steam / SteamCMD")] if name in features.tools]

    def project_fields(project: dict) -> str:
        service = project.get("provider")
        identity = _hidden("id", project["id"]) if project else _input("id", "Project / destination ID")
        provider_field = _hidden("provider", service) if service else _select("provider", "Provider", providers)
        steam_fields = (_input("depot", "Steam DepotID", project.get("depot", ""), required=bool(service)) +
                        _input("username", "Steam account name", project.get("username", ""), required=bool(service))
                        if service == "steamcmd" or (not service and steam) else "")
        hidden_field = (_checkbox("hidden", "itch.io: create a new channel hidden", checked=project.get("hidden", False))
                        if service == "butler" or (not service and "butler" in features.tools) else "")
        return (identity + provider_field + _input("target", "itch.io owner/game:channel" if service == "butler" else
                "Steam AppID" if service == "steamcmd" else "itch.io owner/game:channel or Steam AppID", project.get("target", "")) +
                steam_fields + hidden_field +
                _input("repository", "Local project checkout (optional)", project.get("repository", ""), required=False) +
                _input("build_root", "Completed export directory on this VM or a mounted builder share", project.get("build_root", ""), required=False) +
                _input("record", "Completion record relative to the export directory or checkout",
                       project.get("record", ".basaltwater/publishing-complete.json")) +
                _input("github_repository", "GitHub repository (owner/repo)", project.get("github_repository", ""), required=False) +
                _checkbox("github_private", "Use the VM’s GitHub login for this repository", checked=project.get("github_private", False)))

    for project in projects.values():
        languages = project.get("languages")
        content += '<article class="publishing-card" id="project-' + _escape(project["id"]) + '"><h3>' + _escape(project["id"]) + '</h3><p>' + _escape(project["target"]) + '</p>'
        if project["repository"]:
            content += '<p>' + (_escape("Writing languages · " + ", ".join(languages["supported"])) if languages else "Project manifest unavailable or invalid") + '</p>'
        if project["provider"] == "steamcmd":
            content += '<p><a href="' + _escape(editor_link(project)) + '">Steamworks App Admin</a> · <a href="https://partner.steamgames.com/apps/builds/' + _escape(project["target"]) + '">Steamworks Builds &amp; Betas</a></p>'
        else:
            content += '<p><a href="' + _escape(editor_link(project).removesuffix("/devlog")) + '">Open itch.io game</a></p>'
        jobs = [job for job in snapshot["jobs"] if job["project"] == project["id"] and job["state"] != "removed"]
        folder = project.get("build_root") or project["repository"]
        if folder:
            content += '<p>Completed exports from <code>' + _escape(folder) + '</code></p>'
            content += form("prepare", _hidden("project", project["id"]), "Prepare completed build", fragment="build-preparations")
        if project.get("github_repository"):
            content += '<p><a href="https://github.com/' + _escape(project["github_repository"]) + '/releases">GitHub releases</a> · ' + _escape(project["github_repository"]) + '</p>'
            content += form("prepare", _hidden("project", project["id"]) + _input("tag", "Release tag") +
                            _input("asset", "Exact ZIP asset name"), "Import GitHub release build", fragment="build-preparations")
        if jobs:
            content += '<p><a href="#job-' + _escape(jobs[0]["id"]) + '">Manage preparation schedule</a></p>'
        elif folder:
            content += '<details><summary>Schedule build preparation</summary>' + form("schedule",
                _hidden("project", project["id"]) + _input("interval", "Polling interval (minutes)", "60", kind="number"),
                "Save preparation schedule") + '</details>'
        if project["provider"] in features.tools:
            content += '<details><summary>Edit destination and sources</summary>' + form("project", project_fields(project), "Save changes") + '</details>'
        content += '</article>'
    content += '<details><summary>Add a destination</summary><p>Set at least one build source. Changing destination settings invalidates prepared builds and writing reviews.</p>'
    content += form("project", project_fields({}), "Save destination") + '</details></section>'
    settings = content
    content = intro + '<section id="builds"><h2>Prepared builds</h2><p>Review the exact build and destination before publishing. Steam uploads stage a build for separate beta promotion.</p>'
    artifact_ids = {artifact["id"] for artifact in snapshot["artifacts"]}
    if preparations:
        if pending_preparations:
            content += '<p role="status">Build preparation in progress. <a href="/publishing#builds">Refresh status</a></p>'
        content += '<ul class="publishing-preparations" id="build-preparations">'
        for request in preparations[:10]:
            message = request.get("message", request["state"])
            content += '<li>' + _escape(" · ".join((request["project"], _source_label(request["source"]), message)))
            if request.get("artifact") in artifact_ids:
                content += ' <a href="#build-' + _escape(request["artifact"]) + '">View build</a>'
            content += '</li>'
        content += '</ul>'
    if not snapshot["artifacts"]:
        content += '<p class="empty">No prepared builds. Choose a source under <a href="#projects">Projects</a>.</p>'
    for artifact in snapshot["artifacts"]:
        project = projects[artifact["project"]]
        destination = project["target"] + (f' / depot {project["depot"]}' if project["provider"] == "steamcmd" else "")
        stale = project.get("revision") != artifact["project_revision"]
        summary = artifact["build_id"] + " · " + project["id"] + " · " + ("Reprepare for current destination" if stale else destination)
        content += '<details class="publishing-card"><summary>' + _escape(summary) + '</summary><p id="build-' + _escape(artifact["id"]) + '">SHA-256 <code>' + _escape(artifact["digest"]) + '</code></p>'
        content += '<p>' + _escape(_source_label(artifact.get("source"))) + '</p>'
        content += '<p>' + str(artifact["file_count"]) + ' files · retained snapshot</p>'
        if stale:
            content += '<p>The destination configuration changed or is unavailable. <a href="#project-' + _escape(project["id"]) + '">Prepare a new snapshot</a> before publishing.</p>'
            content += form("artifact-remove", _hidden("artifact", artifact["id"]), "Remove unused retained snapshot") + '</details>'
            continue
        for path in artifact["public_text"]:
            content += '<p>Review required: ' + _escape(path) + '</p>'
            content += form("artifact-review", _hidden("artifact", artifact["id"]) + _hidden("path", path) + _select("draft", "Exact reviewed text revision", draft_options), "Attach reviewed release notes")
        if project["provider"] == "butler":
            visibility = "This creates a hidden channel. For an existing channel, check its visibility on itch.io and clear the new-channel option in Projects." if project.get("hidden") else "This upload can become available to players immediately."
            content += '<p>' + visibility + '</p>'
        if artifact.get("invalid_snapshot"):
            content += '<p>The snapshot changed. Prepare this version again from its source.</p>'
        else:
            content += form("upload", _hidden("artifact", artifact["id"]) +
                            _checkbox("confirmation", f'Approve {artifact["build_id"]} for {destination}', required=True),
                            "Publish to itch.io" if project["provider"] == "butler" else "Upload to Steam", fragment="history")
        sibling_channels = [(candidate["id"], candidate["target"]) for candidate in projects.values()
                            if project["provider"] == candidate["provider"] == "butler"
                            and candidate["target"] != project["target"]
                            and candidate["target"].split(":")[0] == project["target"].split(":")[0]]
        if sibling_channels and not (artifact["public_text"] or artifact.get("invalid_snapshot")):
            content += form("promote-itch", _hidden("artifact", artifact["id"]) + _select("destination", "Another channel of this itch.io game", sibling_channels), "Prepare for another channel")
        content += form("artifact-remove", _hidden("artifact", artifact["id"]), "Remove unused retained snapshot") + '</details>'
    content += '</section><section id="history"><h2>Publish history</h2>'
    if not snapshot["runs"]:
        content += '<p class="empty">No uploads or promotions yet.</p>'
    for run in sorted(snapshot["runs"], key=lambda row: row["state"] not in _RECONCILE):
        config = run["project_config"]
        fragment = "run-" + run["id"]
        location = config["target"] + ((" / " + run["branch"]) if run.get("branch") else
                                       (f' / depot {config["depot"]}' if config.get("depot") else ""))
        operation = "Steam beta promotion" if run["operation"] == "promote-beta" else "Steam upload" if config["provider"] == "steamcmd" else "itch.io upload"
        timestamp = datetime.fromtimestamp(run.get("finished", run["created"]), timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        expanded = " open" if run["id"] in active or run["state"] in _RECONCILE else ""
        history_state = _RUN_STATES.get(run["state"], run["state"])
        if run["state"] in {"uploaded", "operator-confirmed"}:
            observed_state = run.get("itch_observation", {}).get("result")
            history_state = _ITCH_HISTORY.get(observed_state, history_state)
        summary = " · ".join((run.get("build_id") or "Version unavailable", run["project"], location,
                              history_state, timestamp))
        content += '<details class="publishing-card"' + expanded + '><summary>' + _escape(summary) + '</summary><p id="' + _escape(fragment) + '">' + _escape(operation + " · " + run.get("message", "")) + '</p>'
        assigned = run.get("itch_assigned_build_id") if not run.get("receipt") else ""
        build_label = "BuildID assigned by Butler" if assigned else "Provider BuildID"
        content += '<p>' + build_label + ' <code>' + _escape(assigned or run.get("receipt") or "unavailable") + '</code> · Run <code>' + _escape(run["id"]) + '</code></p>'
        if config["provider"] == "steamcmd":
            content += '<p><a href="https://partner.steamgames.com/apps/builds/' + _escape(config["target"]) + '">Steamworks Builds &amp; Betas</a></p>'
        else:
            content += '<p><a href="' + _escape(editor_link(config).removesuffix("/devlog")) + '">Open itch.io game</a></p>'
            content += _run_detail(run)
            if status_build_id(run):
                if butler and run.get("itch_check", {}).get("state") not in _IN_PROGRESS:
                    content += form("itch-status", _hidden("run", run["id"]), "Check this BuildID on itch.io", fragment=fragment)
                content += '<p class="count">Check download access separately on itch.io.</p>'
            failure = failed_check(run)
            if failure:
                content += form("itch-allow-retry", _hidden("run", run["id"]) + _hidden("observed_at", str(failure["at"])),
                                "Record failed processing and allow retry", fragment=fragment)
            if run.get("retry_authorized_by"):
                content += '<p>Retry allowed by ' + _escape(run["retry_authorized_by"]) + '.</p>'
                if run.get("artifact") in artifact_ids:
                    content += '<p><a href="#build-' + _escape(run["artifact"]) + '">Review the retained build for a new upload</a></p>'
        if run.get("source"):
            content += '<p>' + _escape(_source_label(run["source"])) + '</p>'
        if run.get("approved_by"):
            content += '<p>Approved by ' + _escape(run["approved_by"]) + '</p>'
        if run["state"] in _IN_PROGRESS:
            content += form("cancel", _hidden("run", run["id"]), "Cancel beta promotion" if run["operation"] == "promote-beta" else "Cancel upload", fragment=fragment)
        if run["state"] in _RECONCILE:
            content += form("reconcile", _hidden("run", run["id"]) + _select("outcome", "Observed outcome", [("", "Choose an outcome"), ("uploaded", "Uploaded — I checked the provider"), ("not-submitted", "Not submitted — safe to retry")]) + _input("receipt", "BuildID / evidence from provider"), "Record reconciliation", fragment=fragment)
        if steam and run["operation"] == "upload" and run["state"] in {"uploaded", "operator-confirmed"} and config["provider"] == "steamcmd":
            content += form("release", _hidden("run", run["id"]) + _input("branch", "Branch to release", "default"), "Prepare Steamworks release handoff")
            content += form("beta-prepare", _hidden("run", run["id"]) + _input("branch", "Explicit non-default beta branch"), "Observe and prepare beta promotion")
        content += '</details>'
    content += '</section>' + settings + '<section id="jobs"><h2>Preparation schedules</h2><p>Schedules prepare completed builds for manual approval. Changing the interval keeps the current state and schedules the next poll one full interval from saving.</p>'
    for job in snapshot["jobs"]:
        content += '<article class="publishing-card" id="job-' + _escape(job["id"]) + '"><h4>' + _escape(job["project"] + " · " + job["state"]) + '</h4><p class="count">Job <code>' + _escape(job["id"]) + '</code></p>'
        content += '<p class="count">Every ' + str(job["interval"] // 60) + ' minutes · failures ' + str(job["failures"]) + '</p>'
        if job["state"] == "enabled":
            content += '<p>Next poll: ' + _escape(datetime.fromtimestamp(job["next_at"], timezone.utc).isoformat()) + '</p>'
        if job.get("last_error"):
            content += '<p>' + _escape(job["last_error"]) + '</p>'
        if job["state"] == "removed":
            content += '<p>Schedule removed. Prior upload history is retained.</p>'
        else:
            content += form("job-edit", _hidden("job", job["id"]) + _input("interval", "Upload polling interval (minutes)", str(job["interval"] // 60), kind="number"), "Save interval")
            content += form("job", _hidden("job", job["id"]) + _hidden("action", "pause" if job["state"] == "enabled" else "resume"), "Pause" if job["state"] == "enabled" else "Resume with current project configuration")
            content += form("job", _hidden("job", job["id"]) + _hidden("action", "remove"), "Remove schedule")
        content += '</article>'
    content += '</section><section id="writing"><h2>Writing and translations</h2><p>Import final drafts and translations below. Review each language and destination separately. Exported plain text needs a final formatting check in the provider editor.</p>'
    if features.prompts:
        content += form("writing-task", _select("project", "Project", project_options) + _input("language", "Draft/translation language", "es") +
                        _select("source", "Source revision for translation", source_options, optional=True) + _input("instructions", "Writing instructions / facts to use"), "Prepare agent writing task")
    content += '<details><summary>Import a draft or translation</summary>' + form("draft", _select("project", "Project", project_options) + _input("language", "Language", "en") +
                    _input("title", "Final title") + '<label>Final body<textarea name="body" rows="10" required></textarea></label>' +
                    _select("source", "Source revision (required for translations)", source_options, optional=True) +
                    _select("replaces", "Replaces revision", draft_options, optional=True) + _select("release", "Wait for release", release_options, optional=True) +
                    _input("publish_at", "Handoff time, ISO 8601 with Z or offset (blank: deliberate handoff)", required=False) +
                    _input("late_minutes", "Allowed lateness (minutes)", "60", kind="number"), "Save unreviewed revision") + '</details>'
    drafts = {item["id"]: item for item in snapshot["drafts"]}
    for draft in snapshot["drafts"][:40]:
        content += '<article class="publishing-card"><h3>' + _escape(draft["title"]) + '</h3><p>' + _escape(draft["project"] + " · " + draft["destination"] + " · " + draft["language"] + " · " + draft["state"]) + '</p><p class="count">Revision <code>' + draft["id"] + '</code></p>'
        content += '<div class="publishing-comparison">'
        if draft["source"] in drafts:
            source = drafts[draft["source"]]
            content += '<div><h4>Source (' + _escape(source["language"]) + ')</h4><pre>' + _escape(source["title"] + "\n\n" + source["body"]) + '</pre></div>'
        content += '<div><h4>Final text (' + _escape(draft["language"]) + ')</h4><pre>' + _escape(draft["title"] + "\n\n" + draft["body"]) + '</pre></div></div>'
        timing = datetime.fromtimestamp(draft["publish_at"], timezone.utc).isoformat() if draft["publish_at"] else "Deliberate handoff"
        content += '<p>Timing: ' + _escape(timing) + ' · lateness ' + str(draft["late_minutes"]) + ' minutes · release gate ' + _escape(draft["release"] or "none") + '</p>'
        if draft["review"]:
            content += '<p>Reviewed by ' + _escape(draft["review"]["principal"]) + '</p>'
            content += form("export", _hidden("draft", draft["id"]), "Export reviewed text")
            if draft["state"] == "approved":
                content += form("handoff", _hidden("draft", draft["id"]), "Begin provider-editor handoff")
        if draft["state"] not in {"superseded", "stale", "operator-confirmed"}:
            content += form("review", _hidden("draft", draft["id"]) + _hidden("hash", draft["hash"]) +
                            _select("decision", "Human review decision", [("changes", "Changes requested / revoke approval"), ("approve", "I reviewed this exact final language and destination text")]), "Record human review")
        if draft["state"] == "awaiting-editor":
            project = next(item for item in snapshot["projects"] if item["id"] == draft["project"])
            content += '<p><a href="' + _escape(editor_link(project)) + '">Open provider post editor</a>. Recheck any formatting or text you change before publishing.</p>'
            content += form("post-confirm", _hidden("draft", draft["id"]) + _input("url", "Published post address", kind="url") +
                            _input("confirmation", "Type reviewed to confirm the provider's final text matches this revision"), "Record published post")
        content += '</article>'
    content += '</section>'
    releases = '<section id="releases"><h2>Steam release handoffs</h2><p>Choose the exact BuildID on Steamworks. Confirm it here only after the site has released it. Dependent posts stay held until confirmation. This also applies to default branch rollbacks.</p>'
    for release in snapshot["releases"]:
        releases += '<article class="publishing-card"><h3>' + _escape(release["project"] + " · BuildID " + release["build_id"]) + '</h3><p>' + _escape(release["branch"] + " · " + release["state"]) + '</p><p><a href="' + _escape(release["link"]) + '">Open Steamworks Builds</a></p>'
        if release["state"] == "prepared-beta":
            releases += '<p>Observed previous BuildID: ' + _escape(release["previous_build"]) + ' · Audience: unknown · preparation valid for five minutes</p>'
            if steam:
                releases += form("beta-promote", _hidden("release", release["id"]) +
                                 _checkbox("confirmation", "Approve this exact build and beta branch", required=True), "Promote to Steam beta")
        if release["state"] in {"awaiting-steamworks", "unknown"}:
            releases += form("release-confirm", _hidden("release", release["id"]) + _input("build_id", "BuildID now live on this branch"), "Record human Steamworks release")
        releases += '</article>'
    if releases_link:
        content += releases + '</section>'
    return render_document(title="Publishing", style=page_style + _STYLE,
                           header='<header><p class="eyebrow">Basaltwater web panel</p><h1>Game publishing</h1><p class="lede">Manage VM publishing accounts, builds and reviewed release writing.</p><a class="refresh-link" href="/publishing">Refresh saved status</a></header>',
                           content=content, navigation=state.navigation("publishing"),
                           footer='<footer><span>Publishing sessions stay on this VM</span><span>Human-reviewed public writing</span></footer>')


FIELDS = {
    "steam-api": {"key"}, "beta-prepare": {"run", "branch"}, "beta-promote": {"release", "confirmation"}, "promote-itch": {"artifact", "destination"},
    "login": {"provider", "username"}, "login-input": {"id", "response"}, "login-cancel": {"id"}, "logout": {"provider", "confirmation"},
    "project": {"id", "repository", "provider", "target", "depot", "username", "record", "hidden", "build_root", "github_repository", "github_private"},
    "prepare": {"project", "tag", "asset"},
    "upload": {"artifact", "confirmation"}, "artifact-review": {"artifact", "path", "draft"}, "artifact-remove": {"artifact"}, "cancel": {"run"},
    "reconcile": {"run", "outcome", "receipt"}, "itch-status": {"run"}, "itch-allow-retry": {"run", "observed_at"},
    "release": {"run", "branch"}, "release-confirm": {"release", "build_id"},
    "schedule": {"project", "interval"}, "job": {"job", "action"}, "job-edit": {"job", "interval"}, "writing-task": {"project", "language", "source", "instructions"},
    "draft": {"project", "language", "title", "body", "source", "replaces", "release", "publish_at", "late_minutes"},
    "review": {"draft", "hash", "decision"}, "export": {"draft"}, "handoff": {"draft"}, "post-confirm": {"draft", "url", "confirmation"},
}


def publishing_action(state, action: str, values: dict[str, str]) -> dict | None:
    if action not in FIELDS or set(values) - FIELDS[action]:
        raise ValueError("Invalid publishing action")
    manager = state.publishing
    principal = state.manifest["username"]
    if action in {"upload", "beta-promote"} and values.get("confirmation") != "yes":
        raise ValueError("Approve the exact build and destination before publishing")
    if action == "steam-api":
        from lib.publishing_steam import set_api_key_from_panel

        set_api_key_from_panel(manager, values["key"])
    elif action == "beta-prepare":
        from lib.publishing_steam import prepare_beta

        prepare_beta(manager, values["run"], values["branch"])
    elif action == "beta-promote":
        from lib.publishing_steam import queue_beta

        queue_beta(manager, values["release"], principal=principal)
        manager.start_worker()
    elif action == "promote-itch":
        manager.prepare_itch_promotion(values["artifact"], values["destination"])
    elif action == "login":
        state.publishing_auth.begin(values["provider"], values.get("username", ""))
    elif action == "login-input":
        state.publishing_auth.respond(values["id"], values["response"])
    elif action == "login-cancel":
        state.publishing_auth.cancel(values["id"])
    elif action == "logout":
        if values["confirmation"] != "remove":
            raise ValueError("Confirm removal")
        state.publishing_auth.logout(values["provider"])
    elif action == "project":
        manager.save_project(values["id"], values.get("repository", ""), values["provider"], values["target"],
                             depot=values.get("depot", ""), username=values.get("username", ""), record=values["record"],
                             hidden=values.get("hidden") == "yes", build_root=values.get("build_root", ""),
                             github_repository=values.get("github_repository", ""), github_private=values.get("github_private") == "yes")
    elif action == "prepare":
        from lib.publishing_preparation import queue_preparation

        queue_preparation(manager, values["project"], tag=values.get("tag", ""), asset=values.get("asset", ""))
        manager.start_worker(queue="preparation")
    elif action == "upload":
        manager.upload(values["artifact"], principal=principal)
        manager.start_worker()
    elif action == "artifact-review":
        manager.authorize_artifact_text(values["artifact"], values["path"], values["draft"])
    elif action == "artifact-remove":
        manager.remove_artifact(values["artifact"])
    elif action == "cancel":
        manager.cancel(values["run"])
    elif action == "reconcile":
        manager.reconcile_from_panel(values["run"], values["outcome"], values["receipt"], principal)
    elif action == "itch-status":
        if "butler" not in state.features().tools:
            raise ValueError("Install Butler before checking itch.io status")
        queue_check(manager, values["run"])
        manager.start_worker(queue="preparation")
    elif action == "itch-allow-retry":
        allow_retry_from_panel(manager, values["run"], values["observed_at"], principal)
    elif action == "release":
        manager.create_release(values["run"], values["branch"])
    elif action == "release-confirm":
        manager.confirm_release_from_panel(values["release"], values["build_id"], principal)
    elif action == "schedule":
        manager.schedule(values["project"], int(values["interval"]))
    elif action == "job":
        manager.job_action(values["job"], values["action"])
    elif action == "job-edit":
        manager.edit_schedule(values["job"], int(values["interval"]))
    elif action == "writing-task":
        return manager.writing_task(values["project"], values["language"], values["instructions"], source=values.get("source", ""))
    elif action == "draft":
        manager.draft(values["project"], values["language"], values["title"], values["body"], source=values.get("source", ""),
                      replaces=values.get("replaces", ""), release=values.get("release", ""), publish_at=utc_instant(values.get("publish_at", "")), late_minutes=int(values["late_minutes"]))
    elif action == "review":
        if values["decision"] not in {"approve", "changes"}:
            raise ValueError("Choose a review decision")
        manager.review_from_panel(values["draft"], values["hash"], principal, approve=values["decision"] == "approve")
    elif action == "export":
        return manager.export(values["draft"])
    elif action == "handoff":
        manager.export(values["draft"], dispatch=True)
    elif action == "post-confirm":
        if values["confirmation"] != "reviewed":
            raise ValueError("Confirm final provider text review")
        manager.confirm_post_from_panel(values["draft"], values["url"], principal)
    return None


_STYLE = '''
.publishing-card {padding:18px; margin:12px 0; background:var(--panel); border:1px solid var(--line); border-radius:12px;}
.publishing-card h3 {margin-top:0;}
.publishing-card {overflow-wrap:anywhere;}
.publishing-card:is(:target, :has(> :target)) {outline:2px solid var(--accent); outline-offset:2px;}
.publishing-activity {display:flex; flex-wrap:wrap; gap:8px 24px; padding-inline-start:20px;}
.publishing-preparations {overflow-wrap:anywhere;}
.publishing-checkbox {display:flex; align-items:center; gap:8px;}
.publishing-checkbox input {width:auto; min-height:0; margin:0;}
form {margin:12px 0; display:flex; flex-wrap:wrap; align-items:end; gap:12px;}
label {display:block; flex:1 1 200px; font-weight:650;}
input,textarea {display:block; width:100%; min-height:44px; margin-top:6px; padding:8px; background:var(--panel); color:var(--text); border:1px solid var(--line); border-radius:8px; font:inherit;}
textarea {min-width:min(100%,260px);}
.publishing-comparison {display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,300px),1fr)); gap:16px;}
.publishing-comparison pre {max-height:32rem;}
'''
