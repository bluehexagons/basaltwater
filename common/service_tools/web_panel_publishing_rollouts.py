"""Project organization and release rollout views."""

from __future__ import annotations

from collections import Counter
from urllib.parse import quote, urlencode

from common.service_tools.web_panel_publishing_browser_play import setup_card
from common.service_tools.web_panel_publishing_branches import (
    automatic_switch, key_notice, policy_label, previous_field, previous_instructions, previous_recorded, version_fields,
)
from common.service_tools.web_panel_publishing_components import (
    _PROVIDERS, _catalog, _checkbox, _destination, _disclose, _escape, _fact, _fieldset, _hidden, _input, _journey, _link,
    _panel, _publishing_form, _screen_intro, _select, _source_fact, _status, _web_build_check,
)
from common.service_tools.web_panel_publishing_dashboard import (
    _action, next_action, notifications, project_history, release_checks, stage_cards, summary,
)
from common.service_tools.web_panel_publishing_layout import render_screen
from common.service_tools.web_panel_publishing_navigation import record_href
from common.service_tools.web_panel_publishing_releases import archive_size_label, github_release_error
from lib.publishing import destination_revision
from lib.publishing_branches import previous_branch
from lib.publishing_browser_play import browser_setups
from lib.publishing_github import BROWSE_ASSETS_PER_RELEASE, ReleaseImportError, expand_asset_pattern, published_release_archives
from lib.publishing_itch_first import itch_first_options, itch_first_revision
from lib.publishing_itch import failed_check, rollout_channel_status, status_build_id
from lib.publishing_platforms import suggest_itch_archive
from lib.publishing_release_workflow import STAGES, _stage, testing_defaults, testing_revision, workspace_route_available
from lib.publishing_rollouts import (
    ACTIVE, EDITIONS, MAX_ITCH_CHANNELS, SUCCESS, UNCERTAIN, RolloutError, can_reprepare, destination_matches_group,
    find_track_rollouts, next_release_tracks, ready_uploads, review_token, rollout_archive_fields, rollout_source, rollout_sources,
    pending_previous_branch, pending_steam_branches, steam_member, steam_ready, switchable_branches, track_release_context,
)
from lib.publishing_steam import api_key_saved
from lib.publishing_store import digest
from lib.release_management import validate_release_tag


PATH = "/publishing/rollout"
STATUS_PATH = "/publishing/rollout-status"
RELEASES_ACTION = "/actions/publishing/browse-track-releases"

