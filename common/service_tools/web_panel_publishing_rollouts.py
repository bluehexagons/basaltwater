"""Project organization and release rollout views."""

from __future__ import annotations

from collections import Counter
from urllib.parse import quote, urlencode

from common.service_tools.web_panel_publishing import (
    _STYLE, _destination, _disclose, _escape, _fact, _fieldset, _hidden, _input,
    _publishing_form, _select, _source_fact, _status,
)
from common.service_tools.web_panel_publishing_releases import github_release_error
from common.service_tools.web_panel_templates import render_document
from lib.publishing_github import ReleaseImportError, expand_asset_pattern, published_release_archives
from lib.publishing_itch import failed_check, rollout_channel_status, status_build_id
from lib.publishing_rollouts import (
    ACTIVE, MAX_ITCH_CHANNELS, SUCCESS, UNCERTAIN, RolloutError, can_reprepare, destination_matches_repository, find_track_rollouts,
    next_release_tracks, ready_to_approve, review_token, rollout_source, rollout_sources, steam_ready, track_release_context,
)
from lib.publishing_store import digest
from lib.release_management import validate_release_tag


PATH = "/publishing/rollout"
STATUS_PATH = "/publishing/rollout-status"
RELEASES_ACTION = "/actions/publishing/browse-track-releases"

_STYLE_ROLLOUTS = """
.publishing-project-toolbar { display:flex; align-items:end; flex-wrap:wrap; gap:8px 16px; margin:0 0 12px; }
.publishing-project-actions-menu { margin-top:0; flex-basis:100%; }
.publishing-project-actions-menu > details { margin-top:0; border-top:0; }
.publishing-project-heading { display:flex; flex-wrap:wrap; align-items:baseline; justify-content:space-between; gap:6px 16px; }
.publishing-project-heading h3 { font-size:1.25rem; }
.publishing-project-heading p { margin:0; }
.publishing-track-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,23rem),1fr)); gap:12px;
  margin-block:14px; }
.publishing-track { display:grid; align-content:start; min-width:0; padding:14px; gap:10px;
  border:1px solid var(--line); border-radius:9px; background:var(--bg); }
.publishing-track:target { outline:2px solid var(--accent); outline-offset:2px; }
.publishing-track-header { display:flex; align-items:baseline; justify-content:space-between; flex-wrap:wrap; gap:4px 12px; }
.publishing-track-header h4 { font-size:1.05rem; }
.publishing-track p { margin:0; }
.publishing-track-destinations { display:grid; gap:8px; list-style:none; padding:0; margin:0; }
.publishing-track-destinations li { padding-inline-start:9px; border-inline-start:2px solid var(--line); }
.publishing-track-destinations small { display:block; color:var(--muted); }
.publishing-track-prepare { padding-top:10px; border-top:1px solid var(--line); }
.publishing-track-prepare > .publishing-form { margin:0 0 6px; }
.publishing-track-prepare > .publishing-form > label { flex:1 1 13rem; }
.publishing-track-targets { display:flex; flex-wrap:wrap; gap:4px 20px; margin:6px 0; padding-left:20px; overflow-wrap:anywhere; }
.publishing-track-choices { grid-column:1/-1; }
.publishing-track-choices > div { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,270px),1fr)); gap:4px 12px; }
.publishing-track-choices label { overflow-wrap:anywhere; }
.publishing-project-card { overflow-wrap:anywhere; }
.publishing-project-card[hidden] { display:none; }
.publishing-project-search { flex:1 1 14rem; max-width:28rem; margin:0; }
.publishing-project-search[hidden] { display:none; }
.publishing-project-search p { flex-basis:100%; margin:0; }
.publishing-project-search p:empty { display:none; }
.publishing-track-targets li { max-width:100%; }
.publishing-track .publishing-links { gap:0 12px; }
.publishing-track .publishing-links a { display:inline-flex; align-items:center; min-height:44px; }
.publishing a.publishing-import-link { display:inline-flex; align-items:center; padding:10px 14px; border-radius:9px;
  background:var(--accent); color:var(--panel); font-weight:750; text-decoration:none; margin-block:0; }
.publishing-import-link:hover { text-decoration:underline; }
.publishing-rollout-stage { padding:12px 14px; margin:0 0 12px; border-inline-start:3px solid var(--accent);
  border-radius:7px; background:var(--accent-soft); }
.publishing-rollout-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,280px),1fr)); gap:12px; }
.publishing-rollout-grid .publishing-card { margin:0; min-width:0; overflow-wrap:anywhere; }
.publishing-rollout-grid h3 { margin-top:0; }
.publishing-rollout .publishing-facts dd { overflow-wrap:anywhere; min-width:0; }
.publishing-rollout .publishing-approval { margin-block:12px; }
.publishing-rollout .publishing-approval > h2 { margin-top:0; }
.publishing-track-releases { max-width:62rem; margin-inline:auto; overflow-wrap:anywhere; }
.publishing-track-releases .publishing-heading { align-items:baseline; }
.publishing-track-releases .publishing-heading h2 { margin:0; font-size:1.12rem; }
.publishing-track-releases .publishing-heading p { margin:0; }
.publishing-track-releases .publishing-card .publishing-form { margin-bottom:0; }
.publishing-track-releases .publishing-facts dd { min-width:0; }
.publishing-next-track { margin-top:16px; }
.publishing-next-track h2 { margin-top:0; }
.publishing-next-track-actions { display:flex; flex-wrap:wrap; gap:8px; }
.publishing-next-track-actions .publishing-form { margin:0; }
.publishing-next-track-actions > a { display:inline-flex; align-items:center; padding:10px 14px;
  border-radius:9px; font-weight:750; text-decoration:none; }
.publishing-next-track-actions > a:hover { text-decoration:underline; }
"""


