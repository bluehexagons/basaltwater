"""Import a GitHub project and connect its storefront destinations."""

from __future__ import annotations

import subprocess
from urllib.parse import parse_qs, urlencode

from common.service_tools.web_panel_credentials import GITHUB_SIGN_IN_LINK
from common.service_tools.web_panel_publishing_branches import policy_label
from lib.publishing_branches import previous_branch
from common.service_tools.web_panel_publishing_components import (
    _catalog, _checkbox, _destination, _disclose, _escape, _fieldset, _github_repository_field, _hidden, _input, _itch_channel_help,
    _panel, _screen_intro, _select, _setup_steps,
)
from common.service_tools.web_panel_publishing_import import _button, _notice, _release_picker, _safe_address
from common.service_tools.web_panel_publishing_layout import STYLE as FLOW_STYLE, destination_row, render_screen, rows
from common.service_tools.web_panel_publishing_navigation import record_href
from common.service_tools import web_panel_publishing_quick_setup as quick_setup
from common.service_tools.web_panel_publishing_workflow import href as release_href
from lib.agent_git_settings import GitSettingsError
from lib.agent_github import GitHubRepositoryLookupError
from lib.publishing_github import PUBLISHING_PLAN_PATH, GitHubSignInRequired, ReleaseImportError, ReleasePending, release_choices
from lib.publishing_plan import read_plan, review_plan
from lib.publishing_project_import import DiscoveryError, github_repository, itch_game, list_itch_games
from lib.publishing_release_storage import archive_default, release_mount
from lib.publishing_release_workflow import _stage, workspace_route_available
from lib.publishing_rollouts import (
    EDITIONS, MAX_ITCH_CHANNELS, RolloutError, destination_matches_repository, github_group, import_github_group,
    link_github_destination, link_github_itch_channels,
)
from lib.publishing_steam import api_key_saved, partner_apps
from lib.publishing_store import digest, identifier


PATH = "/publishing/github-project"
PLAN_PATH = "/publishing/github-plan"
ACTION = "/actions/publishing/github-project"
_STOREFRONTS = {"butler": "itch.io", "steamcmd": "Steam"}
_STYLE_SETUP = """
.publishing-setup .publishing-fields { padding:12px; }
.publishing-setup .publishing-fields > p { grid-column:1/-1; margin:0; }
.publishing-setup .publishing-fields > .publishing-checkbox { grid-column:1/-1; }
.publishing-setup .publishing-fields > button { justify-self:start; align-self:end; }
.publishing-setup .publishing-form > .publishing-primary-action { flex-basis:100%; }
.publishing-setup .publishing-form > .publishing-disclosure { flex:1 1 100%; }
.publishing-setup .publishing-form > .publishing-disclosure > label { display:grid; gap:4px; margin:8px 0; }
.publishing-setup .publishing-form > [role=status] { flex-basis:100%; }
.publishing-setup .publishing-form > .publishing-github-repository { flex:1 1 100%; }
.publishing-setup .github-manual { margin-top:0; }
.publishing-setup .github-manual label { flex:1 1 16rem; }
.publishing-setup .github-manual input { width:100%; }
.publishing-setup [data-publishing-setup-picker] { min-width:0; }
.publishing-setup [data-publishing-setup-picker] select { display:block; width:100%; margin-top:6px; }
.publishing-setup .publishing-setup-fields { display:grid; grid-template-columns:repeat(2, minmax(0, 1fr));
  gap:8px 16px; margin:10px 0 0; }
.publishing-setup-note { margin:0; color:var(--muted); font-size:.9375rem; }
.publishing-setup .publishing-setup-fields > label { align-self:end; }
.publishing-setup-fields > :is(details,.publishing-flow-actions), .publishing-setup-fields > .publishing-wide { grid-column:1/-1; }
.publishing-setup-fields > label:only-child { grid-column:1/-1; }
.publishing-setup-fields > .publishing-flow-actions { margin-top:0; }
.publishing-setup .release-setup-row { padding-block:10px; border-top:1px solid var(--divider); }
.publishing-setup .release-setup-row select { display:block; margin-top:6px; width:100%; }
.publishing-setup-edition { border:0; padding:0; margin:14px 0 0; min-width:0; }
.publishing-setup .release-setup-row > .publishing-checkbox { grid-column:1/-1; min-height:32px; }
.publishing-setup .release-setup-row:not(:has(:checked[type=checkbox])) > :not(.publishing-checkbox),
.publishing-setup:has(.setup-steam > details:not([open])) .release-setup-row > label:has(input[type=text]) { display:none; }
.publishing-setup:has(.setup-steam > details:not([open])) .release-setup-row > label:has(select),
.publishing-setup .release-setup-row > label:has(select):last-child { grid-column:1/-1; }
.setup-steam > .publishing-disclosure { margin:0; border:0; }
.setup-steam summary { font-weight:700; }
.publishing-setup-edition legend { padding:0; font-weight:700; }
.publishing-setup .publishing-setup-review { display:grid; gap:10px 20px;
  grid-template-columns:repeat(auto-fit,minmax(min(100%,20rem),1fr)); margin-top:12px; }
.publishing-setup-review h3 { font-size:1rem; }
@media (max-width:580px) { .publishing-setup .publishing-setup-fields { grid-template-columns:minmax(0,1fr); } }
"""
FIELDS = {
    "step", "group", "github_repository", "provider", "existing", "track", "branch", "game", "game_choice",
    "channel", "target", "app_choice", "depot", "username", "asset", "asset_choice", "prerelease",
    "extra_depots", "depot_assets", "hidden", "unwrap", "github_storage", "track_id", "revision", "edition", "plan_review", "quick_setup", "tag",
} | quick_setup.FIELDS