_STYLE_ROLLOUTS = """
.publishing-project-toolbar, .publishing-add-project {
  display:flex; align-items:end; flex-wrap:wrap; gap:8px 12px; margin-bottom:14px;
}
.publishing-project-toolbar { justify-content:space-between; }
.publishing-add-options { margin-inline-start:auto; max-width:100%; }
.publishing-add-options summary {
  color:var(--accent); background:var(--panel); border:1px solid var(--accent); border-radius:var(--control-radius);
  padding:10px 14px; min-height:44px; font-weight:650; font-size:.92rem; cursor:pointer;
}
.publishing-add-options[open] { flex-basis:100%; }
.publishing-add-options[open] summary { width:fit-content; }
.publishing-add-options[open] .publishing-add-project { margin-top:12px; }
.publishing-add-project { margin:0; align-items:center; }
.publishing-add-project .publishing-links { font-size:.875rem; }
.publishing-add-project .publishing-links a { min-height:44px; }
.publishing-first-release .publishing-journey { margin-top:18px; }
.publishing-first-release .publishing-add-project { margin-top:14px; }
.publishing-project-index {
  border-radius:12px; background:var(--panel); border:1px solid var(--divider); box-shadow:var(--shadow);
}
.publishing-project-index article:last-child { border:0; }
.publishing-project-index:not(:has(article:not([hidden]))) { display:none; }
.publishing-project-index .publishing-list-row { padding-inline:var(--publishing-padding); }
.publishing-project-index .publishing-list-row > .publishing-links { font-size:.9rem; align-self:center; }
.publishing-project-index .publishing-list-row .publishing-links:empty { display:none; }
.publishing-project-index .publishing-list-row .publishing-links:has(.publishing-status) { gap:4px 8px; }
.publishing-project-index h2 { display:flex; align-items:baseline; flex-wrap:wrap; column-gap:12px; }
.publishing-project-index h2 .publishing-status { margin:0; letter-spacing:normal; }
.publishing-project-index h2 a { color:var(--text); }
.publishing-project-index h2 a::after { color:var(--accent); }
.publishing-project-index .publishing-list-row:hover { background:color-mix(in srgb,var(--accent-soft) 24%,var(--panel)); }
.publishing-project-index + .publishing-section > h2 { margin-top:26px; font-size:1.12rem; }
.publishing-project-index + .publishing-disclosure { margin-top:16px; }
.publishing-track-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,23rem),1fr)); gap:12px;
  margin-block:14px; }
.publishing-track { display:grid; align-content:start; min-width:0; padding:14px; gap:10px;
  border:1px solid var(--line); border-radius:9px; background:var(--bg); }
.publishing-track:target { outline:2px solid var(--accent); outline-offset:2px; }
.publishing-track-header { display:flex; align-items:baseline; justify-content:space-between; flex-wrap:wrap; gap:4px 12px; }
.publishing-track-header h2 { font-size:1.12rem; margin:0; }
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
.publishing-list-row[hidden] { display:none; }
.publishing-list-row { border-color:var(--divider); background:var(--panel); gap:12px 22px; }
.publishing-list-row > div { min-width:0; flex:1 1 18rem; }
.publishing-list-row > .publishing-links { flex:0 1 auto; }
.publishing-list-row .publishing-form { margin:0; }
.publishing-list-row p, .publishing-breadcrumb { overflow-wrap:anywhere; }
.publishing-list-row p { font-size:.9rem; }
.publishing-list-row .publishing-status { display:inline-block; margin-top:6px; }
.publishing-list-row:focus-within { background:var(--accent-soft); }
.publishing-list-row:first-of-type { border-radius:10px 10px 0 0; }
.publishing-list-row:last-of-type { border-radius:0 0 10px 10px; }
.publishing-list-row:only-of-type { border-radius:10px; }
.publishing-list-row[data-publishing-project] { padding-block:12px 18px; gap:4px 18px; }
.publishing-list-row[data-publishing-project] :is(h2,h3) a {
  display:inline-flex; align-items:center; gap:10px; max-width:100%; min-height:44px; text-decoration:none;
}
.publishing-list-row[data-publishing-project] :is(h2,h3) a::after {
  content:""; width:7px; height:7px; flex:none; transform:rotate(45deg);
  border:solid currentColor; border-width:2px 2px 0 0;
}
.publishing-list-row[data-publishing-project] :is(h2,h3) a:hover { text-decoration:underline; }
.publishing-list-row[data-publishing-project] p { margin-top:0; }
.publishing-list-row[data-publishing-project] > .publishing-links:empty { display:none; }
.publishing-release-actions { display:flex; flex-wrap:wrap; gap:8px 14px; align-items:center; }
.publishing-release-actions > div:first-child { flex:1 1 15rem; }
.publishing-release-actions h2 { margin:0; font-size:1.12rem; }
.publishing-release-actions p { margin:4px 0 0; }
.publishing-release-actions .publishing-form { margin:0; }
.publishing-project-toolbar a:not(.publishing-button) { display:inline-flex; align-items:center; min-height:44px; }
.publishing-project-toolbar .publishing-project-search { flex:1 1 14rem; max-width:23rem; margin:0; }
.publishing-project-search button { width:auto; }
.publishing-project-search[hidden] { display:none; }
.publishing-project-search p { flex-basis:100%; margin:0; }
.publishing-project-search p:empty { display:none; }
@media(max-width:35rem) {
  .publishing-project-toolbar { align-items:stretch; gap:12px; }
  .publishing-add-project { gap:8px; width:100%; }
  .publishing-add-project > .publishing-button {
    flex:1 1 auto; justify-content:center; text-align:center; font-size:.875rem; padding-inline:6px;
  }
  .publishing-add-project > .publishing-links { flex:1 1 100%; gap:0 12px; font-size:.84rem; }
  .publishing-project-toolbar .publishing-project-search { flex-basis:100%; }
  .publishing-add-options { margin-inline-start:0; }
  .publishing-project-index .publishing-list-row > div:first-child { flex-basis:100%; }
  .publishing-project-index .publishing-list-row { padding-block:8px; }
}
.publishing-track-targets li { max-width:100%; }
.publishing-track .publishing-links { gap:0 12px; }
.publishing-track .publishing-links a { display:inline-flex; align-items:center; min-height:44px; }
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


def _track_fields(group: dict, track: dict, projects: dict, owners: dict[str, str], used_itch: set[str], tools, draft: dict) -> str:
    available = [item for item in projects.values() if not item.get("archived")
                 and owners.get(item["id"], group["id"]) == group["id"]
                 and (destination_matches_group(item, group) or item["id"] in track.get("destinations", ()))
                 and (item["provider"] in tools or item["id"] in track.get("destinations", ()))]
    steam = sorted(((item["id"], _destination(item)) for item in available if item["provider"] == "steamcmd"), key=lambda row: row[1])
    itch = sorted((item for item in available if item["provider"] == "butler" and (
        item["id"] not in used_itch or item["id"] in track.get("destinations", ()))), key=lambda item: item["target"])
    fields = _hidden("group", group["id"])
    if track:
        fields += _hidden("track", track["id"]) + _hidden("revision", digest(track))
    # Only carry edits across a retry of the same revision. Available choices
    # and hidden identifiers always come from the current saved configuration.
    if ("name" in draft and draft.get("group") == group["id"] and draft.get("track") == track.get("id")
            and (not track or draft.get("revision") == digest(track))):
        track = {**draft, "destinations": draft.get("itch", "").split()}
    fields += _input("name", "Track name", track.get("name", ""), hint="For example, Default or Testing.")
    fields += _select("edition", "Edition", list(EDITIONS.items()), selected=track.get("edition", "full"))
    if steam:
        fields += _fieldset("Steam", _select("steam", "Steam destination", steam, optional=True, selected=track.get("steam", ""),
                                             empty_label="No Steam destination") +
                            _input("branch", "Steam branch", track.get("branch", ""), required=False,
                                   hint="Enter default or the exact beta branch name. With a saved API key, the panel sets beta branches live after each upload.") +
                            (previous_field(track) + version_fields(track) if not track.get("branch") or track["branch"] == "default" or track.get("version_branch") else ""))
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
    if (track.get("edition", "full") == "full" and len(members) == 1 and members[0]["provider"] == "butler"
            and members[0].get("github_repository") and not members[0].get("github_asset")):
        return form("browse-releases", _hidden("project", members[0]["id"]) + _hidden("track", track["id"]),
                    "Choose GitHub release", style="primary")
    try:
        sources = rollout_sources(members, repository, choose_archives=True)
    except RolloutError as exc:
        return '<p class="status">' + _escape(str(exc)) + '</p>'
    fields = _hidden("track", track["id"])
    preparation = fields + _hidden("revision", digest(track))
    if "github" in sources.values():
        content = form("browse-track-releases", fields, "Choose GitHub release", style="primary")
    else:
        field = _input("version", "Build version", hint="Same version across all destinations." if len(members) > 1 else "")
        content = form("rollout-start", preparation + field, "Prepare rollout", style="primary")
    return '<div class="publishing-track-prepare">' + content + '</div>'


def _release_coverage(github: list[dict], tag: str, archives: dict, *, edition: str, pick: bool,
                      submitted: dict[str, str]) -> tuple[str, str, bool, bool]:
    entries = ""
    fields = ""
    ready = True
    choices_needed = False
    for item in github:
        steam = item["provider"] == "steamcmd"
        target = "Steam App " + item["target"] if steam else "itch.io · " + item["target"]
        mappings = rollout_archive_fields(item)
        names = {depot: expand_asset_pattern(pattern, tag) for depot, pattern in mappings.values()}
        asset_ids = Counter(archives[name]["asset_id"] for name in names.values() if name in archives)
        needs_choice = any(name not in archives for name in names.values()) or any(count > 1 for count in asset_ids.values())
        choices_needed |= needs_choice
        if len({archive["asset_id"] for archive in archives.values()}) < len(mappings):
            ready = False
            entries += _fact(target, f"Needs {len(mappings)} distinct build archives.")
        options = {name: digest({**archive, "repository": item["github_repository"]}) + "|" + name
                   for name, archive in archives.items()} if needs_choice and pick and ready else {}
        for field, (depot, _) in mappings.items():
            label = target + (" · depot " + depot if depot else "")
            name = names[depot]
            if options:
                if field in submitted:
                    selected = next((key for key, value in options.items() if value == submitted[field]), "")
                elif name in archives and asset_ids[archives[name]["asset_id"]] == 1:
                    selected = name
                elif not steam:
                    selected = suggest_itch_archive(item["target"], list(archives), edition=edition)
                else:
                    selected = ""
                choices = [(options[key], key + " · " + archive_size_label(archives[key]["size"]))
                           for key in sorted(options, key=str.casefold)]
                fields += _select(field, label, [("", "Choose an archive"), *choices], selected=options.get(selected, ""))
            if not name:
                continue
            detail = '<code>' + _escape(name) + '</code>'
            if name not in archives:
                detail += ' · Archive unavailable'
            elif asset_ids[archives[name]["asset_id"]] > 1:
                detail += ' · Depot archives must be distinct'
            entries += _fact(label, detail)
    return ('<dl class="publishing-facts">' + entries + '</dl>' if entries else ""), fields, ready, choices_needed


def _release_cards(manager, context: dict, repository: str, releases_url: str, tag: str, preparation: str, form, *,
                   submitted: dict[str, str], remember: bool, recheck: bool) -> str:
    github = context["github"]
    manual = any(not rollout_source(item) for item in github)
    private = bool(context["group"].get("github_private") or any(item.get("github_private") for item in github))
    resume = {}
    if tag:
        try:
            validate_release_tag(tag)
        except ValueError:
            return '<p class="status failed" role="alert">Enter the GitHub release tag, for example v1.2.3.</p>'
        resume = find_track_rollouts(manager, context, [tag])
        if tag in resume and not manual and not submitted and not recheck:
            return ('<section class="publishing-card"><h2>' + _escape(tag) + '</h2>' +
                    _resume_rollout(resume[tag], tag) + '</section>')
    try:
        releases = list(published_release_archives(manager.home, repository, tag=tag, private=private))
    except ReleaseImportError as exc:
        retry = form("browse-track-releases", _hidden("track", context["track"]["id"]) +
                     (_hidden("tag", tag) if tag else "") + (_hidden("recheck", "yes") if recheck else ""),
                     "Try again", style="primary")
        return (_resume_rollout(resume[tag], tag) if tag in resume else "") + github_release_error(exc, retry)
    except (OSError, RuntimeError, ValueError):
        return ('<p class="status failed" role="alert">Could not read GitHub releases. Check the repository, '
                'the VM’s connection, and its saved GitHub sign-in.</p>')
    if not releases:
        return '<p class="empty">No published releases found. Publish a release on GitHub, then check again.</p>'
    if not tag:
        prefer_prereleases = all(item.get("github_prerelease") for item in github)
        releases.sort(key=lambda release: release[1] != prefer_prereleases)
        resume = find_track_rollouts(manager, context, [release[0] for release in releases])
    content = ""
    inline = not tag
    for release_tag, prerelease, archives in releases:
        pick = bool(tag) or inline and release_tag not in resume and len(archives) <= BROWSE_ASSETS_PER_RELEASE
        coverage, selections, ready, choices_needed = _release_coverage(
            github, release_tag, archives, edition=context["track"].get("edition", "full"), pick=pick, submitted=submitted)
        url = releases_url + "/tag/" + quote(release_tag, safe="")
        release_type = "Prerelease" if prerelease else "Stable release"
        archive_status = (_status("Choose archives", "neutral") if choices_needed else
                          _status("Archives available", "success")) if ready else _status("Check archives", "attention")
        content += ('<section class="publishing-card"><div class="publishing-heading"><h2><a href="' + _escape(url) +
                    '" target="_blank" rel="noopener noreferrer">' + _escape(release_tag) + '</a></h2><p>' +
                    _escape(release_type) + ' · ' + archive_status + '</p></div>' + coverage)
        if release_tag in resume:
            content += _resume_rollout(resume[release_tag], release_tag)
        if ready and choices_needed and not selections:
            content += form("browse-track-releases", _hidden("track", context["track"]["id"]) + _hidden("tag", release_tag) +
                            (_hidden("recheck", "yes") if release_tag in resume else ""),
                            ("Change archive choices for " if release_tag in resume else "Choose archives for ") + release_tag,
                            style="secondary" if release_tag in resume else "primary")
        elif ready and (choices_needed or release_tag not in resume):
            fields = (_fieldset("Archives for this release", selections) +
                      _checkbox("remember", "Remember these archive mappings for future releases", checked=remember)) if selections else ""
            content += form("rollout-start", preparation + _hidden("version", release_tag) + fields,
                            "Prepare " + release_tag, style="secondary" if release_tag in resume else "primary")
            inline = False
        content += '</section>'
    return content


def _resume_rollout(rollout_id: str, tag: str) -> str:
    return ('<p><a class="publishing-button publishing-import-link" href="' + _escape(rollout_href(rollout_id)) +
            '">Open rollout for ' + _escape(tag) + '</a></p>')


def render_track_releases(state, page_style: str, track_id: str, *, tag: str = "", error: str = "",
                          retry_version: str | None = None, submitted: dict[str, str] | None = None, remember: bool = False,
                          recheck: bool = False) -> str:
    context = track_release_context(state.publishing, track_id, state.features().tools)
    track, group, github = (context[key] for key in ("track", "group", "github"))
    repository = github[0]["github_repository"] if github else ""
    tracked = _hidden("track", track["id"])
    preparation = tracked + _hidden("revision", digest(track))
    form = _publishing_form(state, True)
    content = _screen_intro(_link("Back to release track", "project", track=track["id"], anchor="publishing-track-" + track["id"]),
                            "", [])
    content += ('<div class="publishing-track-releases"><p><strong>' + _escape(group["title"]) + '</strong> · ' +
               _escape(track["name"]))
    if track.get("edition") == "demo":
        content += ' · Demo'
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
                    _escape(repository) + ' (new tab)</a>. You can check the files before uploading.</p>')
        if any(not rollout_source(item) for item in github):
            from common.service_tools.web_panel_publishing_github import plan_href

            content += ('<p>Check the suggested archives and fill in any remaining choices. You can remember the mappings '
                        'when you prepare a release')
            if group.get("github_repository"):
                content += f' or <a href="{_escape(plan_href(group["id"]))}">import a repository publishing plan</a>'
            content += '.</p>'
        if context["completed"]:
            content += '<p>Local and shared builds must match this tag. The VM checks their versions during preparation.</p>'
        lookup = form("browse-track-releases", tracked + _input("tag", "GitHub release tag", tag[:128], hint="For example, v1.2.3."),
                      "Check release archives")
        if not error or submitted is not None:
            pinned_preparation = preparation + _hidden("source_revision", context["source_revision"])
            content += _release_cards(state.publishing, context, repository, releases_url, tag, pinned_preparation, form,
                                      submitted=submitted or {}, remember=remember, recheck=recheck)
        content += form("browse-track-releases", tracked, "Show recent releases" if tag or error else "Refresh releases")
        content += _panel("Find a release by tag", lookup)
    if error and retry_version is not None:
        field = _input("version", "GitHub release tag" if repository else "Build version", retry_version[:160])
        retry = form("rollout-start", preparation + field, "Prepare rollout", style="primary")
        content += _disclose("Enter a tag manually", retry, opened=True) if repository else retry
    content += '</div>'
    title = "Choose a GitHub release" if repository else "Prepare rollout"
    return render_screen(state, page_style + _STYLE_ROLLOUTS, title, "project", content,
                              steam="steamcmd" in state.features().tools)


def testing_setup(group: dict, tracks: list[dict], projects: dict, form, *, draft: dict | None = None,
                  tag: str = "", scope: str = "all") -> str:
    """Offer the same setup beside Default and in the release picker."""
    draft = draft or {}
    retry = draft.get("action") == "track-testing"
    if retry:
        tag, scope = draft.get("tag", ""), draft.get("scope", "all")
    defaults = testing_defaults(tracks, scope)
    if not defaults or group.get("archived"):
        return ""
    revision = testing_revision(group, defaults, projects)
    fields = _hidden("group", group["id"]) + _hidden("revision", revision)
    if tag:
        fields += _hidden("tag", tag) + _hidden("scope", scope)
    if draft.get("revision") != revision:
        draft = {}
    options = draft.get("choices", [])
    choice = draft.get("lookup") if options else None
    lookups = ""
    has_itch = False
    for edition, track in defaults.items():
        inputs = ""
        channels = sorted(projects[key]["target"] for key in track["destinations"] if key != track["steam"])
        if channels:
            has_itch = True
            inputs += _input("itch_" + edition, "Restricted itch.io page", draft.get("itch_" + edition, ""),
                             suggestions="testing-choices" if choice == "itch" else "",
                             hint="Enter a separate URL or owner/game. Copy channels from " + ", ".join(channels) + ".")
        if track["steam"]:
            steam = projects[track["steam"]]
            inputs += _input("beta_" + edition, "Steam beta branch", draft.get("beta_" + edition, ""),
                             suggestions="testing-choices" if choice == "beta_" + edition else "",
                             hint="Use the exact beta name from Steamworks for App " + _destination(steam) + ".")
            lookups += (f'<button class="publishing-button secondary" name="lookup" value="beta_{edition}" formnovalidate>'
                        f'Find {EDITIONS[edition].lower()} branches</button>')
        fields += _fieldset(EDITIONS[edition], inputs)
    label = "Add Testing track" if len(defaults) == 1 else "Add Testing tracks"
    submit = "Create Testing track" if len(defaults) == 1 else "Create Testing tracks"
    intro = "<p>Use Default’s builds for a playtest. Creating a track leaves Default unchanged and uploads nothing.</p>"
    if has_itch:
        intro += "<p>Set the playtest page to <strong>Restricted</strong> on itch.io before uploading.</p>"
        lookups += '<button class="publishing-button secondary" name="lookup" value="itch" formnovalidate>Find my itch.io projects</button>'
    if options:
        fields += _catalog("testing-choices", options)
        intro += ('<p role="status">Choose a project in the itch.io field.</p>' if choice == "itch" else
                  '<p role="status">Available betas · ' + _escape(", ".join(name for name, _ in options)) + '</p>')
    fields = '<button type="submit" hidden></button>' + fields + '<div class="publishing-links">' + lookups + '</div>'
    return _disclose(label, intro + form("track-testing", fields, submit, style="primary"), opened=retry)


def itch_setup(group: dict, tracks: list[dict], projects: dict, form, *, tag: str = "", scope: str = "all", opened: bool = False) -> str:
    """Offer to publish saved itch.io channels as their own step. `tracks` covers every project."""
    options = itch_first_options(group, tracks, projects, scope)
    if not options:
        return ""
    fields = _hidden("group", group["id"]) + _hidden("revision", itch_first_revision(group, options))
    if tag:
        fields += _hidden("tag", tag) + _hidden("scope", scope)
    moves = False
    for edition, item in options.items():
        if item["track"]:
            moves = moves or bool(item["track"]["steam"])
            content = '<ul>' + "".join('<li>' + _escape(project["target"]) + '</li>' for project in item["channels"]) + '</ul>'
        else:
            content = "".join(
                f'<label class="publishing-checkbox"><input type="checkbox" name="itch" value="{_escape(project["id"])}" checked>'
                f'<span>{_escape(project["target"])}</span></label>' for project in item["channels"])
        fields += _fieldset(EDITIONS[edition], content)
    intro = ('<p>itch.io gets its own step in each release. You can run it before or after Steam, with the same files. '
             'Saving this uploads nothing.</p>')
    if moves:
        intro += ('<p>These channels leave Default, which keeps its Steam settings. '
                  'Start a release you already began again to use the new step.</p>')
    return _disclose("Give itch.io its own step", intro + form("track-itch", fields, "Add the itch.io step", style="primary"), opened=opened)


def _track_order(track: dict) -> tuple[bool, int, str]:
    name = track["name"].casefold()
    return track.get("edition") == "demo", list(STAGES).index(_stage(track)) if _stage(track) else len(STAGES), name


def render_projects(organization: tuple[list, list, list, dict], projects: dict, progress: dict[str, str],
                    form, tools, *, secure: bool, view: str, group_id: str = "", track_id: str = "",
                    draft: dict | None = None, summaries: dict | None = None,
                    removal: dict | None = None) -> tuple[str, str]:
    from common.service_tools.web_panel_publishing_github import PATH as GITHUB_IMPORT, plan_href
    from common.service_tools.web_panel_publishing_workflow import href as release_href

    summaries = summaries or {}
    groups, tracks, _, latest_by_track = organization
    draft = draft or {}
    owners = {key: track["group"] for track in tracks for key in track["destinations"]}
    if view == "projects":
        return "Projects", _project_index(groups, tracks, projects, owners, tools, form, summaries, progress, secure=secure)
    if view == "new-project":
        content = _link("Projects", "projects") + _panel(
            "Project details", form("group-save", _input("title", "Project name", draft.get("title", ""),
                                                        hint="Use up to 100 characters."), "Create project", style="primary"))
        return "Create project", content

    selected_track = next((track for track in tracks if track["id"] == track_id), None)
    group_id = selected_track["group"] if selected_track else group_id
    group = next((item for item in groups if item["id"] == group_id), None)
    if not group or (track_id and not selected_track):
        return "Project unavailable", '<p>This project or track is no longer available. ' + _link("Open projects", "projects") + '</p>'

    title, repository = group["title"], group.get("github_repository", "")
    own_tracks = sorted((track for track in tracks if track["group"] == group_id), key=_track_order)
    identity = _hidden("group", group_id) + _hidden("revision", digest(group))
    archived = group.get("archived")
    restore = form("group-restore", identity, "Restore project") if secure and archived else ""
    git = group.get("git_source", "")
    testing = ""
    if secure and view != "track-settings":
        testing = itch_setup(group, tracks, projects, form, opened=draft.get("action") == "track-itch") + testing_setup(
            group, own_tracks, projects, form, draft=draft)
    if view == "project":
        info = summaries.get(group_id, {})
        pending = next_action(info) if secure else None
        actions = []
        primary = ""
        if secure:
            if group.get("github_private") and "gh" in tools and not archived:
                actions.append(_link("Build runners", "runners", group=group_id))
            actions.append(_link("Project settings", "project-settings", group=group_id))
            style = "secondary" if pending else "primary"
            if git and workspace_route_available(own_tracks):
                primary = f'<a class="publishing-button {style}" href="{_escape(release_href(group_id))}">Choose completed build</a>'
            if repository:
                if workspace_route_available(own_tracks):
                    primary = f'<a class="publishing-button {style}" href="{_escape(release_href(group_id))}">Open GitHub releases</a>'
                elif not own_tracks:
                    primary = form("github-project", _hidden("group", group_id) + _hidden("step", "quick-open"),
                                   "Set up publishing", style="primary")
        content = _screen_intro(
            _link("Projects", "projects"),
            f'<a href="https://github.com/{_escape(repository)}">{_escape(repository)}</a>' if repository else _escape(git),
            actions,
        )
        if archived:
            content += _panel("Archived project", "<p>Hidden from the active project list. Schedules and uploads continue.</p>" + restore)
        notices = ""
        if secure and not archived and (repository or git):
            notices = notifications(group_id, own_tracks, info)
            if repository:
                notices += _disclose("Release notifications", release_checks(identity, info, form))
        if pending or primary:
            heading = "Release a completed build" if git else "Release from GitHub"
            hint = ""
            if pending:
                heading = pending["tag"] + " · " + pending["status"]
                stage = STAGES.get(pending["stage"], "")
                hint = " · ".join(dict.fromkeys(filter(None, (pending["label"], stage))))
            elif not own_tracks:
                hint = "Review the repository plan or match GitHub archives to storefronts. Setup does not upload builds."
            body = '<div class="publishing-release-actions"><div><h2>' + _escape(heading) + '</h2>'
            if hint:
                body += '<p class="publishing-muted">' + _escape(hint) + '</p>'
            body += '</div>' + (_action(group_id, pending, True) if pending else "") + primary + '</div>'
            content += '<section class="publishing-card">' + body + notices + testing + '</section>'
        else:
            content += notices + testing
        if not own_tracks:
            if not primary:
                links = []
                if secure:
                    if "gh" in tools and not (repository or git):
                        links.append(f'<a class="publishing-button primary" href="{GITHUB_IMPORT}?group={group_id}">Link a GitHub repository</a>')
                    if tools.intersection({"butler", "steamcmd"}):
                        links.append(_link("Add a standalone destination", "new-destination", style="secondary"))
                guidance = ('Use Project settings to group saved destinations into a release track.' if secure else
                            'This project has no release tracks yet.')
                content += _panel("No release tracks", '<p>' + guidance + '</p><div class="publishing-links">' + ''.join(links) + '</div>')
            return title, content
        cards = []
        for track in own_tracks:
            members = [projects[key] for key in track["destinations"] if key in projects]
            cards.append(_track_card(track, members, repository, progress, latest_by_track.get(track["id"]), form, tools, secure=secure))
        tracks_html = '<div class="publishing-track-grid">' + "".join(cards) + '</div>'
        if primary:
            tracks_html = _disclose("Manage release tracks and channels", tracks_html, opened=bool(selected_track))
        content += stage_cards(own_tracks, projects, info, secure=secure)
        if secure:
            content += project_history(group_id, info, featured=pending)
        return title, content + tracks_html

    back = _screen_intro(_link(title, "project", group=group_id), "", [])
    if not secure:
        return ("Track settings" if selected_track else "Project settings"), back
    used_itch = {key for key in owners if key in projects and projects[key]["provider"] == "butler"}
    if selected_track:
        edit = form("track-save", _track_fields(group, selected_track, projects, owners, used_itch, tools, draft),
                    "Save track", style="primary")
        links = _destination_setup_links(group_id, tools, track=selected_track) if repository else []
        channels = '<p class="publishing-links">' + "".join(links) + '</p>' if links else ""
        unlink = form("track-remove", _hidden("track", track_id) + _hidden("revision", digest(selected_track)),
                      "Unlink this track", style="danger")
        return selected_track["name"] + " settings", back + _panel("Track and channels", edit + channels) + _panel(
            "Unlink track", '<p>Its destinations and rollout history will remain available.</p>' + unlink)

    settings = form("group-save", _hidden("group", group_id) + _input("title", "Project name", draft.get("title", title)),
                    "Save name", style="primary")
    if repository:
        settings += f'<p>GitHub repository <strong>{_escape(repository)}</strong></p>'
        if not own_tracks:
            settings += form("github-project", _hidden("group", group_id) + _hidden("step", "quick-open"),
                             "Set up publishing")
        settings += f'<p><a href="{_escape(plan_href(group_id))}">Import repository publishing plan</a></p>'
        settings += '<p class="publishing-links">' + "".join(_destination_setup_links(group_id, tools)) + '</p>'
    elif git:
        settings += '<p>Git source · ' + _escape(git) + '</p>'
        if group.get("archive_root"):
            settings += '<p>Completed ZIPs · ' + _escape(group["archive_root"]) + '</p>'
    elif "gh" in tools:
        settings += f'<p><a href="{_escape(GITHUB_IMPORT)}?group={group_id}">Link a GitHub repository</a></p>'
    content = back + _panel("Project details", settings)
    if own_tracks:
        items = ""
        for track in own_tracks:
            names = [_destination(projects[key]) for key in track["destinations"] if key in projects]
            if track["branch"]:
                names.insert(0, _steam_label(track["branch"]))
                if kept := previous_branch(track):
                    names.insert(1, "Previous release · " + kept)
                if track.get("version_branch"):
                    names.insert(1, "Version branch · " + policy_label(track))
            items += ('<div class="publishing-list-row"><div><h3>' + _escape(track["name"]) + '</h3><p>' +
                      _escape(" · ".join(names)) + '</p></div>' +
                      _link("Edit track", "track-settings", track=track["id"]) + '</div>')
        content += _panel("Release tracks", items + testing)
    if any(owners.get(item["id"], group_id) == group_id and item["provider"] in tools and item["id"] not in used_itch
           and not item.get("archived") and destination_matches_group(item, group) for item in projects.values()):
        content += _panel("Add a track with saved destinations", form(
            "track-save", _track_fields(group, {}, projects, owners, used_itch, tools, draft), "Add track", style="primary"))
    content += _panel("Archived project", restore) if archived else _panel(
        "Archive project", '<p>Hide this project from the active list. You can restore it anytime. '
        'Destinations, release history and uploads are preserved. ' + _link("Schedules", "jobs") +
        ' keep running.</p>' + form("group-archive", identity, "Archive project"))
    if removal:
        fields = _hidden("group", group_id) + _hidden("revision", removal["revision"])
        targets = removal["targets"]
        description = ('<p>Also removes the unused tracks and saved destination settings listed here.</p><ul>' +
                       "".join("<li>" + _escape(target) + "</li>" for target in targets) + "</ul>") if targets else ""
        content += _panel("Remove unused project" if targets else "Remove empty project",
                          '<p>Permanently remove this setup from the panel. Repository files and storefront pages stay in place.</p>' +
                          description + form("group-remove", fields + _checkbox("confirmation", f"Remove {title} permanently", required=True),
                                             "Remove project", style="danger"))
    else:
        content += '<p class="publishing-muted">Projects with activity or schedules can be archived to preserve their history.</p>'
    return "Project settings", content


def _destination_setup_links(group_id: str, tools, *, track: dict | None = None) -> list[str]:
    from common.service_tools.web_panel_publishing_github import project_href

    track_id = track["id"] if track else ""
    links = []
    if "butler" in tools and (not track or len(track["destinations"]) - bool(track["steam"]) < MAX_ITCH_CHANNELS):
        links.append(f'<a href="{_escape(project_href(group_id, "butler", track_id))}">'
                     + ("Add itch.io channel" if track else "Add itch.io destination") + '</a>')
    if "steamcmd" in tools and (not track or not track["steam"]):
        links.append(f'<a href="{_escape(project_href(group_id, "steamcmd", track_id))}">Add Steam destination</a>')
    return links


def _destination_search(item: dict) -> str:
    return " ".join((item.get("title", item["id"]), item.get("github_repository", ""),
                     _PROVIDERS[item["provider"]], _destination(item)))


def _destination_row(item: dict, form, secure: bool, progress: str = "") -> str:
    key = item["id"]
    name = item.get("title", key)
    attrs = ""
    actions = _link("Manage", "destination-settings", destination=key) if secure else ""
    if item.get("archived"):
        identity = _hidden("id", key) + _hidden("revision", destination_revision(item))
        actions += form("destination-restore", identity, "Restore destination")
    else:
        attrs = f' data-publishing-project="{_escape(_destination_search(item))}"'
    source = item.get("github_repository") or ("Shared ZIP" if item.get("archive_root") else "Completed build")
    return (f'<article class="publishing-list-row"{attrs}><div><h3>' + _link(name, "destination", destination=key) +
            '</h3><p>' + _PROVIDERS[item["provider"]] + ' · ' + _escape(_destination(item)) + '</p>' +
            '<p class="publishing-muted">' + _escape(source) + '</p>' + progress + '</div>' +
            '<div class="publishing-links">' + actions + '</div></article>')


def _project_index(groups: list, tracks: list, projects: dict, owners: dict, tools, form, summaries, progress, *, secure: bool) -> str:
    from common.service_tools.web_panel_publishing_github import PATH as GITHUB_IMPORT

    standalone = sorted((item for key, item in projects.items() if key not in owners),
                        key=lambda item: (item.get("title", item["id"]).casefold(), item["target"]))
    inactive = [item for item in standalone if item.get("archived")]
    standalone = [item for item in standalone if not item.get("archived")]
    archived = [group for group in groups if group.get("archived")]
    groups = [group for group in groups if not group.get("archived")]
    toolbar = ""
    adding = ""
    if len(groups) + len(standalone) > 1:
        label = "Search projects and destinations" if standalone and groups else "Search projects" if groups else "Search destinations"
        toolbar += ('<div class="publishing-form publishing-project-search" data-publishing-project-search hidden>'
                    f'<label>{label}<input type="search" autocomplete="off" placeholder="Name, repo or target"></label>'
                    '<button type="button" class="publishing-button secondary" data-project-clear hidden>Clear search</button>'
                    '<p class="publishing-muted" role="status"></p></div>')
    if secure:
        if "gh" in tools:
            adding += f'<a class="publishing-button primary" href="{GITHUB_IMPORT}">Import from GitHub</a>'
        if tools.intersection({"butler", "steamcmd"}):
            adding += _link("Import from Git", "git-import", style="secondary" if "gh" in tools else "primary")
        manual = _link("Create project", "new-project")
        if tools.intersection({"butler", "steamcmd"}):
            manual += _link("Add a standalone destination", "new-destination")
        adding += '<div class="publishing-links">' + manual + '</div>'
        adding = '<div class="publishing-add-project">' + adding + '</div>'
    if groups and adding:
        toolbar += '<details class="publishing-add-options"><summary>Add project or destination</summary>' + adding + '</details>'
    elif standalone:
        toolbar += adding
    content = '<div class="publishing-project-toolbar">' + toolbar + '</div>' if toolbar else ""
    if not groups and not standalone and not archived and not inactive:
        if secure:
            content += _panel("Your first release", '<div class="publishing-first-release">' + adding + _journey(
                ("Connect", "Import a repository or add a finished export."),
                ("Build", "Use a runner or choose an existing build."),
                ("Testing", "Try the build on your testing channels."),
                ("Default", "Release the build to players.")) + '</div>')
        else:
            content += '<p class="empty">No publishing projects or destinations yet.</p>'
    elif not groups and not standalone:
        content += adding
    if groups:
        content += '<section class="publishing-project-index" aria-label="Active projects">'
    for group in sorted(groups, key=lambda item: item["title"].casefold()):
        group_tracks = [track for track in tracks if track["group"] == group["id"]]
        repository = group.get("github_repository") or group.get("git_source", "")
        destinations = {key for track in group_tracks for key in track["destinations"] if key in projects}
        search = " ".join([group["title"], repository, *(track["name"] + " " + track["branch"] for track in group_tracks),
                           *(_destination_search(projects[key]) for key in sorted(destinations))])
        storefronts = " · ".join(label for provider, label in _PROVIDERS.items()
                                 if any(projects[key]["provider"] == provider for key in destinations))
        names = ", ".join(track["name"] for track in sorted(group_tracks, key=_track_order) if not _stage(track))
        details = " · ".join(filter(None, (repository, storefronts, names))) or "No destinations connected"
        versions, action = summary(group["id"], group_tracks, summaries.get(group["id"], {}), secure)
        setup = _status("Needs setup", "attention") if not group_tracks else ""
        content += (f'<article class="publishing-list-row" data-publishing-project="{_escape(search)}">'
                    '<div><h2>' + _link(group["title"], "project", group=group["id"]) + setup + '</h2>'
                    '<p>' + _escape(details) + '</p>' + versions + '</div>'
                    + '<div class="publishing-links">'
                    + (_link("Build runners", "runners", group=group["id"]) if secure and group.get("github_private") and "gh" in tools else "")
                    + (_link("Settings", "project-settings", group=group["id"]) if secure else "")
                    + action + '</div></article>')
    if groups:
        content += '</section>'
    if standalone:
        content += '<section class="publishing-section" data-publishing-standalone><h2>Standalone destinations</h2>'
        content += "".join(_destination_row(item, form, secure, progress.get(item["id"], "")) for item in standalone) + '</section>'
    if inactive:
        content += _disclose(f"Archived destinations ({len(inactive)})",
                             "".join(_destination_row(item, form, secure) for item in inactive))
    if archived:
        items = ""
        for group in sorted(archived, key=lambda item: item["title"].casefold()):
            identity = _hidden("group", group["id"]) + _hidden("revision", digest(group))
            items += ('<article class="publishing-list-row"><h3>' + _link(group["title"], "project", group=group["id"]) +
                      '</h3>' + (form("group-restore", identity, "Restore project") if secure else "") + '</article>')
        content += _disclose(f"Archived projects ({len(archived)})", items)
    return content


def _track_card(track: dict, members: list[dict], repository: str, progress: dict[str, str], latest: dict | None,
                form, tools, *, secure: bool) -> str:
    from common.service_tools.web_panel_publishing_github import project_href

    track_id = track["id"]
    content = (f'<section class="publishing-track" id="publishing-track-{track_id}" '
               f'aria-labelledby="publishing-track-{track_id}-title"><div class="publishing-track-header">'
               f'<h2 id="publishing-track-{track_id}-title">{_escape(track["name"])}</h2>')
    if secure:
        content += _link("Track settings", "track-settings", track=track_id)
    content += '</div>'
    if track.get("edition") == "demo":
        content += '<p>' + _status("Demo") + '</p>'
    content += '<ul class="publishing-track-destinations" role="list" aria-label="Storefront destinations">'
    for item in members:
        steam = item["provider"] == "steamcmd"
        label = ("Steam · " + _steam_label(track["branch"]) + " · App " if steam else "itch.io · ") + item["target"]
        content += '<li>' + _link(label, "destination", destination=item["id"]) + progress[item["id"]] + '</li>'
    content += '</ul>'
    if latest:
        content += f'<p><a href="{rollout_href(latest["id"])}">Open recent rollout · {_escape(latest["version"])}</a></p>'
    if secure:
        content += _track_preparation(track, members, repository, form, tools)
        if repository and "butler" in tools and len(members) - bool(track["steam"]) < MAX_ITCH_CHANNELS:
            content += (f'<p><a href="{_escape(project_href(track["group"], "butler", track_id))}">'
                        'Add an itch.io platform channel</a></p>')
    return content + '</section>'


def _run_href(key: str) -> str:
    return record_href("run-" + key)


def _member_card(item: dict, details: dict, form, *, can_check_itch: bool) -> str:
    request, artifact, run = (item[key] for key in ("request", "artifact", "run"))
    member = item["member"]
    restore = item.get("restore", {})
    steam = member["provider"] == "steamcmd"
    target = ("Steam App " if steam else "itch.io · ") + member["target"]
    content = '<article class="publishing-card"><h3>' + _escape(target) + '</h3>'
    if steam:
        content += '<p>Branch · ' + _escape(_steam_label(details["rollout"]["track"]["branch"])) + '</p>'
        if versioned := details["rollout"].get("version_branch"):
            content += '<p>Version branch · Takes the same BuildID on ' + _escape(versioned) + '</p>'
        if kept := pending_previous_branch(details):
            content += '<p>Previous release · Can stay on ' + _escape(kept) + '</p>'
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
            content += (f'<p><a href="{_escape(record_href("account-" + member["provider"]))}" target="_blank" rel="noopener">'
                        f'Check {name} sign-in (new tab)</a></p>')
    elif request and request["state"] in ACTIVE:
        content += '<p><strong>' + ("Preparing build" if request["state"] == "running" else "Preparation queued") + '</strong></p>'
    elif item["same_build"] and not item["block"]:
        content += '<p><strong>Ready to upload</strong></p>'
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
        if item.get("web_entry") is not None and item["same_build"] and not item["revised"]:
            content += _web_build_check(item["web_entry"], _link("destination settings", "destination-settings", destination=member["project"]))
        if restore.get("state") in ACTIVE:
            label = "Archive restore queued" if restore["state"] == "queued" else "Restoring the archive from GitHub"
            content += '<p><strong>' + label + '</strong></p>'
        elif artifact.get("archive_needs_restore") and item["same_build"] and not details["changed"]:
            if restore.get("state") == "failed" and restore.get("message"):
                content += '<p class="status failed">' + _escape(restore["message"]) + '</p>'
            fields = _hidden("rollout", details["rollout"]["id"]) + _hidden("artifact", artifact["id"])
            archives = "archives" if artifact.get("depot_archives") else "archive"
            content += form("rollout-restore", fields, "Restore " + archives + " from GitHub")
        elif restore.get("state") == "prepared":
            content += '<p><strong>Archive restored</strong></p>'
        build_url = record_href("build-" + artifact["id"])
        source = artifact.get("source") or {}
        depots = "".join(_fact("Depot " + depot, '<code>' + _escape(archive["asset"]) + '</code>')
                         for depot, archive in source["depots"].items()) if source.get("kind") == "github-depots" else ""
        content += ('<dl class="publishing-facts">' + _fact("Source", _source_fact(source)) + depots +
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
        if details["rollout"].get("approved_by"):
            return "Upload the remaining builds below."
        if len(ready_uploads(details)) < len(details["members"]):
            return "Some builds are ready. You can upload them now and the others later."
        return "The builds are ready. Upload them below."
    if details["switching"]:
        return "The build is on Steam. Its branches are being switched now."
    if details["active"]:
        return "Work is in progress. This page updates as each destination finishes."
    if any(item["member"]["provider"] == "butler" and (run := item["run"]) and run["state"] in SUCCESS
           and rollout_channel_status(run) in {"processing", "different-build"} for item in details["members"]):
        return "Check itch.io again after the intended builds are current on their channels."
    if details["release"]:
        return "Steam switch recorded. Upload receipts are available below."
    if can_switch:
        return "The build is on Steam. Set its branches live below."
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
        label = track["name"] + (" · " + EDITIONS[track["edition"]] if track["other_edition"] else "")
        if track["rollout"]:
            content += ('<a class="publishing-button secondary" href="' + _escape(rollout_href(track["rollout"])) +
                        '">Open ' + _escape(label) + ' rollout</a>')
        else:
            fields = _hidden("track", track["id"]) + _hidden("tag", version)
            content += form("browse-track-releases", fields, "Check " + label + " archives")
    return content + '</div></section>'


def itch_first_upload_guidance(details, setups, form) -> str:
    rollout = details["rollout"]
    uploaded = [item for item in details["members"] if item["member"]["provider"] == "butler"
                and item["run"] and item["run"]["state"] in SUCCESS and item["member"].get("run") == item["run"]["id"]]
    content = "".join(setup_card(item["run"], setups, form, rollout=rollout["id"]) for item in uploaded)
    if rollout["track"].get("edition") == "demo" and any(item["web_entry"] is None for item in uploaded):
        content += ('<p>After the first upload, mark the demo downloads as demos in <strong>Edit game</strong> on the '
                    '<a href="https://itch.io/dashboard" target="_blank" rel="noopener noreferrer">itch.io dashboard</a>.</p>')
    return content


def _steam_switches(details: dict, form, *, automatic: bool) -> str:
    """Offer every branch this build can still go to. Each one is recorded on its own, in any order."""
    rollout = details["rollout"]
    identity = _hidden("rollout", rollout["id"])
    steam = steam_member(details)

    def offer(branch: str, manual: str) -> str:
        if not automatic or branch == "default":
            return manual
        button = form("rollout-switch", identity + _hidden("branch", branch), "Set " + branch + " live", style="primary")
        return "<h3>" + _escape(branch) + "</h3>" + automatic_switch(details, branch, button, manual)

    content = "" if automatic else key_notice(switchable_branches(details))
    if kept := pending_previous_branch(details):
        content += offer(kept, previous_instructions(details, kept) +
                         form("rollout-previous", identity + _input("build_id", "BuildID on " + kept), "Record " + kept) +
                         form("rollout-previous", identity + _hidden("first", "yes"), "Default had no earlier build"))
    for branch in pending_steam_branches(details):
        version = branch != rollout["track"]["branch"]
        name = "the default branch" if branch == "default" else "beta branch <code>" + _escape(branch) + "</code>"
        content += offer(branch, '<p>In <a href="https://partner.steamgames.com/apps/builds/' + _escape(steam["member"]["target"]) +
                         '" target="_blank" rel="noopener noreferrer">Steamworks Builds &amp; Betas</a>, set BuildID <strong><code>' +
                         _escape(steam["run"]["receipt"]) + "</code></strong> live on " + name +
                         ". After checking the live branch, record the BuildID here.</p>" +
                         form("rollout-steam", identity + (_hidden("version_branch", branch) if version else "") +
                              _input("build_id", "Live Steam BuildID"),
                              "Record " + branch if version else "Record Steam switch",
                              style="" if automatic and branch != "default" else "primary"))
    return content


def render_status(state, details: dict, *, secure: bool) -> str:
    rollout = details["rollout"]
    track = rollout["track"]
    form = _publishing_form(state, secure)
    can_approve = secure and not rollout.get("workspace") and bool(ready_uploads(details))
    can_switch = secure and not rollout.get("workspace") and steam_ready(details)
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
    if rollout.get("workspace"):
        from common.service_tools.web_panel_publishing_workflow import href as release_href

        content += '<p><a href="' + _escape(release_href(track["group"], rollout["workspace"])) + '">Open release</a></p>'
    elif secure:
        content += _next_track_actions(state, details, form)
    can_check_itch = secure and "butler" in state.features().tools
    content += ('<div class="publishing-rollout-grid">' + "".join(
        _member_card(item, details, form, can_check_itch=can_check_itch) for item in details["members"]
    ) + '</div>')
    if rollout.get("approved_by"):
        content += '<p>Uploads started by ' + _escape(rollout["approved_by"]) + '.</p>'
        if secure:
            content += itch_first_upload_guidance(details, browser_setups(state.publishing), form)
    if can_approve:
        ready = [item["member"] for item in ready_uploads(details)]
        handoff = ""
        if any(item["project"] == track["steam"] for item in ready):
            own = switchable_branches(details) if api_key_saved(state.publishing) else []
            handoff = " Then sets " + _escape(" and ".join(own)) + " live." if own else " You set the Steam branches live after the upload."
            if own and track["branch"] == "default" and not details["release"]:
                handoff += " You switch Default in Steamworks."
        upload_message = ("Queue the remaining uploads. In-progress and completed uploads are kept."
                          if rollout.get("approved_by") else "Queue the uploads that are ready.")
        content += ('<section class="publishing-approval"><h2>Upload</h2>'
                    '<p>' + upload_message + handoff + '</p><p>Uploads to ' +
                    _escape(", ".join(("Steam App " if item["provider"] == "steamcmd" else "") + item["target"] for item in ready)) + '.</p>' +
                    form("rollout-approve", _hidden("rollout", rollout["id"]) + _hidden("revision", review_token(details)),
                         "Upload", style="primary") + '</section>')
    if track["steam"]:
        content += '<section class="publishing-approval"><h2>Steam branches</h2>'
        if prior := details.get("version_release"):
            content += '<p>Version branch recorded · ' + _escape(prior["branch"]) + ' · BuildID ' + _escape(prior["build_id"]) + '</p>'
        content += previous_recorded(details)
        if release := details["release"]:
            content += ('<p><strong>Switch recorded</strong> · ' + _escape(_steam_label(track["branch"])) +
                        ' · BuildID <code>' + _escape(release["build_id"]) + '</code></p>')
        if details["changed"]:
            content += '<p>Prepare a rollout with the current track settings before switching the branch.</p>'
        elif details["commit_mismatch"]:
            content += '<p>Prepare all destinations from the same GitHub commit before switching the branch.</p>'
        elif rollout.get("workspace"):
            content += '<p>Use the release page to check all destinations and record the Steam switch.</p>'
        elif can_switch:
            content += _steam_switches(details, form, automatic=api_key_saved(state.publishing))
        else:
            content += '<p>Wait for the Steam upload before switching the branch.</p>'
        content += '</section>'
    return content + '</div>'


def render_rollout(state, page_style: str, details: dict, *, secure: bool, error: str = "") -> str:
    rollout = details["rollout"]
    track = rollout["track"]
    heading = track["name"] + " rollout · " + rollout["version"]
    if track.get("edition") == "demo":
        heading += " · Demo"
    fragment, back_label = ('publishing-project-' + track["group"], 'Back to project') if details["changed"] else (
        'publishing-track-' + track["id"], 'Back to release track')
    intro = _screen_intro('<a href="' + _escape(record_href(fragment)) + '">' + back_label + '</a>', _escape(rollout["group_title"]), [])
    url = STATUS_PATH + "?" + urlencode({"id": rollout["id"]})
    content = '<div class="publishing-rollout">'
    if error:
        content += '<p class="status failed" role="alert">' + _escape(error) + '</p>'
    content += (f'<div data-rollout-status="{_escape(url)}">' + render_status(state, details, secure=secure) +
                '<p data-rollout-status-error role="status"></p>'
                f'<p><a href="{rollout_href(rollout["id"])}">Refresh rollout</a></p></div></div>')
    return render_screen(state, page_style + _STYLE_ROLLOUTS, heading, "project", intro + content,
                              steam="steamcmd" in state.features().tools)