def rollout_href(key: str) -> str:
    return PATH + "?" + urlencode({"id": key})


def _steam_label(branch: str) -> str:
    return "default branch" if branch == "default" else "beta · " + branch


def _track_fields(group: dict, track: dict, projects: dict, owners: dict[str, str], used_itch: set[str], tools) -> str:
    available = [item for item in projects.values() if owners.get(item["id"], group["id"]) == group["id"]
                 and (destination_matches_repository(item, group.get("github_repository", "")) or item["id"] in track.get("destinations", ()))
                 and (item["provider"] in tools or item["id"] in track.get("destinations", ()))]
    steam = sorted(((item["id"], _destination(item)) for item in available if item["provider"] == "steamcmd"), key=lambda row: row[1])
    itch = sorted((item for item in available if item["provider"] == "butler" and (
        item["id"] not in used_itch or item["id"] in track.get("destinations", ()))), key=lambda item: item["target"])
    fields = _hidden("group", group["id"])
    if track:
        fields += _hidden("track", track["id"]) + _hidden("revision", digest(track))
    fields += _input("name", "Track name", track.get("name", ""), hint="For example, Default or Testing.")
    if steam:
        fields += _fieldset("Steam", _select("steam", "Steam destination", steam, optional=True, selected=track.get("steam", ""),
                                             empty_label="No Steam destination") +
                            _input("branch", "Steam branch", track.get("branch", ""), required=False,
                                   hint="Enter default or the exact beta branch name. The switch happens in Steamworks."))
    if itch:
        choices = "".join(
            f'<label class="publishing-checkbox"><input type="checkbox" name="itch" value="{_escape(item["id"])}"'
            f'{" checked" if item["id"] in track.get("destinations", ()) else ""}>'
            f'<span>{_escape(item["target"])}</span></label>' for item in itch
        )
        fields += ('<fieldset class="publishing-track-choices"><legend>itch.io channels</legend>'
                   f'<small>Select up to {MAX_ITCH_CHANNELS} channels to publish together.</small><div>{choices}</div></fieldset>')
    return fields


def _track_preparation(track: dict, members: list[dict], repository: str, form, tools) -> str:
    if len(members) != len(track["destinations"]):
        return '<p class="status failed">A saved destination is missing. Edit the track and review its destinations.</p>'
    if unavailable := {item["provider"] for item in members} - tools:
        names = ", ".join(label for key, label in (("butler", "Butler"), ("steamcmd", "SteamCMD")) if key in unavailable)
        return '<p class="status">Install ' + names + ' on the publishing VM to prepare this track.</p>'
    try:
        sources = rollout_sources(members, repository)
    except RolloutError as exc:
        return '<p class="status">' + _escape(str(exc)) + '</p>'
    fields = _hidden("track", track["id"])
    preparation = fields + _hidden("revision", digest(track))
    if "github" in sources.values():
        content = form("browse-track-releases", fields, "Choose a GitHub release", style="primary")
        content += _disclose("Enter a tag manually", form("rollout-start", preparation +
                              _input("version", "GitHub release tag"), "Prepare rollout"))
    else:
        field = _input("version", "Build version", hint="Same version across all destinations." if len(members) > 1 else "")
        content = form("rollout-start", preparation + field, "Prepare rollout", style="primary")
    return '<div class="publishing-track-prepare">' + content + '</div>'


