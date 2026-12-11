"""Import a GitHub project and connect its storefront destinations."""

from __future__ import annotations

import subprocess
from urllib.parse import parse_qs, urlencode

from common.service_tools.web_panel_publishing import (
    _STYLE, _checkbox, _destination, _disclose, _escape, _github_repository_field, _hidden, _input, _itch_channel_help, _select,
)
from common.service_tools.web_panel_publishing_import import _button, _notice, _release_picker, _safe_address
from common.service_tools.web_panel_templates import render_document
from lib.publishing_github import ReleaseImportError, ReleasePending, release_choices
from lib.publishing_project_import import DiscoveryError, github_repository, itch_game, list_itch_games
from lib.publishing_rollouts import (
    RolloutError, destination_matches_repository, github_group, import_github_group, link_github_destination, project_organization,
)
from lib.publishing_steam import api_key_saved, partner_apps
from lib.publishing_store import identifier


PATH = "/publishing/github-project"
ACTION = "/actions/publishing/github-project"
_STOREFRONTS = {"butler": "itch.io", "steamcmd": "Steam"}
_STYLE_SETUP = """
.publishing-setup .publishing-card { max-width:62rem; margin-inline:auto; overflow-wrap:anywhere; }
.publishing-setup .publishing-form > .publishing-disclosure { flex:1 1 100%; }
.publishing-setup .publishing-form > .publishing-disclosure > label { display:grid; gap:4px; margin:8px 0; }
.publishing-setup .publishing-form > [role=status] { flex-basis:100%; }
.publishing-setup .publishing-form > .publishing-github-repository { flex:1 1 100%; }
"""
FIELDS = {
    "step", "group", "github_repository", "provider", "existing", "track", "branch", "game", "game_choice",
    "channel", "target", "app_choice", "depot", "username", "asset", "asset_choice", "prerelease",
    "extra_depots", "depot_assets", "hidden",
}


def project_href(group: str, provider: str = "") -> str:
    if provider:
        return PATH + "?" + urlencode({"group": group, "provider": provider})
    return "/publishing#publishing-project-" + group if group else PATH


def parse_query(raw: str) -> tuple[str, str]:
    if not raw:
        return "", ""
    if len(raw) > 160:
        raise ValueError("Invalid publishing project query")
    query = parse_qs(raw, keep_blank_values=True, max_num_fields=2, strict_parsing=True)
    if any(len(values) != 1 for values in query.values()) or not {"group"} <= query.keys() <= {"group", "provider"}:
        raise ValueError("Invalid publishing project query")
    group = identifier(query["group"][0])
    service = query.get("provider", [""])[0]
    if service and service not in _STOREFRONTS:
        raise ValueError("Invalid storefront")
    return group, service


def _form(state, content: str, *, group: str = "", service: str = "") -> str:
    context = (_hidden("group", group) if group else "") + (_hidden("provider", service) if service else "")
    return f'<form class="publishing-form" method="post" action="{ACTION}">' + _hidden("csrf", state.csrf_token) + context + content + "</form>"


def render_import(state, page_style: str, *, group: str = "", repository: str = "", error: str = "") -> str:
    title = "Link a GitHub repository" if group else "Import from GitHub"
    content = '<section class="publishing-card"><h2>Choose a GitHub repository</h2>'
    if error:
        content += _notice(error, error=True)
    content += ('<p>Use the VM’s GitHub login to find a repository, or paste its address. '
                '<a href="/credentials#github-token">Manage GitHub sign-in</a></p>' +
                _form(state, _github_repository_field(_safe_address(repository), browse=True, required=True, opened=True) +
                      _button("Link repository" if group else "Import project", "import", primary=True), group=group) + "</section>")
    return _document(state, page_style, title, content, project_href(group) if group else "/publishing#projects")


def render_setup(state, page_style: str, group: str, service: str) -> str:
    if service:
        return render_destination(state, page_style, github_group(state.publishing, group), service)
    return render_import(state, page_style, group=group)


def _existing_destinations(state, group: dict, service: str, tracks: list[dict]) -> list[tuple[str, str]]:
    elsewhere = {item for track in tracks if track["group"] != group["id"] for item in track["destinations"]}
    repository = group["github_repository"]
    with state.publishing.store.transaction() as db:
        destinations = state.publishing.store.records(db, "projects")
    return sorted(((item["id"], _destination(item)) for item in destinations
                   if item["provider"] == service and item["id"] not in elsewhere
                   and destination_matches_repository(item, repository)), key=lambda pair: pair[1])


