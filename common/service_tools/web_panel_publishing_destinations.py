"""Publishing destination setup, build sources and preparation schedules."""

from __future__ import annotations

from common.service_tools.web_panel_publishing_components import (
    _PROVIDERS, _checkbox, _destination, _disclose, _escape, _fact, _fieldset, _github_repository_field,
    _hidden, _input, _itch_channel_help, _link, _panel, _screen_intro, _select, _source_label, _status, _time,
)
from common.service_tools.web_panel_publishing_navigation import record_href
from lib.publishing import destination_revision, editor_link


IMPORT_PATH = "/publishing/import"


def _destination_fields(service: str, project: dict, *, target_locked: bool, tools, snapshot: dict, steam_catalog,
                        draft: dict | None = None) -> str:
    draft = draft or {}
    creating = not project
    if creating:
        identity = _disclose("Custom destination ID", _input(
            "id", "Destination ID", draft.get("id", ""), required=False,
            hint="Leave blank to generate an ID from the storefront target."), opened=bool(draft.get("id")))
    else:
        identity = _hidden("id", project["id"]) + _hidden("settings_revision", destination_revision(project))
    if target_locked:
        draft = {**draft, "target": project["target"]}
    project = {**project, **draft}
    destination = _hidden("provider", service) + _input(
        "title", "Destination name", project.get("title", ""), required=False, hint="Optional. Shown in Projects.")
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
        destination += _input("username", "Steam account name", project.get("username", ""), hint="Use the account’s sign-in name.")
    exports = (_input("archive_root", "Shared ZIP directory", project.get("archive_root", ""), required=False,
                      hint="Use the mounted directory that contains publishing-archive.json.") +
               _input("build_root", "Completed export directory", project.get("build_root", ""), required=False,
                      hint="Use this for unpacked exports when the shared ZIP directory is blank.") +
               _input("record", "Completion record", project.get("record", ".basaltwater/publishing-complete.json"), required=False,
                      hint="For unpacked exports. Relative to the export directory or checkout."))
    setup_mount = snapshot.get("github_archive_default", "") if creating and not draft else ""
    storage_hint = ("Prefilled from VM setup. Clear to use local storage or enter another mount." if setup_mount
                    else "Optional. Keep compressed builds on a writable HDD or SMB mount. Leave blank for local storage.")
    github = (_github_repository_field(project.get("github_repository", ""), browse="gh" in tools) +
              _input("github_asset", "Release asset filename", project.get("github_asset", ""), required=False,
                     hint="Optional. Set a ZIP or tar.gz pattern for automatic checks, e.g. game-{tag}.zip or game-{version}.zip."))
    options = (_input("github_workflow", "GitHub Actions workflow", project.get("github_workflow", ""), required=False,
                     hint="Enter a filename such as release.yml, or leave blank to show all workflows.") +
              _input("github_storage", "Archive storage mount", project.get("github_storage", setup_mount), required=False,
                     hint=storage_hint) +
              '<div class="publishing-options">' +
              _checkbox("github_prerelease", "Track prereleases", checked=project.get("github_prerelease", False)) +
              _checkbox("github_unwrap", "Remove the outer archive folder", checked=project.get("github_unwrap", False)) +
              _checkbox("github_attest", "Require signed GitHub artifact attestations", checked=project.get("github_attest", False)) +
              '</div>')
    if service == "steamcmd":
        extra_depots = project.get("extra_depots", [])
        depots = _input("extra_depots", "Additional Steam depot IDs",
                        extra_depots if isinstance(extra_depots, str) else ", ".join(extra_depots),
                        required=False, hint="Comma-separated. Choose one GitHub release archive per depot.")
        mappings = project.get("github_depot_assets", {})
        if isinstance(mappings, dict):
            mappings = "\n".join(depot + "=" + filename for depot, filename in mappings.items())
        depots += ('<label class="publishing-wide">Steam depot archive filenames'
                   '<small>Optional for multiple depots. Enter one mapping per line, such as 1234=game-windows-{tag}.zip.</small>'
                   '<textarea name="github_depot_assets" rows="3" maxlength="1500">\n' + _escape(mappings) + '</textarea></label>')
        destination += _disclose("Multiple Steam depots", _fieldset("GitHub release archives", depots),
                                 opened=bool(extra_depots or mappings))
    exports += (_input("repository", "Local project checkout", project.get("repository", ""), required=False,
                       hint="Optional. Use for release writing or as the base directory for completed exports.") +
                _input("gogs_repository", "Gogs repository URL", project.get("gogs_repository", ""), required=False,
                       hint="Optional. Link the builder’s repository or mirror."))
    local = any(project.get(key) for key in ("archive_root", "build_root", "repository", "gogs_repository"))
    configured = any(project.get(key) for key in ("github_workflow", "github_storage", "github_prerelease",
                                                    "github_unwrap", "github_attest"))
    github += _disclose("GitHub options", _fieldset("Release settings", options), opened=configured)
    return (_fieldset("Destination", destination + identity) +
            '<p class="publishing-source-hint">Choose at least one build source. Saving does not upload a build.</p>' +
            _disclose("GitHub releases", _fieldset("Release source", github),
                      opened=bool(project.get("github_repository") or configured or not local)) +
            _disclose("Local or shared builds", _fieldset("Completed builds", exports), opened=local))