def _release_coverage(github: list[dict], tag: str, archives: dict) -> tuple[str, bool]:
    entries = ""
    ready = True
    for item in github:
        target = "Steam App " + item["target"] if item["provider"] == "steamcmd" else "itch.io · " + item["target"]
        patterns = item.get("github_depot_assets") or {item.get("depot", ""): item["github_asset"]}
        names = {depot: expand_asset_pattern(pattern, tag) for depot, pattern in patterns.items()}
        asset_ids = Counter(archives[name]["asset_id"] for name in names.values() if name in archives)
        for depot, name in names.items():
            label = target + (" · depot " + depot if depot else "")
            detail = '<code>' + _escape(name) + '</code>'
            if name not in archives:
                detail += ' · Archive unavailable'
                ready = False
            elif asset_ids[archives[name]["asset_id"]] > 1:
                detail += ' · Depot archives must be distinct'
                ready = False
            entries += _fact(label, detail)
    return '<dl class="publishing-facts">' + entries + '</dl>', ready


def _release_cards(manager, context: dict, repository: str, releases_url: str, tag: str, preparation: str, form) -> str:
    github = context["github"]
    private = bool(context["group"].get("github_private") or any(item.get("github_private") for item in github))
    if tag:
        try:
            validate_release_tag(tag)
        except ValueError:
            return '<p class="status failed" role="alert">Enter the GitHub release tag, for example v1.2.3.</p>'
        resume = find_track_rollouts(manager, context, [tag])
        if tag in resume:
            return ('<section class="publishing-card"><h2>' + _escape(tag) + '</h2>' +
                    _resume_rollout(resume[tag], tag) + '</section>')
    try:
        releases = list(published_release_archives(manager.home, repository, tag=tag, private=private))
    except ReleaseImportError as exc:
        retry = form("browse-track-releases", _hidden("track", context["track"]["id"]) +
                     (_hidden("tag", tag) if tag else ""), "Try again", style="primary")
        return github_release_error(exc, retry)
    except (OSError, RuntimeError, ValueError):
        return ('<p class="status failed" role="alert">Could not read GitHub releases. Check the repository, '
                'the VM’s connection, and its saved GitHub sign-in.</p>')
    if not releases:
        return '<p class="empty">No published releases found. Publish a release on GitHub, then check again.</p>'
    resume = find_track_rollouts(manager, context, [release[0] for release in releases]) if not tag else {}
    content = ""
    for release_tag, prerelease, archives in releases:
        coverage, ready = _release_coverage(github, release_tag, archives)
        url = releases_url + "/tag/" + quote(release_tag, safe="")
        release_type = "Prerelease" if prerelease else "Stable release"
        archive_status = _status("Archives available", "success") if ready else _status("Check archives", "attention")
        content += ('<section class="publishing-card"><div class="publishing-heading"><h2><a href="' + _escape(url) +
                    '" target="_blank" rel="noopener noreferrer">' + _escape(release_tag) + '</a></h2><p>' +
                    _escape(release_type) + ' · ' + archive_status + '</p></div>' + coverage)
        if release_tag in resume:
            content += _resume_rollout(resume[release_tag], release_tag)
        elif ready:
            content += form("rollout-start", preparation + _hidden("version", release_tag), "Prepare " + release_tag, style="primary")
        content += '</section>'
    return content


def _resume_rollout(rollout_id: str, tag: str) -> str:
    return ('<p><a class="publishing-button publishing-import-link" href="' + _escape(rollout_href(rollout_id)) +
            '">Open rollout for ' + _escape(tag) + '</a></p>')