def plan_href(group_id: str) -> str:
    return PLAN_PATH + "?" + urlencode({"group": group_id})


def project_href(group: str, provider: str = "", track: str = "") -> str:
    if provider:
        query = {"group": group, "provider": provider}
        if track:
            query["track"] = track
        return PATH + "?" + urlencode(query)
    if track:
        return record_href("publishing-track-" + track)
    return record_href("publishing-project-" + group) if group else PATH


def parse_query(raw: str) -> tuple[str, str, str]:
    if not raw:
        return "", "", ""
    if len(raw) > 240:
        raise ValueError("Invalid publishing project query")
    query = parse_qs(raw, keep_blank_values=True, max_num_fields=3, strict_parsing=True)
    if set(query) == {"group", "setup"} and query["setup"] == ["1"] and len(query["group"]) == 1:
        return identifier(query["group"][0]), "setup", ""
    if any(len(values) != 1 for values in query.values()) or not {"group"} <= query.keys() <= {"group", "provider", "track"}:
        raise ValueError("Invalid publishing project query")
    group = identifier(query["group"][0])
    service = query.get("provider", [""])[0]
    if ("provider" in query and service not in _STOREFRONTS) or ("track" in query and not service):
        raise ValueError("Invalid storefront")
    return group, service, identifier(query["track"][0]) if "track" in query else ""


def _form(state, content: str, *, group: str = "", service: str = "", layout: str = "publishing-form") -> str:
    context = (_hidden("group", group) if group else "") + (_hidden("provider", service) if service else "")
    return f'<form class="{layout}" method="post" action="{ACTION}">' + _hidden("csrf", state.csrf_token) + context + content + "</form>"


def _picker(field: str, choices: str) -> str:
    return f'<div data-publishing-setup-picker="{field}">{choices}</div>' if choices else ""


def render_import(state, page_style: str, *, group: str = "", repository: str = "", error: str = "") -> str:
    title = "Link a GitHub repository" if group else "Import from GitHub"
    content = ("" if group else _setup_steps(1)) + '<section class="publishing-card"><h2>Choose a GitHub repository</h2>'
    if error:
        content += _notice(error, error=True)
    submit = _button("Link repository", "import", primary=True) if group else _button("Import project", "import-setup", primary=True)
    content += ('<p>Use a repository with game archives attached to a GitHub release. Importing won’t upload anything.</p>' +
                '<noscript><p>' + GITHUB_SIGN_IN_LINK + ' to access private repositories.</p></noscript>' +
                _form(state, _github_repository_field(_safe_address(repository), browse=True, required=True, opened=True,
                                                      submit=submit), group=group) + "</section>")
    return _document(state, page_style, title, content, project_href(group) if group else "/publishing")


def render_setup(state, page_style: str, group: str, service: str, track_id: str = "") -> str:
    if service == "setup":
        return action(state, page_style, {"group": group, "step": "quick-open"})[0]
    if service:
        return render_destination(state, page_style, github_group(state.publishing, group), service, track_id=track_id)
    return render_import(state, page_style, group=group)


