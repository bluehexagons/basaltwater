"""Publishing destination setup, build sources and preparation schedules."""

from __future__ import annotations

from common.service_tools.web_panel_publishing_components import (
    _PROVIDERS, _checkbox, _destination, _disclose, _escape, _fact, _fieldset, _github_repository_field,
    _hidden, _input, _itch_channel_help, _link, _panel, _screen_intro, _select, _source_label, _status, _time,
)
from common.service_tools.web_panel_publishing_navigation import record_href
from lib.publishing import editor_link


IMPORT_PATH = "/publishing/import"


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


def _interval_input(minutes: int) -> str:
    return ('<label><span>Preparation interval (minutes)</span><small>Enter 5 to 43,200 minutes.</small>'
            f'<input name="interval" type="number" min="5" max="43200" value="{minutes}" required></label>')


def render_destination(snapshot, projects, organization, progress, form, tools, *, secure: bool, view: str,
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
        sources = (_select("source", "Build source", [("github", "GitHub release"), ("completed", "Completed local or shared build")],
                           selected=(draft or {}).get("source", ""))
                   if asset and (archive or folder) else "")
        content += _disclose("Schedule build preparation", form("schedule", _hidden("project", destination_id) + sources +
                             _interval_input(60), "Save preparation schedule"), opened=draft is not None)
    return name, content


def render_schedules(jobs: list[dict], projects: dict, artifact_ids: set[str], form, *, secure: bool) -> str:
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
                                     form("job-edit", _hidden("job", job["id"]) + _interval_input(job["interval"] // 60),
                                          "Save interval", fragment=fragment))
            content += _disclose("Remove this schedule", form("job", _hidden("job", job["id"]) + _hidden("action", "remove"),
                                 "Remove schedule", fragment=fragment, style="danger"))
        content += '</article>'
    return content + '</section>'