def render_track_releases(state, page_style: str, track_id: str, *, tag: str = "", error: str = "",
                          retry_version: str | None = None) -> str:
    context = track_release_context(state.publishing, track_id, state.features().tools)
    track, group, github = (context[key] for key in ("track", "group", "github"))
    repository = github[0]["github_repository"] if github else ""
    tracked = _hidden("track", track["id"])
    preparation = tracked + _hidden("revision", digest(track))
    form = _publishing_form(state, True)
    content = ('<div class="publishing publishing-track-releases"><p><strong>' + _escape(group["title"]) + '</strong> · ' +
               _escape(track["name"]))
    if track["steam"]:
        content += ' · Steam ' + _escape(_steam_label(track["branch"]))
    content += '</p>'
    if error:
        content += '<p class="status failed" role="alert">' + _escape(error) + '</p>'
    if not repository and retry_version is None:
        content += '<p>This track uses completed builds. Go back to the track to enter its build version.</p>'
    if repository:
        releases_url = "https://github.com/" + repository + "/releases"
        content += ('<p>Choose a release from <a href="' + _escape(releases_url) + '" target="_blank" rel="noopener noreferrer">' +
                    _escape(repository) + ' (new tab)</a>. You’ll review the rollout before uploading.</p>')
        if context["completed"]:
            content += '<p>Local and shared builds must match this tag. The VM checks their versions during preparation.</p>'
        lookup = form("browse-track-releases", tracked + _input("tag", "GitHub release tag", tag[:128], hint="For example, v1.2.3."),
                      "Check release archives")
        content += _disclose("Find a specific tag", lookup, opened=bool(tag) or bool(error and retry_version is None))
        if not error:
            pinned_preparation = preparation + _hidden("source_revision", context["source_revision"])
            content += _release_cards(state.publishing, context, repository, releases_url, tag, pinned_preparation, form)
        content += form("browse-track-releases", tracked, "Show recent releases" if tag or error else "Refresh releases")
    if error and retry_version is not None:
        field = _input("version", "GitHub release tag" if repository else "Build version", retry_version[:160])
        retry = form("rollout-start", preparation + field, "Prepare rollout", style="primary")
        content += _disclose("Enter a tag manually", retry, opened=True) if repository else retry
    content += '</div>'
    title = "Choose a GitHub release" if repository else "Prepare rollout"
    return render_document(title=title, style=page_style + _STYLE + _STYLE_ROLLOUTS, navigation=state.navigation("publishing"),
                           header='<header class="dashboard-header"><h1>' + title + '</h1>'
                                  '<a class="refresh-link" href="/publishing#publishing-track-' + track["id"] +
                                  '">Back to release track</a></header>', content=content, footer="")