def render_plan(state, page_style: str, group: dict, *, tracks: list[dict] | None = None, review: str = "",
                username: str = "", error: str = "", sign_in: bool = False, setup: bool = False) -> str:
    setup_field = _hidden("quick_setup", "yes") if setup else ""
    content = _panel(group["title"], '<p>Read <code>' + PUBLISHING_PLAN_PATH + '</code> from <strong>' +
                     _escape(group["github_repository"]) + '</strong> on its default branch. '
                     'Review the channels, apps, and archive mappings before saving them.</p>'
                     '<p><a href="https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/'
                     'game-publishing.md#keep-publishing-mappings-in-the-repository" target="_blank" rel="noopener noreferrer">'
                     'Publishing plan format and example (new tab)</a></p>')
    if tracks:
        content = (_setup_steps(3) if setup else "") + _disclose("About the repository publishing plan", content)
    if error:
        content += _notice(error, error=True)
        if sign_in:
            content += '<p>' + GITHUB_SIGN_IN_LINK + ', then load the plan again.</p>'
    if tracks:
        for track in sorted(tracks, key=lambda item: (not item["name"].endswith("itch.io"), not item["name"].endswith("Testing"))):
            entries = ""
            for channel in track["itch"]:
                flags = []
                if "unwrap" in channel:
                    flags.append("Unwrap archive" if channel["unwrap"] else "Keep archive folders")
                if "hidden" in channel:
                    flags.append("Hide new channel" if channel["hidden"] else "Standard visibility for new channel")
                entries += destination_row(channel["target"], channel["archive"], note=" · ".join(flags))
            if steam := track["steam"]:
                flags = ("Unwrap archives" if steam["unwrap"] else "Keep archive folders") if "unwrap" in steam else ""
                for depot, archive in steam["depots"].items():
                    entries += destination_row(f'Steam App {steam["app"]} · {steam["branch"]} · Depot {depot}', archive, note=flags)
                if steam.get("version_branch"):
                    entries += destination_row("Steam version branch", policy_label(steam), note=steam["version_branch"])
                if kept := previous_branch(steam):
                    entries += destination_row("Steam previous release", kept, note="Keeps the build that Default had")
            content += _panel(track["name"] + " · " + EDITIONS[track["edition"]], rows(entries))
    if review:
        account = ('<p>Steam build account for new apps <strong>' + _escape(username) + '</strong></p>') if username else ''
        content += _panel("Apply this configuration", '<p>Save the reviewed mappings and add any new tracks or destinations. '
                          'Uploads still require a separate approval.</p>' + account + _form(state, _hidden("plan_review", review) +
                          _hidden("username", username) + setup_field +
                          _button("Save publishing plan" if setup else "Apply publishing plan", "plan-apply", primary=True),
                          group=group["id"]))
    else:
        username_field = _input("username", "Steam build account name", username, required=False,
                                hint="For new Steam apps. Leave blank to use the VM’s saved Steam sign-in.") if tracks and any(
                                    track["steam"] for track in tracks) else ""
        content += _form(state, setup_field + username_field +
                         _button("Review publishing plan" if tracks else "Load publishing plan",
                           "plan-review", primary=True), group=group["id"])
    return _document(state, page_style, "Repository publishing plan", content, project_href(group["id"]), project=group if setup else None)


def _plan_action(state, page_style: str, group: dict, values: dict[str, str]) -> tuple[str, str]:
    apply = values["step"] == "plan-apply"
    supplied = values.get("plan_review", "")
    username = values.get("username", "")
    setup = values.get("quick_setup") == "yes"
    if (values.keys() - {"step", "group", "username", "plan_review", "quick_setup"} or apply != bool(supplied)
            or "quick_setup" in values and not setup
            or len(supplied) > 64 or len(username) > 80):
        raise ValueError("Invalid publishing plan request")
    tracks = None
    try:
        group, tracks = read_plan(state.publishing, group["id"])
        review = review_plan(state.publishing, group, tracks, state.features().tools, steam_username=username, expected=supplied)
    except GitHubSignInRequired as exc:
        return render_plan(state, page_style, group, error=str(exc), sign_in=True, setup=setup), ""
    except (RolloutError, ReleaseImportError) as exc:
        return render_plan(state, page_style, group, tracks=tracks, username=username, error=str(exc), setup=setup), ""
    if apply:
        if setup:
            with state.publishing.store.transaction() as db:
                saved = [item for item in state.publishing.store.records(db, "publishing_tracks") if item["group"] == group["id"]]
            if workspace_route_available(saved):
                return "", release_href(group["id"])
        return "", project_href(group["id"])
    return render_plan(state, page_style, group, tracks=tracks, review=review, username=username, setup=setup), ""