def _management(project: dict, form, removable: bool, schedule: str, enabled: bool) -> str:
    key = project["id"]
    identity = _hidden("id", key) + _hidden("revision", destination_revision(project))
    if project.get("archived"):
        actions = form("destination-restore", identity, "Restore destination", style="primary")
        note = "Archived. Restore this destination to show it in Projects and link it to release tracks."
    else:
        actions = form("destination-archive", identity, "Archive destination")
        note = "Archiving hides this destination from the active list. You can restore it at any time."
    if removable:
        actions += _disclose("Remove destination",
                             "<p>Permanently delete the saved settings from this VM. Storefronts, repositories and files stay intact.</p>" +
                             form("destination-remove", identity + _checkbox(
                                 "confirmation", "Remove " + _destination(project) + " permanently", required=True),
                                 "Remove destination", style="danger"))
    else:
        note += " Saved activity prevents permanent removal. History and pending work stay intact."
    if schedule:
        message = "Automatic checks continue while archived." if enabled else "Automatic checks are paused."
        note += '</p><p>' + _status(message, "attention" if enabled else "neutral") + " " + schedule
    return _panel("Manage " + project.get("title", key), "<p>" + note + "</p>" +
                  '<div class="publishing-management">' + actions + '</div>')


def _interval_input(minutes: int) -> str:
    return ('<label><span>Preparation interval (minutes)</span><small>Enter 5 to 43,200 minutes.</small>'
            f'<input name="interval" type="number" min="5" max="43200" value="{minutes}" required></label>')


def _new_destination(snapshot, form, tools, secure: bool, storefront: str, steam_key: bool,
                     steam_catalog, draft: dict | None) -> tuple[str, str]:
    providers = [service for service in _PROVIDERS if service in tools]
    title = "Add a destination"
    content = _screen_intro(_link("Projects"), "", [])
    if not secure:
        return title, content
    if storefront in providers:
        title = "Add " + _PROVIDERS[storefront] + " destination"
        content = _screen_intro(_link("Add a destination", "new-destination"), _PROVIDERS[storefront], [])
        if storefront == "steamcmd" and steam_key and not steam_catalog:
            content += form("steam-catalog", "", "Find Steam apps")
        fields = _destination_fields(storefront, {}, target_locked=False, tools=tools, snapshot=snapshot,
                                     steam_catalog=steam_catalog, draft=draft)
        return title, content + _panel("Destination and build source", form(
            "project", _hidden("create", "yes") + fields, "Save destination", style="primary"))
    content += ('<p>Publish to one channel or app. For Testing and Default releases, ' +
                _link("import a project", "projects") + ' instead.</p>')
    options = []
    if "butler" in providers:
        options.append(_panel("itch.io", '<p>Pick a game and channel or enter the channel address.</p>'
                              '<div class="publishing-links">' +
                              f'<a class="publishing-button primary" href="{IMPORT_PATH}">Add from itch.io</a>' +
                              _link("Configure itch.io manually", "new-destination", storefront="butler") + '</div>'))
    if "steamcmd" in providers:
        options.append(_panel("Steam", '<p>Connect a Steam app and one or more depots.</p>' +
                              _link("Configure Steam manually", "new-destination", storefront="steamcmd", style="secondary")))
    if not options:
        return title, content + "<p>Install Butler or SteamCMD on this VM to add a destination.</p>"
    return title, content + '<div class="publishing-grid">' + "".join(options) + '</div>'