def render_projects(organization: tuple[list, list, list, dict], projects: dict, destination_cards: dict[str, str],
                    form, tools, *, secure: bool) -> str:
    from common.service_tools.web_panel_publishing_github import PATH as GITHUB_IMPORT, project_href

    groups, tracks, recent, latest_by_track = organization
    owners = {key: track["group"] for track in tracks for key in track["destinations"]}
    used_itch = {key for key in owners if key in projects and projects[key]["provider"] == "butler"}
    toolbar = ""
    if len(groups) > 1:
        toolbar += ('<div class="publishing-form publishing-project-search" data-publishing-project-search hidden>'
                    '<label>Search projects<input type="search" autocomplete="off" placeholder="Name, repo, track, or channel"></label>'
                    '<p class="publishing-muted" role="status"></p></div>')
    if secure:
        if "gh" in tools:
            toolbar += f'<a class="publishing-button publishing-import-link" href="{GITHUB_IMPORT}">Import from GitHub</a>'
        toolbar += '<div class="publishing-project-actions-menu">' + _disclose("Create a publishing project", form(
            "group-save", _input("title", "Project name"), "Create project", style="primary"), opened=not groups and "gh" not in tools) + '</div>'
    content = '<div class="publishing-project-toolbar">' + toolbar + '</div>' if toolbar else ""
    if not groups and "gh" in tools and secure:
        content += '<p class="empty">Import a GitHub repository, then connect the itch.io channels and Steam branches you publish to.</p>'
    for group in sorted(groups, key=lambda item: item["title"].casefold()):
        group_id = group["id"]
        anchor = "publishing-project-" + group_id
        group_repository = group.get("github_repository", "")
        own_tracks = sorted((track for track in tracks if track["group"] == group_id),
                            key=lambda track: (track["name"].casefold() != "default", track["name"].casefold()))
        keys = dict.fromkeys(key for track in own_tracks for key in track["destinations"] if key in destination_cards)
        search = " ".join([group["title"], group_repository, *(track["name"] + " " + track["branch"] for track in own_tracks),
                           *(" ".join((projects[key].get("title", ""), projects[key]["target"],
                                      projects[key].get("github_repository", ""))) for key in keys)])
        content += (f'<article class="publishing-card publishing-project-card" id="{anchor}" '
                    f'data-publishing-project="{_escape(search)}" aria-labelledby="{anchor}-title">'
                    f'<div class="publishing-project-heading"><h3 id="{anchor}-title">{_escape(group["title"])}</h3>')
        if group_repository:
            content += (f'<p><a href="https://github.com/{_escape(group_repository)}" target="_blank" rel="noopener noreferrer">'
                        f'{_escape(group_repository)} (new tab)</a>{" · Private" if group.get("github_private") else ""}</p>')
        content += '</div>'
        if not own_tracks:
            content += ('<p class="empty">Add a storefront destination to start a release track.</p>' if group_repository
                        else '<p class="empty">Add a track and link its storefront destinations.</p>')
        else:
            content += '<div class="publishing-track-grid">'
        for track in own_tracks:
            track_id = track["id"]
            content += (f'<section class="publishing-track" id="publishing-track-{track_id}" '
                        f'aria-labelledby="publishing-track-{track_id}-title">'
                        f'<div class="publishing-track-header"><h4 id="publishing-track-{track_id}-title">{_escape(track["name"])}</h4>')
            if latest := latest_by_track.get(track_id):
                content += f'<a href="{rollout_href(latest["id"])}">Open recent rollout · {_escape(latest["version"])}</a>'
            content += '</div>'
            targets = []
            members = [projects[key] for key in track["destinations"] if key in projects]
            for item in members:
                steam = item["provider"] == "steamcmd"
                label = ("Steam · " + _steam_label(track["branch"]) + " · App " if steam else "itch.io · ") + item["target"]
                mode = rollout_source(item)
                source = ""
                if mode == "github":
                    asset = f'{len(item["github_depot_assets"])} depot archives' if item.get("extra_depots") else item["github_asset"]
                    source = f'<small>{_escape(asset)}</small>'
                elif mode == "completed":
                    source = '<small>Completed build</small>'
                elif secure and item["provider"] in tools:
                    source = f'<small><a href="#destination-settings-{_escape(item["id"])}">Configure build source</a></small>'
                targets.append(f'<li><a href="#project-{_escape(item["id"])}">{_escape(label)}</a>{source}</li>')
            if targets:
                content += '<ul class="publishing-track-destinations" role="list" aria-label="Storefront destinations">' + "".join(targets) + '</ul>'
            if secure:
                content += _track_preparation(track, members, group_repository, form, tools)
                if group_repository:
                    links = []
                    if "butler" in tools and len(track["destinations"]) - bool(track["steam"]) < MAX_ITCH_CHANNELS:
                        links.append(f'<a href="{_escape(project_href(group_id, "butler", track_id))}">Add itch.io channel</a>')
                    if "steamcmd" in tools and not track["steam"]:
                        links.append(f'<a href="{_escape(project_href(group_id, "steamcmd", track_id))}">Add Steam to this track</a>')
                    if links:
                        content += '<p class="publishing-links">' + "".join(links) + '</p>'
                edit = form("track-save", _track_fields(group, track, projects, owners, used_itch, tools), "Save track", style="primary")
                remove = form("track-remove", _hidden("track", track["id"]) + _hidden("revision", digest(track)),
                              "Unlink this track", style="danger")
                content += _disclose("Edit track and channels", edit + _disclose(
                    "Unlink track", '<p>Its destinations and rollout history will remain available.</p>' + remove))
            content += '</section>'
        if own_tracks:
            content += '</div>'
        if secure:
            if group_repository:
                links = "".join(
                    f'<a href="{_escape(project_href(group_id, service))}">Add {label} destination</a>'
                    for service, label in (("butler", "itch.io"), ("steamcmd", "Steam")) if service in tools
                )
                if links:
                    links = '<p class="publishing-links">' + links + '</p>'
                    content += _disclose("Add a release track", links) if own_tracks else links
            elif tools.intersection({"butler", "steamcmd"}):
                content += '<p><a href="#new-destination">Add a destination</a></p>'
            settings = form("group-save", _hidden("group", group_id) + _input("title", "Project name", group["title"]), "Save name")
            if any(owners.get(item["id"], group_id) == group_id and item["provider"] in tools
                   and item["id"] not in used_itch and destination_matches_repository(item, group_repository)
                   for item in projects.values()):
                add_track = form("track-save", _track_fields(group, {}, projects, owners, used_itch, tools), "Add track", style="primary")
                if group_repository:
                    settings += _disclose("Link saved destinations to a new track", add_track)
                else:
                    content += _disclose("Add a track", add_track, opened=not own_tracks)
            if "gh" in tools and not group_repository:
                settings += f'<p><a href="{GITHUB_IMPORT}?group={group_id}">Link a GitHub repository</a></p>'
            if not own_tracks:
                settings += _disclose("Remove project", form("group-remove", _hidden("group", group_id),
                                                             "Remove empty project", style="danger"))
            content += _disclose("Project settings", settings)
        if keys:
            content += _disclose("Destination settings and tools", "".join(destination_cards[key] for key in keys))
        content += '</article>'
    if recent:
        entries = "".join(f'<li><a href="{rollout_href(item["id"])}">{_escape(item["project"])} · '
                          f'{_escape(item["name"])} · {_escape(item["version"])}</a></li>' for item in recent)
        content += _disclose("Rollout history", '<ul class="publishing-track-targets">' + entries + '</ul>')
    return content


