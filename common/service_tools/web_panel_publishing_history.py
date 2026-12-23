"""Upload history, Steam promotion reviews and the GitHub release overview."""

from __future__ import annotations

import time
from urllib.parse import quote

from common.service_tools.web_panel_publishing_activity import PublishingActivity, _IN_PROGRESS, _RECONCILE
from common.service_tools.web_panel_publishing_browser_play import setup_card
from common.service_tools.web_panel_publishing_components import (
    _PROVIDERS, _checkbox, _destination, _disclose, _escape, _fact, _hidden, _input, _link, _record,
    _record_start, _run_href, _select, _source_details, _source_fact, _time,
)
from common.service_tools.web_panel_publishing_navigation import record_href
from common.service_tools.web_panel_publishing_rollouts import rollout_href
from common.service_tools.web_panel_publishing_workflow import href as release_href
from lib.publishing.workflow import editor_link, project_revision
from lib.publishing.itch import failed_check, status_build_id
from lib.publishing.platforms import itch_browser_channel
from lib.publishing.steam import BETA_REVIEW_SECONDS
from lib.publishing.store import digest


_STEAM_BRANCH_CACHE_SECONDS = 86400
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
_RELEASE_STATES = {"awaiting-steamworks": "Awaiting Steamworks", "prepared-beta": "Ready to switch",
                   "promotion-queued": "Promotion queued", "verified": "Beta verified", "unknown": "Needs reconciliation"}


class RunHistory:
    """Use one run ordering and review time for history and promotion controls."""

    def __init__(self, activity: PublishingActivity, run_id: str):
        self.activity = activity
        self.run_id = run_id
        self.rendered_at = time.time()
        attention_ids = {run["id"] for run in activity.attention}
        active_ids = set(activity.active)
        self.runs = sorted(activity.snapshot["runs"], key=lambda row: (
            row["id"] != run_id,
            0 if row["id"] in attention_ids else 1 if row["id"] in active_ids else 2,
            -row["created"],
        ))
        self.visible_runs = max(10, len(attention_ids | active_ids | ({run_id} if run_id else set())))


def _run_label(run: dict) -> str:
    state = run["state"]
    if state == "running" and run.get("cancel_requested"):
        return "Cancellation requested"
    label = _RUN_STATES.get(state, state)
    if state not in {"uploaded", "operator-confirmed"}:
        return label
    check = run.get("itch_check", {}).get("state")
    if check in _IN_PROGRESS:
        return "Checking itch.io"
    if check == "failed":
        return "itch.io check failed"
    return _ITCH_HISTORY.get(run.get("itch_observation", {}).get("result"), label)


def _run_time(run: dict) -> float:
    check = run.get("itch_check", {})
    if check.get("state") in _IN_PROGRESS:
        return check.get("requested", run["created"])
    return (check.get("finished") or run.get("itch_observation", {}).get("at")
            or run.get("confirmed_at") or run.get("finished") or run["created"])


def _run_tone(run: dict) -> str:
    if run["state"] in _RECONCILE:
        return "attention"
    if run["state"] in {"processing-failed", "preflight-failed"} or run.get("itch_observation", {}).get("result") == "failed":
        return "error"
    if run["state"] in _IN_PROGRESS or run.get("itch_check", {}).get("state") in _IN_PROGRESS:
        return "active"
    if run.get("itch_check", {}).get("state") == "failed":
        return "attention"
    if run.get("itch_check", {}).get("automatic_ended") or run.get("itch_observation", {}).get("result") in {"queued", "processing"}:
        return "neutral"
    return "success" if run["state"] in {"uploaded", "operator-confirmed", "promoted"} else "neutral"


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
        result = _ITCH_RESULTS[observation["result"]]
        if observation["result"] == "current" and check.get("state") in {"failed", "queued", "running"}:
            result = "This build was current at the last successful check."
        content += '<p>' + _escape(result) + ' <span class="publishing-muted">Checked ' + _time(observation["at"]) + '.</span></p>'
        if observation.get("head_build_id") and observation["result"] != "current":
            content += '<p>Channel head BuildID <code>' + _escape(observation["head_build_id"]) + '</code></p>'
    return content