def _existing_destinations(group: dict, service: str, tracks: list[dict], destinations: dict, *, fixed: bool) -> list[tuple[str, str]]:
    elsewhere = {item for track in tracks if track["group"] != group["id"] or (fixed and service == "butler")
                 for item in track["destinations"]}
    repository = group["github_repository"]
    return sorted(((item["id"], _destination(item)) for item in destinations.values()
                   if not item.get("archived") and item["provider"] == service and item["id"] not in elsewhere
                   and destination_matches_repository(item, repository)), key=lambda pair: pair[1])


def render_destination(state, page_style: str, group: dict, service: str, values: dict[str, str] | None = None, *,
                       track_id: str = "", error: str = "", release: tuple[str, list[str]] | None = None,
                       catalog: list | None = None, reconnect_github: bool = False) -> str:
    values = values or {}
    group_id = group["id"]
    with state.publishing.store.transaction() as db:
        tracks = state.publishing.store.records(db, "publishing_tracks")
        destinations = {item["id"]: item for item in state.publishing.store.records(db, "projects")}
        default_mount = archive_default(db)
    own_tracks = [item for item in tracks if item["group"] == group_id]
    fixed = next((item for item in own_tracks if item["id"] == track_id), None)
    if track_id and not fixed:
        if not values:
            raise RolloutError("This release track is no longer available in the project.")
        error = "The release track is no longer available. Choose an existing track or enter a new name before saving."
        values = {**values, "track": ""}
        track_id = ""
    names = sorted((item["name"] for item in own_tracks), key=str.casefold)
    stages = {_stage(item) for item in own_tracks}
    before_steam = service == "butler" and any(item["steam"] for item in own_tracks) and "itch" not in stages and not any(
        _stage(item) == "testing" and len(item["destinations"]) > bool(item["steam"]) for item in own_tracks)
    track_name = values.get("track", "itch.io" if before_steam else "" if own_tracks else "Default")
    suggestions = list(dict.fromkeys([*names, "Default", "Testing", "Demo", "Demo Testing",
                                      *(("itch.io", "Demo itch.io") if service == "butler" else ())]))
    track = (_hidden("track_id", track_id) + _hidden("revision", digest(fixed)) if fixed else
             _input("track", "Release track", track_name, suggestions="publishing-track-names",
                    hint="Use itch.io to give it its own step. Use Default to publish it together with Steam." if before_steam else
                         "Choose an existing track or enter a new name.") +
             _select("edition", "Edition", list(EDITIONS.items()), optional=True,
                     empty_label="Use the track’s edition (Full game for new tracks)", selected=values.get("edition", "")))
    track_suggestions = '<datalist id="publishing-track-names">' + "".join(
        f'<option value="{_escape(name)}"></option>' for name in suggestions) + "</datalist>"
    default_branch = "default" if (fixed and fixed["name"].casefold() == "default") or not own_tracks else ""
    branch = (_input("branch", "Steam branch", values.get("branch", default_branch),
                     hint="Enter default or the exact beta branch name. You’ll switch it live in Steamworks.")
              if service == "steamcmd" else "")
    title = "Add " + _STOREFRONTS[service] + " destination"
    repo = group["github_repository"]
    content = ('<section class="publishing-card"><h2>' + _escape(group["title"]) + '</h2><p><a href="https://github.com/' +
               _escape(repo) + '/releases" target="_blank" rel="noopener noreferrer">' + _escape(repo) +
               ' releases (new tab)</a></p>')
    if fixed:
        content += '<p>Release track <strong>' + _escape(fixed["name"]) + '</strong></p>'
        if fixed.get("edition") == "demo":
            content += ('<p>Use a separate AppID associated with your full game in Steamworks.</p>' if service == "steamcmd" else
                        '<p>Use channels reserved for demo files. Mark the uploads as demos in itch.io’s Edit game screen.</p>')
        if targets := [_destination(destinations[key]) for key in fixed["destinations"] if key in destinations]:
            content += '<p class="publishing-muted">Currently linked · ' + _escape(", ".join(targets)) + '</p>'
        if values.get("revision", digest(fixed)) != digest(fixed) and not error:
            content += _notice("The release track changed. Review its current name and destinations before saving again.")
    else:
        content += track_suggestions
    if error:
        content += _notice(error, error=True)
    if reconnect_github:
        content += '<p>' + GITHUB_SIGN_IN_LINK + ', then choose Find release archives again.</p>'
    if fixed and (fixed["steam"] if service == "steamcmd" else
                  len(fixed["destinations"]) - bool(fixed["steam"]) >= MAX_ITCH_CHANNELS):
        content += _notice("This track already has a Steam destination." if service == "steamcmd" else
                           "This track already has the maximum number of itch.io channels.")
        return _document(state, page_style, title, content + '</section>', project_href(group_id, track=track_id))
    existing = _existing_destinations(group, service, tracks, destinations, fixed=bool(fixed))
    prefer_saved = service == "steamcmd" and bool(existing) and (not values or values.get("step") == "link")
    if existing:
        fields = _select("existing", "Saved destination", [("", "Select a destination"), *existing],
                         selected=values.get("existing", "")) + track + branch
        content += _disclose("Link a saved destination", _form(state, fields + _button("Link destination", "link", primary=True),
                                                              group=group_id, service=service),
                             opened=bool(values.get("existing")) or prefer_saved)
    if service == "butler":
        game_labels = {}
        track_games = set()
        for item in own_tracks:
            for key in item["destinations"]:
                saved = destinations.get(key)
                if saved and saved["provider"] == "butler":
                    game = saved["target"].split(":", 1)[0]
                    game_labels[game] = game
                    if item == fixed:
                        track_games.add(game)
        candidates = track_games or game_labels
        suggested_game = next(iter(candidates)) if fixed and not values and len(candidates) == 1 else ""
        if catalog:
            game_labels.update((game["game"], game["title"] + " · " + game["game"]) for game in catalog)
        destination = _input("game", "itch.io game", _safe_address(values.get("game", suggested_game)), required=not game_labels,
                             hint="Paste the game URL or enter owner/game.") + _input(
                                 "channel", "itch.io channel names", values.get("channel", ""),
                                 hint="Enter one name, or add several together, such as web-testing, windows-testing, linux-testing.")
        if game_labels:
            choices = sorted(game_labels.items(), key=lambda row: row[1].casefold())
            destination = _picker("game", _select("game_choice", "Projects you can edit" if catalog else "Already linked itch.io games",
                                  choices, optional=True, empty_label="Use the game address below")) + destination
        destination += _button("Find my itch.io projects", "catalog") + _itch_channel_help()
        advanced = _checkbox("hidden", "Create a new channel as hidden", checked=values.get("hidden") == "yes")
    else:
        accounts = state.publishing.account_status()["accounts"]
        saved_account = next((account.get("username", "") for account in accounts if account["id"] == service), "")
        destination = (_input("target", "Steam AppID", values.get("target", ""), required=not catalog)
                       + _input("depot", "Steam DepotID", values.get("depot", ""))
                       + _input("username", "Steam account name", values.get("username", saved_account)))
        if catalog:
            destination = _picker("target", _select("app_choice", "Steam apps", catalog, optional=True,
                                                   empty_label="Use the AppID below")) + destination
        destination += branch
        if api_key_saved(state.publishing):
            destination += _button("Find Steam apps", "catalog")
        advanced = (_input("extra_depots", "Additional Steam depot IDs", values.get("extra_depots", ""), required=False,
                           hint="Separate IDs with commas.") +
                    '<label>Depot archive mappings<small>Enter one DEPOT_ID=archive.zip per line, including the primary depot.</small>'
                    '<textarea name="depot_assets" rows="3" maxlength="1500">' + _escape(values.get("depot_assets", "")) + '</textarea></label>')
    prerelease = values.get("prerelease") == "yes"
    patterns = sorted({destinations[key]["github_asset"] for t in own_tracks for key in t["destinations"]
                       if key in destinations and destinations[key].get("github_asset")})
    archive = _input("asset", "Release archive filename or pattern", values.get("asset", ""), required=False,
                     suggestions="saved-archives" if patterns else "",
                     hint="Use {tag} for a versioned filename. Leave blank to choose archives later or when adding several channels.")
    if patterns:
        archive += _catalog("saved-archives", [(item, "Saved in this project") for item in patterns])
        archive += '<small class="publishing-wide">Choose a saved archive pattern in the filename field to reuse a build.</small>'
    if release:
        tag, archives = release
        archive = (_notice(f"Archives in {tag}" if archives else f"{tag} has no supported build archives.") +
                   _picker("asset", _release_picker(tag, archives, values.get("asset", ""))) + archive)
    storage = values.get("github_storage", default_mount)
    advanced += (_checkbox("unwrap", "Remove the outer archive folder", checked=values.get("unwrap") == "yes") +
                 _input("github_storage", "Archive storage mount", storage, required=False,
                        hint="Enter a writable HDD or SMB mount for compressed builds. Leave blank for local storage."))
    advanced_open = storage != default_mount or any(values.get(key) for key in ("extra_depots", "depot_assets", "hidden", "unwrap"))
    # Give implicit keyboard submission the same action and validation as the visible Save button.
    default_submit = '<button type="submit" name="step" value="create" hidden></button>'
    archive += (_button("Find release archives", "releases") +
                _checkbox("prerelease", "Track GitHub prereleases", checked=prerelease))
    save_label = "Save itch.io channels" if service == "butler" else "Save and link destination"
    fields = (default_submit + track + _fieldset("New " + _STOREFRONTS[service] + " destination", destination) +
              _fieldset("GitHub release archive", archive) + _disclose("Advanced destination settings", advanced, opened=advanced_open) +
              '<div class="publishing-primary-action">' + _button(save_label, "create", primary=True) + '</div>')
    new_destination = _form(state, fields, group=group_id, service=service)
    content += (_disclose("Configure a different Steam app", new_destination) if prefer_saved else new_destination) + '</section>'
    return _document(state, page_style, title, content, project_href(group_id, track=track_id))