def _run_href(key: str) -> str:
    return "/publishing?" + urlencode({"run": key}) + "#run-" + key


def _member_card(item: dict, details: dict, form, *, can_check_itch: bool) -> str:
    request, artifact, run = (item[key] for key in ("request", "artifact", "run"))
    member = item["member"]
    restore = item.get("restore", {})
    steam = member["provider"] == "steamcmd"
    target = ("Steam App " if steam else "itch.io · ") + member["target"]
    content = '<article class="publishing-card"><h3>' + _escape(target) + '</h3>'
    if steam:
        content += '<p>Branch · ' + _escape(_steam_label(details["rollout"]["track"]["branch"])) + '</p>'
        if depots := member.get("depots"):
            content += '<p>Steam depots · ' + _escape(", ".join(depots)) + '</p>'
    if item["revised"]:
        content += '<p class="status failed">Destination settings changed after preparation.</p>'
    if run:
        label = {
            "queued": "Upload queued", "running": "Uploading", "uploaded": "Upload received",
            "operator-confirmed": "Upload confirmed", "unknown": "Check storefront before retrying",
            "uploaded-unverified": "Check storefront before retrying", "preflight-failed": "Upload could not start",
            "not-submitted": "Upload cleared for retry", "cancelled": "Upload cancelled",
            "processing-failed": "Processing failure recorded · ready to retry",
        }.get(run["state"], "Check upload history")
        channel_status = ""
        if not steam and run["state"] in SUCCESS:
            channel_status = rollout_channel_status(run)
            label = {
                "checking": "Checking itch.io processing",
                "current": "Current at last itch.io check",
                "failed": "itch.io processing failed",
                "processing": "itch.io processing is still pending at last check",
                "different-build": "itch.io reported a different current build",
                "unverified": "Upload recorded · verify channel on itch.io",
            }[channel_status]
        content += f'<p><strong>{label}</strong> · <a href="{_run_href(run["id"])}">View upload</a></p>'
        if run.get("receipt"):
            content += '<p>BuildID <code>' + _escape(run["receipt"]) + '</code></p>'
            if steam and run["build_id"] != details["rollout"]["version"]:
                content += '<p>Identical files from ' + _escape(run["build_id"]) + ' · existing Steam upload</p>'
        if channel_status and run["id"] == member.get("run"):
            check = run.get("itch_check", {})
            if check.get("state") == "failed" and check.get("message"):
                content += '<p class="status failed">' + _escape(check["message"]) + '</p>'
            if can_check_itch and status_build_id(run) and channel_status != "checking":
                fields = _hidden("rollout", details["rollout"]["id"]) + _hidden("destination", member["project"])
                content += form("rollout-itch-check", fields, "Check itch.io again" if check else "Check itch.io build")
            if not details["changed"] and (failure := failed_check(run)):
                fields = (_hidden("rollout", details["rollout"]["id"]) + _hidden("run", run["id"]) +
                          _hidden("observed_at", str(failure["at"])))
                content += form("rollout-itch-allow-retry", fields, "Record failed processing and allow retry")
        if run["state"] == "preflight-failed" and run.get("message"):
            content += '<p>Last upload attempt · ' + _escape(run["message"]) + '</p>'
        if run["state"] == "preflight-failed" and run.get("needs_login"):
            name = "Steam" if steam else "itch.io"
            content += (f'<p><a href="/publishing#account-{member["provider"]}" target="_blank" rel="noopener">'
                        f'Check {name} sign-in (new tab)</a></p>')
    elif request and request["state"] in ACTIVE:
        content += '<p><strong>' + ("Preparing build" if request["state"] == "running" else "Preparation queued") + '</strong></p>'
    elif item["same_build"] and not item["block"]:
        content += '<p><strong>Ready for review</strong></p>'
    elif artifact and not item["same_build"]:
        content += '<p class="status failed">Found version ' + _escape(artifact["build_id"]) + '. Make the intended build available, then prepare again.</p>'
    elif not artifact:
        content += '<p class="status failed">' + _escape((request or {}).get("message") or "This destination needs a prepared build.") + '</p>'
    if item["block"]:
        if restore.get("state") not in ACTIVE:
            content += '<p class="status failed">' + _escape(item["block"]) + '</p>'
        if unresolved := item.get("unresolved_upload"):
            content += ('<p><a href="' + _escape(_run_href(unresolved)) +
                        '" target="_blank" rel="noopener">Open upload to reconcile (new tab)</a></p>')
    if artifact:
        if restore.get("state") in ACTIVE:
            label = "Archive restore queued" if restore["state"] == "queued" else "Restoring the reviewed archive from GitHub"
            content += '<p><strong>' + label + '</strong></p>'
        elif artifact.get("archive_needs_restore") and item["same_build"] and not details["changed"]:
            if restore.get("state") == "failed" and restore.get("message"):
                content += '<p class="status failed">' + _escape(restore["message"]) + '</p>'
            fields = _hidden("rollout", details["rollout"]["id"]) + _hidden("artifact", artifact["id"])
            archives = "archives" if artifact.get("depot_archives") else "archive"
            content += form("rollout-restore", fields, "Restore reviewed " + archives + " from GitHub")
        elif restore.get("state") == "prepared":
            content += '<p><strong>Archive restored</strong></p>'
        build_url = "/publishing?" + urlencode({"build": artifact["id"]}) + "#build-" + artifact["id"]
        content += ('<dl class="publishing-facts">' + _fact("Source", _source_fact(artifact.get("source"))) +
                    _fact("Build checksum", '<code>' + _escape(artifact["digest"]) + '</code>') + '</dl>'
                    '<p><a href="' + _escape(build_url) + '" target="_blank" rel="noopener">Inspect prepared build (new tab)</a></p>')
    if can_reprepare(details, item):
        content += form("rollout-retry", _hidden("rollout", details["rollout"]["id"]) +
                        _hidden("destination", member["project"]), "Prepare destination again")
    return content + '</article>'