def render_destination(state, page_style: str, group: dict, service: str, values: dict[str, str] | None = None, *,
                       error: str = "", release: tuple[str, list[str]] | None = None, catalog: list | None = None) -> str:
    values = values or {}
    group_id = group["id"]
    tracks = project_organization(state.publishing)[1]
    names = sorted((item["name"] for item in tracks if item["group"] == group_id), key=str.casefold)
    track_name = values.get("track", next((name for name in names if name.casefold() == "default"), names[0] if names else "Default"))
    suggestions = list(dict.fromkeys([*names, "Default", "Testing"]))
    track = _input("track", "Release track", track_name, suggestions="publishing-track-names",
                   hint="Choose an existing track or enter a new name.")
    track_suggestions = '<datalist id="publishing-track-names">' + "".join(
        f'<option value="{_escape(name)}"></option>' for name in suggestions) + "</datalist>"
    branch = (_input("branch", "Steam branch", values.get("branch", "default"),
                     hint="Enter default or the exact beta branch name. You’ll switch it live in Steamworks.")
              if service == "steamcmd" else "")
    title = "Add " + _STOREFRONTS[service] + " destination"
    repo = group["github_repository"]
    content = ('<section class="publishing-card"><h2>' + _escape(group["title"]) + '</h2><p><a href="https://github.com/' +
               _escape(repo) + '/releases" target="_blank" rel="noopener noreferrer">' + _escape(repo) +
               ' releases (new tab)</a></p>' + track_suggestions)
    if error:
        content += _notice(error, error=True)
    if existing := _existing_destinations(state, group, service, tracks):
        fields = _select("existing", "Saved destination", existing, optional=True, empty_label="Select a destination",
                         selected=values.get("existing", "")) + track + branch
        content += _disclose("Link a saved destination", _form(state, fields + _button("Link destination", "link", primary=True),
                                                              group=group_id, service=service), opened=bool(values.get("existing")))
    content += '<h3>Configure a new destination</h3>'
    if service == "butler":
        destination = _input("game", "itch.io game", _safe_address(values.get("game", "")), required=not catalog,
                             hint="Paste the game URL or enter owner/game.") + _input(
                                 "channel", "itch.io channel name", values.get("channel", ""), hint="For example, web or windows-testing.")
        if catalog:
            choices = [(game["game"], game["title"] + " · " + game["game"]) for game in catalog]
            destination = _select("game_choice", "Projects you can edit", choices, optional=True,
                                  empty_label="Use the game address below") + destination
        destination += _button("Find my itch.io projects", "catalog") + _itch_channel_help()
        advanced = _checkbox("hidden", "Create a new channel as hidden", checked=values.get("hidden") == "yes")
    else:
        accounts = state.publishing.account_status()["accounts"]
        saved_account = next((account.get("username", "") for account in accounts if account["id"] == service), "")
        destination = (_input("target", "Steam AppID", values.get("target", ""), required=not catalog)
                       + _input("depot", "Steam DepotID", values.get("depot", ""))
                       + _input("username", "Steam account name", values.get("username", saved_account)))
        if catalog:
            destination = _select("app_choice", "Steam apps", catalog, optional=True, empty_label="Use the AppID below") + destination
        if api_key_saved(state.publishing):
            destination += _button("Find Steam apps", "catalog")
        destination += branch
        advanced = (_input("extra_depots", "Additional Steam depot IDs", values.get("extra_depots", ""), required=False,
                           hint="Separate IDs with commas.") +
                    '<label>Depot archive mappings<small>Enter one DEPOT_ID=archive.zip per line, including the primary depot.</small>'
                    '<textarea name="depot_assets" rows="3" maxlength="1500">' + _escape(values.get("depot_assets", "")) + '</textarea></label>')
    prerelease = values.get("prerelease") == "yes"
    archive = _input("asset", "Release archive filename or pattern", values.get("asset", ""), required=False,
                     hint="Use {tag} to follow versioned filenames, or leave blank to choose an archive later.")
    if release:
        tag, archives = release
        archive = _notice(f"Archives in {tag}" if archives else f"{tag} has no supported build archives.") + _release_picker(
            tag, archives, values.get("asset", "")) + archive
    fields = (track + destination + archive + _checkbox("prerelease", "Track GitHub prereleases", checked=prerelease) +
              _button("Find release archives", "releases") + _disclose("Advanced destination settings", advanced,
                                                                      opened=bool(values.get("extra_depots"))) +
              _button("Save and link destination", "create", primary=True))
    content += _form(state, fields, group=group_id, service=service) + '</section>'
    return _document(state, page_style, title, content, project_href(group_id))


