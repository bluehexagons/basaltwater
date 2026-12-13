"""Publishing preparation results and review of the exact build before upload."""

from __future__ import annotations

from common.service_tools.web_panel_publishing_activity import PublishingActivity, _IN_PROGRESS, _RECONCILE
from common.service_tools.web_panel_publishing_components import (
    _PROVIDERS, _checkbox, _destination, _disclose, _escape, _fact, _hidden, _link, _record, _run_href,
    _select, _source_details, _source_fact, _status, _time, _web_build_check, draft_options,
)


def _focused_build(fragment: str, summary: str) -> str:
    return (f'<article class="publishing-card publishing-record-card" data-publishing-card="{_escape(fragment)}">'
            f'<h2 class="publishing-focus-heading">{summary}</h2>'
            f'<div class="publishing-record-content" id="{_escape(fragment)}">')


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


def _preparations(activity: PublishingActivity, preparations: list[dict], form, *, secure: bool,
                  preparation_id: str) -> str:
    content = ('<ul class="publishing-preparations">' if preparation_id else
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
        project = activity.projects[request["project"]]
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
                if active_id := activity.preparing_projects.get(request["project"]):
                    content += _link("View current preparation", "builds", preparation=active_id)
                else:
                    content += form("prepare-retry", _hidden("preparation", request["id"]), "Retry this archive selection",
                                    fragment="build-preparations")
            else:
                content += _link("Return to destination", "destination", destination=project["id"])
            if (secure and not request.get("restore_archive") and project.get("github_repository")
                    and request["source"]["kind"] in {"github", "github-depots"}):
                content += form("browse-releases", _hidden("project", project["id"]), "Choose another GitHub release")
        if request.get("artifact") in activity.artifact_ids:
            content += _link("Review prepared build", "builds", build=request["artifact"], anchor="build-" + request["artifact"])
        content += '</li>'
    content += '</ul>'
    if len(preparations) > visible_preparations:
        content += '</details>'
    return content


def _bundled_notes(artifact: dict, project: dict, drafts: dict, missing_notes: set[str], form, fragment: str) -> str:
    reviews = artifact.get("text_reviews", {})
    reviewed_options = draft_options(
        item for item in drafts.values() if item["project"] == project["id"] and item["review"]
        and item["project_revision"] == project.get("revision")
    )
    content = '<div class="publishing-block"><h3>Bundled release notes</h3>'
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
    return content


def _artifact(activity: PublishingActivity, artifact: dict, drafts: dict, form, tools, *, secure: bool, focused: bool) -> str:
    projects = activity.projects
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
    unresolved = activity.unresolved_uploads.get((service, project["target"]))
    upload = activity.snapshot.get("artifact_uploads", {}).get(artifact["id"])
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
        return (f'<article class="publishing-list-row" id="{_escape(fragment)}">' + summary +
                _link("Review build", "builds", build=artifact["id"], style="secondary") + '</article>')
    source = artifact.get("source") or {}
    content = _focused_build(fragment, summary) + '<dl class="publishing-facts">'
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
        if service == "butler" and not needs_restore and ("butler" in tools and secure or artifact.get("itch_preview")):
            previews = _disclose("itch.io file comparison", _itch_preview(artifact, form, fragment),
                                 opened=bool(artifact.get("itch_preview")))
        if service == "steamcmd" and not needs_restore and ("steamcmd" in tools and secure or artifact.get("steam_preview")):
            previews = _disclose("SteamPipe preview", _steam_preview(artifact, form, fragment),
                                 opened=bool(artifact.get("steam_preview")))
        if artifact["public_text"]:
            content += _bundled_notes(artifact, project, drafts, missing_notes, form, fragment)
        if not (upload_blocked or missing_notes or needs_restore) and service in tools and secure:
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
        elif not upload_blocked and service not in tools:
            content += '<p>' + _link("Check the publishing tool", "accounts") + ' for this destination.</p>'
    content += previews + _disclose("Checksums and build details", details)
    sibling_channels = [(candidate["id"], candidate["target"]) for candidate in projects.values()
                        if not candidate.get("archived") and service == candidate["provider"] == "butler"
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
    other_actions += form("artifact-remove", _hidden("artifact", artifact["id"]), "Preview removal")
    content += _disclose("Other build actions", other_actions) + '</div></article>'
    return content


def render_builds(activity: PublishingActivity, form, tools, *, secure: bool, artifact_id: str, preparation_id: str) -> str:
    snapshot = activity.snapshot
    preparations = snapshot.get("preparations", [])
    focused_build = artifact_id
    if preparation_id:
        request = next((item for item in preparations if item["id"] == preparation_id), None)
        preparations = [request] if request else []
        focused_build = request.get("artifact", "") if request else ""
    elif artifact_id:
        preparations = []
    focused = bool(artifact_id or preparation_id)
    artifact_ids = activity.artifact_ids
    content = '<section id="builds" class="publishing-section">'
    if focused:
        content += '<p>' + _link("All prepared builds", "builds") + '</p>'
    elif secure and artifact_ids:
        content += '<p>' + _link("Storage planner", "storage") + '</p>'
    content += '<div id="build-preparations">'
    if preparations and focused_build not in artifact_ids:
        content += _preparations(activity, preparations, form, secure=secure, preparation_id=preparation_id)
    content += '</div>'
    visible_artifacts = [item for item in snapshot["artifacts"] if not focused or item["id"] == focused_build]
    if focused and (artifact_id and not visible_artifacts or preparation_id and not preparations):
        content += '<p class="empty">This prepared build or preparation is no longer available.</p>'
    elif preparation_id and focused_build and not visible_artifacts:
        content += '<p class="empty">The prepared build is no longer available.</p>'
    if not focused and not visible_artifacts:
        if activity.projects:
            content += '<p class="empty">No prepared builds. <a href="/publishing">Choose a project’s build source</a> to prepare one.</p>'
        elif secure and any(provider in tools for provider in _PROVIDERS):
            content += '<p class="empty">No publishing destinations yet. ' + _link("Add a destination", "new-destination") + ' to configure a build source.</p>'
        else:
            content += '<p class="empty">No prepared builds.</p>'
    drafts = {item["id"]: item for item in snapshot["drafts"]}
    for artifact in visible_artifacts:
        content += _artifact(activity, artifact, drafts, form, tools, secure=secure, focused=focused)
    return content + '</section>'