def _rollout_stage(details: dict, *, can_approve: bool, can_switch: bool) -> str:
    if details["changed"] or details["commit_mismatch"]:
        return ""
    if can_approve:
        return ("Review and approve the remaining uploads below." if details["rollout"].get("approved_by") else
                "The builds are ready. Review the destinations and approve their uploads below.")
    if details["active"]:
        return "Work is in progress. This page updates as each destination finishes."
    if any(item["member"]["provider"] == "butler" and (run := item["run"]) and run["state"] in SUCCESS
           and rollout_channel_status(run) in {"processing", "different-build"} for item in details["members"]):
        return "Check itch.io again after the intended builds are current on their channels."
    if details["release"]:
        return "Steam switch recorded. Upload receipts are available below."
    if can_switch:
        return "Steam is ready for the manual branch switch. Follow the Steamworks instructions below."
    if not details["rollout"]["track"]["steam"] and all(
        item["run"] and item["run"]["state"] in SUCCESS and rollout_channel_status(item["run"]) != "failed"
        for item in details["members"]
    ):
        return "Uploads are recorded. Check itch.io channel status below."
    return "Check the destination details below for the next step."


def _next_track_actions(state, details: dict, form) -> str:
    version = details["rollout"]["version"]
    tracks = next_release_tracks(state.publishing, details, state.features().tools)
    if not tracks:
        return ""
    content = ('<section class="publishing-card publishing-next-track"><h2>Continue to another track</h2>'
               '<p>Use the same GitHub tag <strong>' + _escape(version) + '</strong>.</p>'
               '<div class="publishing-next-track-actions">')
    for track in tracks:
        if track["rollout"]:
            content += ('<a class="publishing-button secondary" href="' + _escape(rollout_href(track["rollout"])) +
                        '">Open ' + _escape(track["name"]) + ' rollout</a>')
        else:
            fields = _hidden("track", track["id"]) + _hidden("tag", version)
            content += form("browse-track-releases", fields, "Check " + track["name"] + " archives")
    return content + '</div></section>'