def _build_sources(project: dict, progress: str, form, can_edit: bool, archive: str, folder: str) -> str:
    destination_id = project["id"]
    repository = project.get("github_repository", "")
    asset = project.get("github_asset", "")
    sources = []
    if repository:
        github = ('<h3>GitHub releases</h3><p><a href="https://github.com/' + _escape(repository) + '/releases">' +
                  _escape(repository) + '</a></p>')
        if asset:
            github += '<p><code>' + _escape(asset) + '</code></p>'
        if can_edit:
            github += '<div class="publishing-project-actions">' + form(
                "browse-releases", _hidden("project", destination_id), "Choose GitHub release", style="primary")
            if project.get("github_depot_assets") or asset and not project.get("extra_depots"):
                fields = _hidden("project", destination_id) + _hidden("revision", project.get("revision", "")) + _hidden("latest", "yes")
                github += form("prepare", fields,
                               "Import latest GitHub prerelease" if project.get("github_prerelease") else "Import latest GitHub release")
            github += '</div>'
        sources.append(github)
    if archive or folder:
        local = ('<h3>' + ("Shared ZIP" if archive else "Completed export") + '</h3><p><code>' +
                 _escape(archive or folder) + '</code></p>')
        if can_edit:
            local += form("prepare", _hidden("project", destination_id),
                          "Prepare latest shared ZIP" if archive else "Prepare completed build",
                          style="secondary" if repository else "primary")
        sources.append(local)
    publish = progress
    if can_edit:
        publish += '<p>Prepare files on this VM, then review the build before uploading to ' + _escape(_destination(project)) + '.</p>'
    publish += '<div class="publishing-grid">' + "".join("<div>" + source + "</div>" for source in sources) + '</div>'
    return _panel("Prepare a build" if can_edit else "Build sources", publish)


