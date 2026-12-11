"""Project organization and release rollout views."""

from __future__ import annotations

from urllib.parse import urlencode

from common.service_tools.web_panel_publishing import (
    _STYLE, _destination, _disclose, _escape, _fact, _fieldset, _hidden, _input,
    _publishing_form, _select, _source_fact,
)
from common.service_tools.web_panel_templates import render_document
from lib.publishing_rollouts import (
    ACTIVE, MAX_ITCH_CHANNELS, SUCCESS, RolloutError, can_reprepare, destination_matches_repository, ready_to_approve,
    review_token, rollout_source, rollout_sources, steam_ready,
)
from lib.publishing_store import digest


PATH = "/publishing/rollout"
STATUS_PATH = "/publishing/rollout-status"

_STYLE_ROLLOUTS = """
.publishing-track { display:grid; grid-template-columns:minmax(0,1fr); gap:4px; padding:12px 0; border-top:1px solid var(--line); }
.publishing-track h4,.publishing-track p { margin:0; }
.publishing-track > .publishing-form { margin:6px 0; }
.publishing-track > .publishing-form > label { flex:0 1 22rem; }
.publishing-track-targets { display:flex; flex-wrap:wrap; gap:4px 20px; margin:6px 0; padding-left:20px; overflow-wrap:anywhere; }
.publishing-track-choices { grid-column:1/-1; }
.publishing-track-choices > div { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,270px),1fr)); gap:4px 12px; }
.publishing-track-choices label { overflow-wrap:anywhere; }
.publishing-project-card { overflow-wrap:anywhere; }
.publishing-project-card[hidden] { display:none; }
.publishing-project-search { max-width:30rem; align-items:start; }
.publishing-project-search[hidden] { display:none; }
.publishing-project-search p { flex-basis:100%; margin:0; }
.publishing-track-targets small { display:block; color:var(--muted); }
.publishing-track-targets li { max-width:100%; }
.publishing-track .publishing-links { margin-bottom:6px; }
.publishing a.publishing-import-link { display:inline-flex; align-items:center; padding:10px 14px; border-radius:9px;
  background:var(--accent); color:var(--panel); font-weight:750; text-decoration:none; }
.publishing-import-link:hover { text-decoration:underline; }
.publishing-rollout-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,280px),1fr)); gap:12px; }
.publishing-rollout-grid .publishing-card { margin:0; min-width:0; overflow-wrap:anywhere; }
.publishing-rollout-grid h3 { margin-top:0; }
.publishing-rollout .publishing-facts dd { overflow-wrap:anywhere; min-width:0; }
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


def render_projects(organization: tuple[list, list, list], projects: dict, destination_cards: dict[str, str],
                    form, tools, *, secure: bool) -> str:
    from common.service_tools.web_panel_publishing_github import PATH as GITHUB_IMPORT, project_href

    groups, tracks, recent = organization
    owners = {key: track["group"] for track in tracks for key in track["destinations"]}
    used_itch = {key for key in owners if key in projects and projects[key]["provider"] == "butler"}
    content = ""
    if secure:
        if "gh" in tools:
            content += f'<p><a class="publishing-button publishing-import-link" href="{GITHUB_IMPORT}">Import from GitHub</a></p>'
        content += _disclose("Create a publishing project", form(
            "group-save", _input("title", "Project name"), "Create project", style="primary"), opened=not groups and "gh" not in tools)
    if len(groups) > 1:
        content += ('<div class="publishing-form publishing-project-search" data-publishing-project-search hidden>'
                    '<label>Search projects<input type="search" autocomplete="off" placeholder="Name, repository, or destination"></label>'
                    '<p class="publishing-muted" role="status"></p></div>')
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
                    f'<h3 id="{anchor}-title">{_escape(group["title"])}</h3>')
        if group_repository:
            content += (f'<p><a href="https://github.com/{_escape(group_repository)}" target="_blank" rel="noopener noreferrer">'
                        f'{_escape(group_repository)} (new tab)</a>{" · Private" if group.get("github_private") else ""}</p>')
        if not own_tracks:
            content += ('<p class="empty">Add a storefront destination to start a release track.</p>' if group_repository
                        else '<p class="empty">Add a track and link its storefront destinations.</p>')
        for track in own_tracks:
            track_id = track["id"]
            content += (f'<section class="publishing-track" id="publishing-track-{track_id}" '
                        f'aria-labelledby="publishing-track-{track_id}-title">'
                        f'<h4 id="publishing-track-{track_id}-title">{_escape(track["name"])}</h4>')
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
                elif not mode and secure and item["provider"] in tools:
                    source = f'<small><a href="#destination-settings-{_escape(item["id"])}">Configure build source</a></small>'
                targets.append(f'<li><a href="#project-{_escape(item["id"])}">{_escape(label)}</a>{source}</li>')
            content += '<ul class="publishing-track-targets">' + "".join(targets) + '</ul>'
            if secure and len(members) == len(track["destinations"]) and all(item["provider"] in tools for item in members):
                try:
                    sources = rollout_sources(members, group_repository)
                except RolloutError as exc:
                    content += '<p class="status">' + _escape(str(exc)) + '</p>'
                else:
                    repository = next((item["github_repository"] for item in members if sources[item["id"]] == "github"), "")
                    if repository:
                        content += ('<p><a href="https://github.com/' + _escape(repository) + '/releases" target="_blank"'
                                    ' rel="noopener noreferrer">Find a tag in GitHub releases (new tab)</a></p>')
                    field = _input("version", "GitHub release tag" if repository else "Build version",
                                   hint="Use the same version for all destinations in this track.")
                    content += form("rollout-start", _hidden("track", track["id"]) + _hidden("revision", digest(track)) + field,
                                    "Prepare rollout", style="primary")
            if latest := next((item for item in recent if item["track"] == track["id"]), None):
                content += f'<p><a href="{rollout_href(latest["id"])}">Open recent rollout · {_escape(latest["version"])}</a></p>'
            if secure:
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
        if secure:
            if group_repository:
                content += '<p class="publishing-links">' + "".join(
                    f'<a href="{_escape(project_href(group_id, service))}">Add {label} destination</a>'
                    for service, label in (("butler", "itch.io"), ("steamcmd", "Steam")) if service in tools
                ) + '</p>'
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


def _member_card(item: dict, details: dict, form) -> str:
    request, artifact, run = (item[key] for key in ("request", "artifact", "run"))
    member = item["member"]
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
        if not steam and run["state"] in SUCCESS:
            observation = run.get("itch_observation", {}).get("result")
            if observation == "current":
                label = "Current at last itch.io check"
            elif observation == "failed":
                label = "itch.io processing failed"
            elif run.get("itch_check", {}).get("state") in ACTIVE:
                label = "Checking itch.io processing"
            else:
                label = "Upload recorded · verify channel on itch.io"
        content += f'<p><strong>{label}</strong> · <a href="{_run_href(run["id"])}">View upload</a></p>'
        if run.get("receipt"):
            content += '<p>BuildID <code>' + _escape(run["receipt"]) + '</code></p>'
            if steam and run["build_id"] != details["rollout"]["version"]:
                content += '<p>Identical files from ' + _escape(run["build_id"]) + ' · existing Steam upload</p>'
    elif request and request["state"] in ACTIVE:
        content += '<p><strong>' + ("Preparing build" if request["state"] == "running" else "Preparation queued") + '</strong></p>'
    elif item["same_build"] and not item["block"]:
        content += '<p><strong>Ready for review</strong></p>'
    elif artifact and not item["same_build"]:
        content += '<p class="status failed">Found version ' + _escape(artifact["build_id"]) + '. Make the intended build available, then prepare again.</p>'
    elif not artifact:
        content += '<p class="status failed">' + _escape((request or {}).get("message") or "This destination needs a prepared build.") + '</p>'
    if item["block"]:
        content += '<p class="status failed">' + _escape(item["block"]) + '</p>'
    if artifact:
        build_url = "/publishing?" + urlencode({"build": artifact["id"]}) + "#build-" + artifact["id"]
        content += ('<dl class="publishing-facts">' + _fact("Source", _source_fact(artifact.get("source"))) +
                    _fact("Build checksum", '<code>' + _escape(artifact["digest"]) + '</code>') + '</dl>'
                    '<p><a href="' + _escape(build_url) + '" target="_blank" rel="noopener">Inspect prepared build (new tab)</a></p>')
    if can_reprepare(details, item):
        content += form("rollout-retry", _hidden("rollout", details["rollout"]["id"]) +
                        _hidden("destination", member["project"]), "Prepare destination again")
    return content + '</article>'


def render_status(state, details: dict, *, secure: bool) -> str:
    rollout = details["rollout"]
    track = rollout["track"]
    form = _publishing_form(state, secure)
    content = f'<div data-rollout-content data-active="{str(details["active"]).lower()}">'
    if details["changed"]:
        content += '<p class="status failed">Track or destination settings changed. Return to the project to prepare a new rollout.</p>'
    if details["commit_mismatch"]:
        content += '<p class="status failed">The GitHub tag resolved to different commits. Check the release and prepare a new tag.</p>'
    content += '<div class="publishing-rollout-grid">' + "".join(_member_card(item, details, form) for item in details["members"]) + '</div>'
    if rollout.get("approved_by"):
        content += '<p>Uploads approved by ' + _escape(rollout["approved_by"]) + '.</p>'
    if ready_to_approve(details) and secure:
        handoff = " Any Steam branch change happens in Steamworks after upload." if track["steam"] else ""
        content += ('<section class="publishing-approval"><h2>Approve rollout</h2>'
                    '<p>Queue uploads for the selected destinations.' + handoff + '</p>' +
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
        elif steam_ready(details) and (build_id := steam["run"].get("receipt")):
            branch = ("the default branch" if track["branch"] == "default" else
                      'beta branch <code>' + _escape(track["branch"]) + '</code>')
            if any(item["member"]["provider"] == "butler" and
                   item["run"].get("itch_observation", {}).get("result") != "current" for item in details["members"]):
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
    header = ('<header class="dashboard-header"><div><p class="eyebrow">' + _escape(rollout["group_title"]) +
              '</p><h1>' + heading + '</h1></div><a class="refresh-link" href="/publishing#publishing-project-' +
              track["group"] + '">Back to project</a></header>')
    url = STATUS_PATH + "?" + urlencode({"id": rollout["id"]})
    content = '<div class="publishing publishing-rollout">'
    if error:
        content += '<p class="status failed" role="alert">' + _escape(error) + '</p>'
    content += (f'<div data-rollout-status="{_escape(url)}">' + render_status(state, details, secure=secure) +
                '<p data-rollout-status-error role="status"></p>'
                f'<p><a href="{rollout_href(rollout["id"])}">Refresh rollout</a></p></div></div>')
    return render_document(title=track["name"] + " rollout", style=page_style + _STYLE + _STYLE_ROLLOUTS,
                           header=header, content=content, navigation=state.navigation("publishing"), footer="")