def render_status(state, details: dict, *, secure: bool) -> str:
    rollout = details["rollout"]
    track = rollout["track"]
    form = _publishing_form(state, secure)
    can_approve = secure and ready_to_approve(details)
    can_switch = secure and steam_ready(details)
    watch_recovery = not details["changed"] and any(
        item.get("unresolved_upload") or (item["run"] or {}).get("state") in UNCERTAIN for item in details["members"]
    )
    content = (f'<div tabindex="-1" data-rollout-content data-active="{str(details["active"]).lower()}" '
               f'data-watch-recovery="{str(watch_recovery).lower()}">')
    if status := _rollout_stage(details, can_approve=can_approve, can_switch=can_switch):
        content += '<p class="publishing-rollout-stage">' + status + '</p>'
    if details["changed"]:
        content += '<p class="status failed">Track or destination settings changed. Return to the project to prepare a new rollout.</p>'
    if details["commit_mismatch"]:
        content += '<p class="status failed">The GitHub tag resolved to different commits. Check the release and prepare a new tag.</p>'
    if secure:
        content += _next_track_actions(state, details, form)
    can_check_itch = secure and "butler" in state.features().tools
    content += ('<div class="publishing-rollout-grid">' + "".join(
        _member_card(item, details, form, can_check_itch=can_check_itch) for item in details["members"]
    ) + '</div>')
    if rollout.get("approved_by"):
        content += '<p>Uploads approved by ' + _escape(rollout["approved_by"]) + '.</p>'
    if can_approve:
        handoff = " Any Steam branch change happens in Steamworks after upload." if track["steam"] else ""
        upload_message = ("Queue the remaining uploads. In-progress and completed uploads are kept."
                          if rollout.get("approved_by") else "Queue uploads for the selected destinations.")
        content += ('<section class="publishing-approval"><h2>Approve rollout</h2>'
                    '<p>' + upload_message + handoff + '</p>' +
                    form("rollout-approve", _hidden("rollout", rollout["id"]) + _hidden("revision", review_token(details)) +
                         '<label class="publishing-checkbox"><input name="confirmation" value="yes" type="checkbox" required>'
                         '<span>I reviewed this version and these storefront destinations</span></label>',
                         "Approve uploads", style="primary") + '</section>')
    if track["steam"]:
        steam = next(item for item in details["members"] if item["member"]["project"] == track["steam"])
        content += '<section class="publishing-approval"><h2>Steamworks switch</h2>'
        if release := details["release"]:
            content += ('<p><strong>Switch recorded</strong> · ' + _escape(_steam_label(track["branch"])) +
                        ' · BuildID <code>' + _escape(release["build_id"]) + '</code></p>')
        elif details["changed"]:
            content += '<p>Prepare a rollout with the current track settings before switching the branch.</p>'
        elif details["commit_mismatch"]:
            content += '<p>Prepare all destinations from the same GitHub commit before switching the branch.</p>'
        elif can_switch:
            build_id = steam["run"]["receipt"]
            branch = ("the default branch" if track["branch"] == "default" else
                      'beta branch <code>' + _escape(track["branch"]) + '</code>')
            if any(item["member"]["provider"] == "butler" and
                   rollout_channel_status(item["run"]) == "unverified" for item in details["members"]):
                content += '<p class="status">Verify the current build on any unconfirmed itch.io channels before switching Steam.</p>'
            content += ('<p>In <a href="https://partner.steamgames.com/apps/builds/' + _escape(steam["member"]["target"]) +
                        '" target="_blank" rel="noopener noreferrer">Steamworks Builds &amp; Betas</a>, set BuildID <strong><code>' +
                        _escape(build_id) + '</code></strong> live on ' + branch +
                        '. After checking the live branch, record the BuildID here.</p>' +
                        form("rollout-steam", _hidden("rollout", rollout["id"]) + _input("build_id", "Live Steam BuildID"),
                             "Record Steam switch", style="primary"))
        else:
            content += ('<p>Wait for the uploads and itch.io processing checks before switching the Steam branch.</p>'
                        if len(details["members"]) > 1 else '<p>Wait for the Steam upload before switching the branch.</p>')
        content += '</section>'
    return content + '</div>'


def render_rollout(state, page_style: str, details: dict, *, secure: bool, error: str = "") -> str:
    rollout = details["rollout"]
    track = rollout["track"]
    heading = _escape(track["name"]) + " rollout · " + _escape(rollout["version"])
    fragment, back_label = ('publishing-project-' + track["group"], 'Back to project') if details["changed"] else (
        'publishing-track-' + track["id"], 'Back to release track')
    header = ('<header class="dashboard-header"><div><p class="eyebrow">' + _escape(rollout["group_title"]) +
              '</p><h1>' + heading + '</h1></div><a class="refresh-link" href="/publishing#' + fragment + '">' + back_label + '</a></header>')
    url = STATUS_PATH + "?" + urlencode({"id": rollout["id"]})
    content = '<div class="publishing publishing-rollout">'
    if error:
        content += '<p class="status failed" role="alert">' + _escape(error) + '</p>'
    content += (f'<div data-rollout-status="{_escape(url)}">' + render_status(state, details, secure=secure) +
                '<p data-rollout-status-error role="status"></p>'
                f'<p><a href="{rollout_href(rollout["id"])}">Refresh rollout</a></p></div></div>')
    return render_document(title=track["name"] + " rollout", style=page_style + _STYLE + _STYLE_ROLLOUTS,
                           header=header, content=content, navigation=state.navigation("publishing"), footer="")