def render_destination(snapshot, projects, organization, progress, form, tools, *, secure: bool, view: str,
                       destination_id: str, storefront: str, steam_key: bool, steam_catalog, draft: dict | None,
                       removable: bool = False) -> tuple[str, str]:
    if view == "new-destination":
        return _new_destination(snapshot, form, tools, secure, storefront, steam_key, steam_catalog, draft)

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
    job = next((item for item in snapshot["jobs"] if item["project"] == destination_id and item["state"] != "removed"), None)
    schedule = _link("Manage preparation schedule", "jobs", anchor="job-" + job["id"]) if job else ""
    tool = "Butler" if service == "butler" else "SteamCMD"
    missing = "" if service in tools else f"<p>Install {tool} on this VM to edit settings and prepare builds.</p>"
    if view == "destination-settings":
        content = _screen_intro(_link(name, "destination", destination=destination_id), _escape(target), [])
        if secure and not linked_tracks:
            content += _management(project, form, removable, schedule, bool(job and job["state"] == "enabled"))
        if secure and linked_tracks:
            links = [_link(track["name"], "track-settings", track=track["id"]) for track in linked_tracks]
            content += "<p>To archive or remove this destination, unlink it from " + " and ".join(links) + " first.</p>"
        if can_edit:
            fields = _destination_fields(service, project, target_locked=bool(linked_tracks), tools=tools,
                                         snapshot=snapshot, steam_catalog=(), draft=draft if service == storefront else None)
            content += _panel("Destination and build sources", form("project", fields, "Save changes", style="primary"))
        return "Destination settings", '<div id="destination-settings-' + _escape(destination_id) + '">' + content + missing + '</div>'

    back = _link(group["title"], "project", group=group["id"]) if group else _link("Projects")
    actions = [_link("Destination settings", "destination-settings", destination=destination_id)] if secure else []
    content = _screen_intro(back, _escape(target), actions) + missing
    if project.get("archived"):
        content += _status("Archived", "attention") + form(
            "destination-restore", _hidden("id", destination_id) + _hidden("revision", destination_revision(project)),
            "Restore destination")
        can_edit = False
    github_only = project.get("github_attest") or project.get("extra_depots")
    archive = "" if github_only else project.get("archive_root", "")
    folder = "" if archive or github_only else project.get("build_root") or project["repository"]
    build = _build_sources(project, progress[destination_id], form, can_edit, archive, folder)
    content += '<div id="' + _escape(fragment) + '">' + build + '</div>'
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
    if project["repository"]:
        languages = project.get("languages")
        storefront_links += '<p>' + (_escape("Writing languages · " + ", ".join(languages["supported"])) if languages else
                                     "Project manifest unavailable or invalid") + '</p>'
    content += '<div class="publishing-grid">' + _panel(_PROVIDERS[service] + " tools", storefront_links)
    mappings = project.get("github_depot_assets")
    asset = project.get("github_asset")
    if job:
        content += _panel("Preparation schedule", _status(job["state"].capitalize()) + '<p>' + schedule + '</p>')
    elif can_edit and (mappings or not project.get("extra_depots") and (archive or folder or asset)):
        sources = (_select("source", "Build source", [("github", "GitHub release"), ("completed", "Completed local or shared build")],
                           selected=(draft or {}).get("source", ""))
                   if asset and (archive or folder) else "")
        fields = _hidden("project", destination_id) + sources + _interval_input(60)
        schedule = _disclose("Schedule build preparation", form("schedule", fields, "Save preparation schedule"),
                             opened=draft is not None)
        content += _panel("Automatic checks", "<p>Check for new builds on a schedule. Uploads still need approval.</p>" + schedule)
    return name, content + '</div>'


def render_schedules(jobs: list[dict], projects: dict, artifact_ids: set[str], form, *, secure: bool) -> str:
    content = '<section id="jobs" class="publishing-section"><h2>Preparation schedules</h2><p>Schedules prepare completed builds for manual approval.</p>'
    if not jobs:
        content += '<p class="empty">No preparation schedules yet. Open a <a href="/publishing">destination</a> to schedule a build check.</p>'
    for job in jobs:
        fragment = "job-" + job["id"]
        enabled = job["state"] == "enabled"
        project = projects[job["project"]]
        destination = _link(project.get("title", project["id"]), "destination", destination=project["id"])
        content += (f'<article class="publishing-card" data-publishing-schedule data-publishing-card="{_escape(fragment)}"'
                    f' id="{_escape(fragment)}"><div class="publishing-heading"><h3>{destination}</h3>')
        content += _status(job["state"].capitalize(), "success" if enabled else "neutral") + '</div>'
        content += '<p>' + _escape(_destination(project)) + '</p>'
        if project.get("archived"):
            content += _status("Archived destination", "attention")
        content += '<dl class="publishing-facts">' + _fact("Interval", str(job["interval"] // 60) + " minutes")
        if job.get("source") == "github":
            content += _fact("Build source", "GitHub prereleases" if project.get("github_prerelease")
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
                                     form("job-edit", _hidden("job", job["id"]) + _interval_input(job["interval"] // 60),
                                          "Save interval", fragment=fragment))
            content += _disclose("Remove this schedule", form("job", _hidden("job", job["id"]) + _hidden("action", "remove"),
                                 "Remove schedule", fragment=fragment, style="danger"))
        content += '</article>'
    return content + '</section>'