def _document(state, page_style: str, title: str, content: str, back: str, *, project: dict | None = None) -> str:
    intro = _screen_intro('<a href="' + _escape(back) + '">' + (_escape(project["title"]) if project else 'Back to publishing') + '</a>',
                          _escape(project["github_repository"]) if project else "", [])
    return render_screen(state, page_style + FLOW_STYLE + _STYLE_SETUP, title, "project",
                              intro + '<div class="publishing-flow publishing-setup">' + content + '</div>',
                              steam="steamcmd" in state.features().tools)


def action(state, page_style: str, values: dict[str, str]) -> tuple[str, str]:
    step = values.get("step")
    group_id = identifier(values["group"]) if values.get("group") else ""
    if step in {"quick-open", "quick-review", "quick-save", "quick-edit", "quick-itch-catalog", "quick-steam-catalog",
                "quick-branches-full", "quick-branches-demo"}:
        if (values.keys() - {"step", "group", "tag", "plan_review", *quick_setup.FIELDS}
                or any(len(value) > 512 for value in values.values())
                or (step == "quick-save" and not values.get("plan_review")) or
                ("plan_review" in values and step not in {"quick-save", "quick-edit"})):
            raise ValueError("Invalid publishing setup")
        return quick_setup.action(
            state, github_group(state.publishing, group_id), values, _form,
            lambda title, content, back, **context: _document(state, page_style, title, content, back, **context),
            lambda group, **options: render_plan(state, page_style, group, **options),
        )
    if step in {"plan-review", "plan-apply"}:
        return _plan_action(state, page_style, github_group(state.publishing, group_id), values)
    if step in {"import", "import-setup"}:
        if values.keys() - {"step", "group", "github_repository"} or "gh" not in state.features().tools:
            raise ValueError("Invalid GitHub import")
        repository = values.get("github_repository", "")
        try:
            repo = state.git_settings.github_repository_info(github_repository(repository))
            group = import_github_group(state.publishing, repo["name"], repo["id"], repo["private"], group_id=group_id)
        except (DiscoveryError, GitHubRepositoryLookupError, GitSettingsError, RolloutError) as exc:
            error = str(exc)
        except (OSError, RuntimeError, ValueError):
            error = "Could not read the GitHub repository. Check the VM’s GitHub login and repository access, then try again."
        else:
            if step == "import-setup" and not group_id and not group.get("archived"):
                with state.publishing.store.transaction() as db:
                    if not any(item["group"] == group["id"] for item in state.publishing.store.records(db, "publishing_tracks")):
                        return "", PATH + "?" + urlencode({"group": group["id"], "setup": "1"})
            return "", project_href(group["id"])
        return render_import(state, page_style, group=group_id, repository=repository, error=error), ""
    service = values.get("provider", "")
    if step not in {"catalog", "releases", "link", "create"} or service not in _STOREFRONTS or service not in state.features().tools:
        raise ValueError("Invalid destination action")
    group = github_group(state.publishing, group_id)
    lengths = {"depot_assets": 1500, "github_storage": 4096}
    if any(len(value) > lengths.get(key, 512) for key, value in values.items()):
        raise ValueError("Invalid destination field length")
    # Normalize picker selections before any rerender so the draft survives
    # subsequent lookups and validation failures.
    for choice, field in (("game_choice", "game"), ("app_choice", "target"), ("asset_choice", "asset")):
        if selected := values.get(choice):
            values[field] = selected
    if any(values[key] != "yes" for key in {"prerelease", "hidden", "unwrap"} & values.keys()):
        raise ValueError("Invalid destination option")
    track_id = identifier(values["track_id"]) if "track_id" in values else ""
    if (track_id and ("track" in values or not values.get("revision"))) or (not track_id and "revision" in values):
        raise ValueError("Invalid destination track selection")
    track_options = {"track_id": track_id, "expected": values.get("revision", ""), "edition": values.get("edition", "")}
    try:
        if step == "catalog":
            catalog = list_itch_games(state.publishing) if service == "butler" else partner_apps(state.publishing)
            notice = "" if catalog else "The storefront returned no projects. Enter the game address or AppID directly."
            return render_destination(state, page_style, group, service, values, track_id=track_id, catalog=catalog, error=notice), ""
        if step == "releases":
            release = release_choices(state.publishing.home, group["github_repository"], private=group["github_private"],
                                      prerelease=values.get("prerelease") == "yes")
            return render_destination(state, page_style, group, service, values, track_id=track_id, release=release), ""
        if step == "link":
            if not values.get("existing"):
                raise RolloutError("Select a saved destination to link.")
            saved = link_github_destination(state.publishing, group_id, service, values.get("track", ""), values.get("branch", ""),
                                            existing=identifier(values["existing"]), **track_options)
        else:
            storage = values.get("github_storage")
            if storage:
                try:
                    storage = release_mount(storage)
                except ValueError:
                    raise RolloutError("Enter the absolute HDD or SMB mount point, or clear Archive storage mount to use local storage.") from None
            source = {**track_options, "asset": values.get("asset", "").strip(), "prerelease": values.get("prerelease") == "yes",
                      "unwrap": values.get("unwrap") == "yes", "github_storage": storage}
            track_name = values.get("track", "")
            if service == "butler":
                channels = [channel.strip() for channel in values.get("channel", "").split(",")]
                saved = link_github_itch_channels(state.publishing, group_id, track_name, itch_game(values.get("game", "")),
                                                 channels, hidden=values.get("hidden") == "yes", **source)
            else:
                saved = link_github_destination(state.publishing, group_id, service, track_name, values.get("branch", ""),
                                                storefront_target=values.get("target", "").strip(), depot=values.get("depot", "").strip(),
                                                username=values.get("username", "").strip(), extra_depots=values.get("extra_depots", ""),
                                                depot_assets=values.get("depot_assets", ""), **source)
        return "", project_href(group_id, track=saved["id"])
    except ReleasePending:
        error = "GitHub has no published release on the selected track. You can enter the planned archive filename."
    except GitHubSignInRequired as exc:
        return render_destination(state, page_style, group, service, values, track_id=track_id,
                                  error=str(exc), reconnect_github=True), ""
    except (DiscoveryError, RolloutError, ReleaseImportError) as exc:
        error = str(exc)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        error = {
            "catalog": "Could not list storefront projects. Check the API key in Accounts or enter the game address or AppID.",
            "releases": "Could not read GitHub release archives. Check the VM’s GitHub sign-in or enter an archive filename.",
        }.get(step, "Could not save the destination. Check the track, storefront identifiers, and archive filename.")
    return render_destination(state, page_style, group, service, values, track_id=track_id, error=error), ""