def _document(state, page_style: str, title: str, content: str, back: str) -> str:
    return render_document(title=title, style=page_style + _STYLE + _STYLE_SETUP, navigation=state.navigation("publishing"),
                           header='<header class="dashboard-header"><h1>' + title + '</h1><a class="refresh-link" href="' +
                           back + '">Back to publishing</a></header>',
                           content='<div class="publishing publishing-setup">' + content + '</div>', footer="")


def action(state, page_style: str, values: dict[str, str]) -> tuple[str, str]:
    step = values.get("step")
    group_id = identifier(values["group"]) if values.get("group") else ""
    if step == "import":
        if values.keys() - {"step", "group", "github_repository"} or "gh" not in state.features().tools:
            raise ValueError("Invalid GitHub import")
        repository = values.get("github_repository", "")
        try:
            repo = state.git_settings.github_repository_info(github_repository(repository))
            group = import_github_group(state.publishing, repo["name"], repo["id"], repo["private"], group_id=group_id)
        except (DiscoveryError, RolloutError) as exc:
            error = str(exc)
        except (OSError, RuntimeError, ValueError):
            error = "Could not read the GitHub repository. Check the VM’s GitHub login and repository access, then try again."
        else:
            return "", project_href(group["id"])
        return render_import(state, page_style, group=group_id, repository=repository, error=error), ""
    service = values.get("provider", "")
    if step not in {"catalog", "releases", "link", "create"} or service not in _STOREFRONTS or service not in state.features().tools:
        raise ValueError("Invalid destination action")
    group = github_group(state.publishing, group_id)
    if any(len(value) > (1500 if key == "depot_assets" else 512) for key, value in values.items()):
        raise ValueError("Invalid destination field length")
    # Normalize picker selections before any rerender so the draft survives
    # subsequent lookups and validation failures.
    for choice, field in (("game_choice", "game"), ("app_choice", "target"), ("asset_choice", "asset")):
        if selected := values.get(choice):
            values[field] = selected
    if any(values[key] != "yes" for key in {"prerelease", "hidden"} & values.keys()):
        raise ValueError("Invalid destination option")
    try:
        if step == "catalog":
            catalog = list_itch_games(state.publishing) if service == "butler" else partner_apps(state.publishing)
            notice = "" if catalog else "The storefront returned no projects. Enter the game address or AppID directly."
            return render_destination(state, page_style, group, service, values, catalog=catalog, error=notice), ""
        if step == "releases":
            release = release_choices(state.publishing.home, group["github_repository"], private=group["github_private"],
                                      prerelease=values.get("prerelease") == "yes")
            return render_destination(state, page_style, group, service, values, release=release), ""
        if step == "link":
            if not values.get("existing"):
                raise RolloutError("Select a saved destination to link.")
            link_github_destination(state.publishing, group_id, service, values.get("track", ""), values.get("branch", ""),
                                    existing=identifier(values["existing"]))
        else:
            destination = (itch_game(values.get("game", "")) + ":" + values.get("channel", "").strip()
                           if service == "butler" else values.get("target", "").strip())
            link_github_destination(state.publishing, group_id, service, values.get("track", ""), values.get("branch", ""),
                                    storefront_target=destination, depot=values.get("depot", "").strip(),
                                    username=values.get("username", "").strip(), asset=values.get("asset", "").strip(),
                                    prerelease=values.get("prerelease") == "yes",
                                    extra_depots=values.get("extra_depots", "") if service == "steamcmd" else "",
                                    depot_assets=values.get("depot_assets", "") if service == "steamcmd" else "",
                                    hidden=service == "butler" and values.get("hidden") == "yes")
        return "", project_href(group_id)
    except ReleasePending:
        error = "GitHub has no published release on the selected track. You can enter the planned archive filename."
    except (DiscoveryError, RolloutError, ReleaseImportError) as exc:
        error = str(exc)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        error = ("Could not list apps. Check the Steamworks publisher key in Accounts." if step == "catalog" and service == "steamcmd"
                 else "Could not save the destination. Check the track, storefront identifiers, and archive filename.")
    return render_destination(state, page_style, group, service, values, error=error), ""