def _steam_beta_controls(run: dict, form, *, steam_key: bool, saved: dict | None, configured: str) -> str:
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
        content += form("beta-prepare", fields + _select("branch", "Beta branch", [("", "Choose a branch"), *options], selected=configured),
                        "Review beta promotion", fragment="releases", style="primary")
    else:
        content += '<p>No eligible beta branches. Create a branch in Steamworks Builds &amp; Betas and check again.</p>'
    return content + form("steam-branches", fields, "Refresh Steam beta branches", fragment="run-" + run["id"])


def _steam_reviews(releases: list[dict], projects: dict) -> dict:
    steam_reviews = {}
    seen_betas = set()
    by_recency = sorted(releases, key=lambda row: row["created"], reverse=True)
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
    return steam_reviews


def _branch_lists(history: list[dict], rendered_at: float) -> dict:
    branch_lists = {}
    for run in history:
        if saved := run.get("steam_branches"):
            app = run["project_config"]["target"]
            if (saved["checked_at"] >= rendered_at - _STEAM_BRANCH_CACHE_SECONDS
                    and saved["checked_at"] > branch_lists.get(app, {}).get("checked_at", 0)):
                branch_lists[app] = saved
    return branch_lists


def render_history(records: RunHistory, form, tools, *, secure: bool, steam_key: bool, rollouts: dict, beta_branches: dict) -> str:
    projects = records.activity.projects
    artifact_ids = records.activity.artifact_ids
    history = records.runs
    visible_runs = records.visible_runs
    steam_reviews = _steam_reviews(records.activity.snapshot["releases"], projects)
    branch_lists = _branch_lists(history, records.rendered_at)
    content = '<section id="history" class="publishing-section">'
    if not history:
        content += '<p class="empty">No uploads or promotions yet.</p>'
    for index, run in enumerate(history):
        if index == visible_runs:
            content += '<details class="publishing-disclosure publishing-older" data-publishing-card="older-runs"><summary>Older runs (' + str(len(history) - index) + ')</summary>'
        config = run["project_config"]
        fragment = "run-" + run["id"]
        location = config["target"] + " / " + run["branch"] if run.get("branch") else _destination(config)
        operation = "Steam beta promotion" if run["operation"] == "promote-beta" else "Steam upload" if config["provider"] == "steamcmd" else "itch.io upload"
        summary = _record(run.get("build_id") or "Version unavailable", config.get("title", run["project"]) + " · " + location,
                          _run_label(run), _run_tone(run), timestamp=_run_time(run))
        content += _record_start(fragment, summary, opened=run["id"] == records.run_id) + '<h2>' + operation + '</h2>'
        if run.get("message"):
            content += '<p>' + _escape(run["message"]) + '</p>'
        if run["operation"] == "upload" and run.get("needs_login") and secure and config["provider"] in tools:
            service = config["provider"]
            handoff = (" After signing in, reopen the prepared build and upload it again."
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
            content += _fact("Started by", _escape(run["approved_by"]))
        content += '</dl>'
        if config["provider"] == "steamcmd":
            content += '<p><a href="https://partner.steamgames.com/apps/builds/' + _escape(config["target"]) + '">Steamworks Builds &amp; Betas</a></p>'
        else:
            content += '<p><a href="' + _escape(editor_link(config).removesuffix("/devlog")) + '">Open itch.io game</a></p>'
            content += _run_detail(run)
            content += setup_card(run, records.activity.snapshot.get("browser_setups", {}), form)
            if status_build_id(run):
                if "butler" in tools and run.get("itch_check", {}).get("state") not in _IN_PROGRESS:
                    content += form("itch-status", _hidden("run", run["id"]), "Check this BuildID on itch.io", fragment=fragment)
                if not itch_browser_channel(config["target"]):
                    content += ('<p class="publishing-muted">After the first upload, check platform tags in '
                                '<a href="https://itch.io/dashboard" target="_blank" rel="noopener">the itch.io dashboard (new tab)</a>.</p>')
            failure = failed_check(run)
            if failure:
                content += form("itch-allow-retry", _hidden("run", run["id"]) + _hidden("observed_at", str(failure["at"])),
                                "Record failed processing and allow retry", fragment=fragment, style="primary")
            if run.get("retry_authorized_by"):
                content += '<p>Retry allowed by ' + _escape(run["retry_authorized_by"]) + '.</p>'
                if run.get("artifact") in artifact_ids:
                    content += '<p>' + _link("Open the retained build to upload it again", "builds", build=run["artifact"]) + '</p>'
        if run["state"] in _IN_PROGRESS and not run.get("cancel_requested"):
            warning = ('<p>After dispatch, check the storefront for changes before trying again.</p>'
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
        if ("steamcmd" in tools and secure and config["provider"] == "steamcmd" and run["operation"] == "upload"
                and run["state"] in {"uploaded", "operator-confirmed"} and run.get("receipt")):
            project = projects[run["project"]]
            rollout = rollouts.get(run["id"])
            content += '<div class="publishing-block"><h4>' + ("Steam branches" if rollout else "Steam beta promotion") + '</h4>'
            review = steam_reviews.get(run["id"])
            if review:
                labels = {"prepared-beta": "Open beta review", "promotion-queued": "View beta promotion status",
                          "unknown": "Reconcile beta promotion"}
                content += '<p>' + _link(labels[review["state"]] + ' · ' + review["branch"], "releases",
                                        anchor="release-" + review["id"]) + '</p>'
            if rollout:
                url = release_href(rollout["group"], rollout["workspace"]) if rollout["workspace"] else rollout_href(rollout["id"])
                content += ('<p>The release sets its configured branches live. <a href="' + _escape(url) + '">Open the release</a></p>')
            elif not project.get("revision") or project_revision(config, languages=project["languages"]) != project["revision"]:
                content += '<p>The destination settings changed after upload. Use Steamworks to manage this BuildID.</p>'
            else:
                controls = _steam_beta_controls(run, form, steam_key=steam_key, saved=branch_lists.get(config["target"]),
                                                configured=beta_branches.get(run["project"], ""))
                content += _disclose("Check another beta branch", controls) if review else controls
            content += '</div>'
        content += '</div></details>'
    if len(history) > visible_runs:
        content += '</details>'
    return content + '</section>'


def render_steam_releases(records: RunHistory, form, *, steam: bool, secure: bool, steam_key: bool,
                          beta_review_error: str, open_release_id: str) -> str:
    projects = records.activity.projects
    snapshot = records.activity.snapshot
    rendered_at = records.rendered_at
    promotions = {run["release"]: run for run in reversed(records.runs) if run["operation"] == "promote-beta"}
    unresolved_betas = {(run["project_config"]["target"], run["branch"].lower()): run
                        for run in promotions.values() if run["state"] in _RECONCILE}
    visible_release_ids = {release["id"] for release in snapshot["releases"]}
    releases = '<section id="releases" class="publishing-section"><p>A project release sets its own Steam branches live. Use this page for a Steam build uploaded outside a project release.</p>'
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
                releases += '<div class="publishing-approval"><h2>Approve beta promotion</h2><p>The branch check is valid for five minutes after preparation.</p>'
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
    return releases + '</section>'


def render_release_overview(snapshot: dict, projects: dict) -> str:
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
            status = _run_label(run)
            if build_id:
                status += " · BuildID " + str(build_id)
            destination = _destination(project)
            add(run, source, ("upload", project["provider"], destination), provider_name + " · " + destination,
                status, "run-" + run["id"], _run_time(run))
    for release in snapshot["releases"]:
        upload = uploads.get(release["run"]) or release.get("upload", {})
        source = upload.get("source") or {}
        if source.get("kind") in {"github", "github-depots"}:
            label = "Steam branch · " + upload["project_config"]["target"] + " / " + release["branch"]
            status = _RELEASE_STATES.get(release["state"], _RUN_STATES.get(release["state"], release["state"]))
            add(release, source, ("branch", upload["project_config"]["target"], release["branch"]), label,
                status + " · BuildID " + release["build_id"], "release-" + release["id"],
                release.get("live_check", {}).get("at", release.get("confirmed_at", release.get("finished", release["created"]))))
    content = '<section id="release-overview" class="publishing-section">'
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
