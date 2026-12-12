"""Import an itch.io destination through the publishing panel."""

from __future__ import annotations

import subprocess

from common.service_tools.web_panel_credentials import GITHUB_SIGN_IN_LINK
from common.service_tools.web_panel_publishing_components import (
    _checkbox, _disclose, _escape, _fieldset, _github_repository_field, _hidden, _input,
    _itch_channel_help, _link, _screen_intro, _select,
)
from common.service_tools.web_panel_publishing_destinations import IMPORT_PATH
from common.service_tools.web_panel_publishing_layout import render_screen
from lib.publishing import DestinationExists, target
from lib.publishing_archive import archive_directory
from lib.publishing_artifacts import checked_directory
from lib.publishing_github import (
    GitHubSignInRequired, ReleaseImportError, ReleasePending, release_asset_pattern, release_choices, suggest_asset_pattern,
    workflow_filename,
)
from lib.publishing_itch import list_channels
from lib.publishing_project_import import (
    DiscoveryError, github_repository, gogs_default_branch, gogs_repository, itch_game, list_itch_games,
)
from lib.publishing_release_storage import archive_default, release_mount
from lib.publishing_store import identifier, safe_text

ACTION = "/actions/publishing/import"
ID_CHANGED = "The suggested destination ID changed. Review the destination again."
OPTIONS = {"hidden", "github_private", "github_prerelease", "github_unwrap"}
SETTINGS = {"game", "title", "id", "channel", "github_repository", "github_workflow", "github_asset", "github_storage",
            "gogs_repository", "archive_root", "build_root", "repository", *OPTIONS}
FIELDS = {"step", "game_choice", "channel_choice", "asset_choice", "suggested_id", *SETTINGS}


def _button(label: str, step: str, *, primary: bool = False) -> str:
    style = "primary" if primary else "secondary"
    return (f'<button class="publishing-button {style}" type="submit" name="step" value="{step}"'
            f'{"" if primary else " formnovalidate"}>{label}</button>')


def _form(state, content: str) -> str:
    return f'<form class="publishing-form" method="post" action="{ACTION}">' + _hidden("csrf", state.csrf_token) + content + "</form>"


def _notice(message: str, *, error: bool = False) -> str:
    return ('<p class="status failed" role="alert" tabindex="-1" autofocus>' if error else '<p class="status" role="status">') + _escape(message) + '</p>'


def _safe_address(value: str) -> str:
    if any(character in value for character in "@?#%"):
        return ""
    return value[:512]


def _start(state, *, games: list | None = None, address: str = "", error: str = "") -> str:
    content = '<section class="publishing-card"><h2>Choose an itch.io project</h2>'
    if error:
        content += _notice(error, error=True)
    if games:
        choices = [("", "Select a project")]
        choices.extend((game["game"] + "|" + game["title"], game["title"] + " · " + game["game"] + (" · Unpublished" if game["unpublished"] else ""))
                       for game in games)
        content += _form(state, _select("game_choice", "Projects you can edit", choices) +
                         _button("Continue with this project", "choose", primary=True))
    else:
        if games == []:
            content += _notice("itch.io returned no editable projects with a standard game URL.")
        content += _form(state, _button("Find my itch.io projects", "catalog") +
                         '<p class="publishing-muted">Listing projects uses the account API key saved in '
                         + _link("Accounts", "accounts") + '.</p>')
    content += _form(state, _input("game", "itch.io game URL or owner/game", _safe_address(address), hint="You can paste the game URL with any saved Butler login.") +
                     _button("Continue with this address", "choose", primary=True))
    return content + '</section>'


def _picker(name: str, label: str, choices: list[str]) -> str:
    return _select(name, label, [(value, value) for value in choices], optional=True) if choices else ""


def _release_picker(tag: str, names: list[str], saved: str) -> str:
    choices = []
    for name in names:
        if pattern := suggest_asset_pattern(name, tag):
            choices.append((pattern, name + " · Follow " + pattern))
        choices.append((name, name + " · Exact filename"))
    if not names or names == [saved] and len(choices) == 1:
        return ""
    return _select("asset_choice", "Archives in this release", choices, optional=True, empty_label="Use the filename below")


def _channels(channels: list[dict]) -> str:
    if not channels:
        return _notice("Butler found no usable channels. Enter the name for the first upload.")
    content = '<ul class="publishing-import-list" aria-label="Reported itch.io channels">'
    for channel in channels:
        builds = []
        for key, label in (("head", "Current"), ("pending", "Pending")):
            if build := channel.get(key):
                detail = (" · " + build["version"] if build["version"] else "") + " · #" + str(build["id"])
                builds.append(label + detail + (" · " + build["state"] if build["state"] else ""))
        content += f'<li><strong>{_escape(channel["name"])}</strong><span>{_escape(" / ".join(builds) or "No build reported")}</span></li>'
    return content + '</ul>'


def _configure(state, values: dict[str, str], *, channels: list | None = None, release: tuple[str, list] | None = None,
               notice: str = "", error: str = "", existing: str = "", reconnect_github: bool = False) -> str:
    game = values["game"]
    fields = _hidden("game", game)
    channel_names = [channel["name"] for channel in channels or []]
    choices = _picker("channel_choice", "Existing itch.io channel", channel_names) if len(channel_names) > 1 else ""
    destination = (_input("title", "Project name", values.get("title", ""), required=False) + choices +
                   _input("channel", "itch.io channel name", values.get("channel", ""), required=not choices,
                          hint="For example, web for browser play or windows for a download." if not choices
                          else "Used when no existing channel is selected.") +
                   _itch_channel_help())
    if channels is not None:
        destination += _channels(channels)
    fields += _fieldset("Destination", destination)
    github = (_github_repository_field(_safe_address(values.get("github_repository", "")), browse="gh" in state.features().tools) +
              (_hidden("github_private", "yes") if values.get("github_private") == "yes" else "") +
              _button("Find release archives", "github") +
              (_release_picker(*release, values.get("github_asset", "")) if release else "") +
              _input("github_asset", "Release asset filename", values.get("github_asset", ""), required=False,
                     hint="Use a ZIP or tar.gz filename. A {tag} or {version} placeholder follows future release names."))
    if release:
        tag, names = release
        label = f"Found {len(names)} usable {'archive' if len(names) == 1 else 'archives'} in {tag}."
        github += '<p class="publishing-import-wide">' + _escape(label if names else f"{tag} has no release archives this VM can prepare.") + "</p>"
    fields += _fieldset("GitHub releases", github)
    advanced = (_fieldset("Channel settings", _input("id", "Destination ID", values.get("id", ""), required=False,
                                                    hint="Leave blank to generate a unique ID from the game and channel.") +
                          _checkbox("hidden", "Create a new channel as hidden", checked=values.get("hidden") == "yes") +
                          _button("Check itch.io channels", "channels")) +
                _fieldset("GitHub options", _input("github_workflow", "GitHub Actions workflow", values.get("github_workflow", ""), required=False,
                                                    hint="Enter a filename such as release.yml, or leave blank to show all workflows.") +
                          _checkbox("github_prerelease", "Track prereleases", checked=values.get("github_prerelease") == "yes") +
                          _checkbox("github_unwrap", "Remove the outer archive folder", checked=values.get("github_unwrap") == "yes") +
                          _input("github_storage", "Archive storage mount", values.get("github_storage", ""), required=False,
                                 hint="Use an HDD or Samba mount path. A blank field uses local publishing storage.")))
    completed = (_input("gogs_repository", "Gogs repository URL", _safe_address(values.get("gogs_repository", "")), required=False,
                        hint="Optional. Link the builder’s repository or mirror.") +
                 _button("Check Gogs access", "gogs") +
                 _input("archive_root", "Shared ZIP directory", values.get("archive_root", ""), required=False,
                        hint="Directory where the builder delivers publishing-archive.json.") +
                 _input("build_root", "Completed export directory", values.get("build_root", ""), required=False) +
                 _input("repository", "Local project checkout", values.get("repository", ""), required=False,
                        hint="Use this for release writing or as the base directory for completed exports."))
    fields += _disclose("Advanced destination settings", advanced + _fieldset("Completed builds and Gogs", completed),
                       opened=bool(error or notice))
    existing_link = ('<p class="status" role="status">This itch.io channel is already configured. '
                     + _link("Open the saved destination", "destination", destination=existing) + '</p>') if existing else ""
    reconnect = '<p>' + GITHUB_SIGN_IN_LINK + ', then choose Find release archives again.</p>' if reconnect_github else ""
    return ('<section class="publishing-card"><h2>Configure ' + _escape(values.get("title") or game) + "</h2><p><code>" + _escape(game) +
            '</code> · <a href="' + IMPORT_PATH + '">Choose a different game</a></p>' +
            existing_link + (_notice(error, error=True) if error else _notice(notice) if notice else "") + reconnect +
            _form(state, fields + _button("Review destination", "review", primary=True)) + '</section>')


def _review(state, values: dict[str, str], suggested_id: str) -> str:
    destination = values["game"] + ":" + values["channel"]
    rows = [("itch.io channel", destination), ("Destination ID", values.get("id") or suggested_id)]
    if values["github_repository"]:
        track = "Prereleases" if values.get("github_prerelease") else "Stable releases"
        rows.extend([("GitHub repository", values["github_repository"]), ("Release track", track)])
        if values.get("github_workflow"):
            rows.append(("GitHub Actions workflow", values["github_workflow"]))
        rows.append(("Release asset", values.get("github_asset") or "Choose an archive when importing a specific tag"))
        rows.append(("Archive storage", values.get("github_storage") or "Local publishing storage"))
        if values.get("github_unwrap"):
            rows.append(("Unpacking", "Remove the outer archive folder"))
    if values.get("hidden"):
        rows.append(("New channel visibility", "Hidden"))
    for key, label in (("gogs_repository", "Gogs repository"), ("archive_root", "Shared ZIP directory"),
                       ("build_root", "Completed export directory"), ("repository", "Local checkout")):
        if values.get(key):
            rows.append((label, values[key]))
    facts = "".join(f'<div><dt>{label}</dt><dd>{_escape(value)}</dd></div>' for label, value in rows)
    fields = "".join(_hidden(key, value) for key, value in values.items())
    if suggested_id:
        fields += _hidden("suggested_id", suggested_id)
    return ('<section class="publishing-card"><h2>Review ' + _escape(values.get("title") or values["game"]) +
            '</h2><dl class="publishing-facts">' + facts + '</dl>' +
            '<p>You can prepare a build after saving. Uploads require separate approval.</p>' +
            _form(state, fields + _button("Save destination", "save", primary=True) +
                  _button("Edit settings", "edit")) + '</section>')


def render_import(state, page_style: str, content: str | None = None) -> str:
    style = """
.publishing-import .publishing-card { max-width: 62rem; margin-inline: auto; }
.publishing-import .publishing-fields { align-items: end; }
.publishing-import .publishing-fields > button { justify-self: start; }
.publishing-import .publishing-form > .publishing-disclosure { flex: 1 1 100%; }
.publishing-import .publishing-disclosure > fieldset { margin-bottom: 10px; }
.publishing-import .publishing-checkbox, .publishing-import-wide, .publishing-import-list { grid-column: 1 / -1; }
.publishing-import-list { margin: 0; padding: 0; list-style: none; max-height: 14rem; overflow: auto; }
.publishing-import-list li { display: flex; flex-wrap: wrap; gap: 4px 12px; padding: 5px 0; border-top: 1px solid var(--line); }
.publishing-import .publishing-facts dd { overflow-wrap: anywhere; }
"""
    intro = _screen_intro(_link("Back to projects"), "", [])
    return render_screen(state, page_style + style, "Add from itch.io", "project",
                              intro + '<div class="publishing-import">' + (_start(state) if content is None else content) + '</div>',
                              steam="steamcmd" in state.features().tools)


def _suggest_destination(manager, destination: str) -> tuple[str, str]:
    with manager.store.transaction() as db:
        destinations = dict(db.execute("SELECT id, json_extract(document, '$.target') FROM records WHERE kind='projects'"))
    for project_id, saved_target in destinations.items():
        if saved_target == destination:
            return "", project_id
    slug, channel = destination.split("/", 1)[1].split(":", 1)
    if slug[:80] not in destinations:
        return slug[:80], ""
    channel = channel[:78]
    base = slug[:79 - len(channel)] + "-" + channel
    candidate = base
    number = 2
    while candidate in destinations:
        suffix = f"-{number}"
        candidate = base[:80 - len(suffix)] + suffix
        number += 1
    return candidate, ""


def validate_destination_source(values: dict[str, str]) -> None:
    if values.get("title"):
        try:
            values["title"] = safe_text(values["title"].strip(), limit=160)
        except ValueError:
            raise DiscoveryError("Enter a project name of at most 160 characters.") from None
    github = values.setdefault("github_repository", "")
    if github:
        values["github_repository"] = github_repository(github)
        if values.get("github_workflow"):
            try:
                values["github_workflow"] = workflow_filename(values["github_workflow"].strip())
            except ValueError as exc:
                raise DiscoveryError(str(exc)) from None
        if values.get("github_asset"):
            try:
                release_asset_pattern(values["github_asset"])
            except ValueError:
                raise DiscoveryError("Enter a ZIP or tar.gz filename with optional {tag} or {version} placeholders.") from None
        if mount := values.get("github_storage"):
            try:
                values["github_storage"] = release_mount(safe_text(mount, limit=4096))
            except ValueError:
                raise DiscoveryError("Enter the absolute HDD or SMB mount path for GitHub archives.") from None
    elif any(values.get(key) for key in ("github_asset", "github_prerelease", "github_unwrap", "github_workflow", "github_attest")):
        raise DiscoveryError("Enter a GitHub repository to use release asset settings.")
    if values.get("gogs_repository"):
        values["gogs_repository"] = gogs_repository(values["gogs_repository"])
    if values.get("archive_root") and values.get("build_root"):
        raise DiscoveryError("Choose either a shared ZIP directory or a completed export directory.")
    for name, label, validate in (("archive_root", "shared ZIP directory", archive_directory),
                                  ("build_root", "completed export directory", checked_directory),
                                  ("repository", "local project checkout", checked_directory)):
        if values.get(name):
            try:
                values[name] = str(validate(safe_text(values[name], limit=4096)))
            except (ValueError, OSError):
                raise DiscoveryError(f"Check the {label} path.") from None
    if not any(values.get(key) for key in ("github_repository", "archive_root", "build_root", "repository")):
        raise DiscoveryError("Choose at least one build source. Use GitHub releases, a shared ZIP directory or a completed export.")


def import_action(state, values: dict[str, str]) -> tuple[str, str]:
    """Return the next view and its saved destination ID, if any."""
    manager = state.publishing
    step = values.pop("step", "")
    suggested_id = values.pop("suggested_id", "")
    if any(values.get(key, "") != "yes" for key in OPTIONS & values.keys()):
        raise ValueError("Invalid destination option")
    if step == "catalog":
        try:
            return _start(state, games=list_itch_games(manager)), ""
        except DiscoveryError as exc:
            return _start(state, error=str(exc)), ""
    choice = values.pop("game_choice", "")
    for picker, field in (("channel_choice", "channel"), ("asset_choice", "github_asset")):
        if selected := values.pop(picker, ""):
            values[field] = selected
    if step == "choose" and choice:
        values["game"], _, title = choice.partition("|")
        if title:
            try:
                values["title"] = safe_text(title, limit=160)
            except ValueError:
                pass
    try:
        values["game"] = itch_game(values.get("game", ""))
    except DiscoveryError as exc:
        return _start(state, address=values.get("game", "")[:300], error=str(exc)), ""

    game = values["game"]
    error = ""
    try:
        if step == "choose":
            with manager.store.transaction() as db:
                mount = archive_default(db)
            values["github_storage"] = mount
            values.setdefault("title", "")
        if step in {"choose", "channels"}:
            channels = list_channels(manager, game)
            if channels is None:
                raise DiscoveryError("Sign in to itch.io in Accounts to check channels, or enter the channel name.")
            if not values.get("channel") and len(channels) == 1:
                values["channel"] = channels[0]["name"]
            return _configure(state, values, channels=channels), ""
        if step == "github":
            repo = github_repository(values.get("github_repository", ""))
            values["github_repository"] = repo
            tag, archives = release_choices(manager.home, repo, private=values.get("github_private") == "yes",
                                            prerelease=values.get("github_prerelease") == "yes")
            if len(archives) == 1 and not values.get("github_asset"):
                values["github_asset"] = archives[0]
            return _configure(state, values, release=(tag, archives)), ""
        if step == "gogs":
            repo = gogs_repository(values.get("gogs_repository", ""))
            values["gogs_repository"] = repo
            branch = gogs_default_branch(manager.home, repo)
            return _configure(state, values, notice="Gogs repository is reachable." +
                              (" Default branch is " + branch + "." if branch else "")), ""
        if step == "edit":
            return _configure(state, values), ""
        if step not in {"review", "save"}:
            raise DiscoveryError("Select a project import action.")
        channel = values.get("channel", "").strip()
        try:
            destination = target(game + ":" + channel, "butler")
            project_id = identifier(values["id"]) if values.get("id") else ""
        except ValueError as exc:
            raise DiscoveryError(str(exc)) from None
        values["channel"] = channel
        if not project_id:
            available_id, existing = _suggest_destination(manager, destination)
            if existing:
                return _configure(state, values, existing=existing), ""
            if step == "save" and suggested_id != available_id:
                raise DiscoveryError(ID_CHANGED)
            suggested_id = available_id
        else:
            suggested_id = ""
        validate_destination_source(values)
        if step == "review":
            return _review(state, values, suggested_id), ""
        project_id = project_id or suggested_id
        manager.save_project(
            project_id, values.get("repository", ""), "butler", destination,
            hidden=values.get("hidden") == "yes", title=values.get("title", ""), create_only=True,
            github_repository=values["github_repository"], github_asset=values.get("github_asset", ""),
            github_storage=values.get("github_storage") if values["github_repository"] else None,
            github_prerelease=values.get("github_prerelease") == "yes", github_private=values.get("github_private") == "yes",
            github_unwrap=values.get("github_unwrap") == "yes", gogs_repository=values.get("gogs_repository", ""),
            archive_root=values.get("archive_root", ""), build_root=values.get("build_root", ""),
            github_workflow=values.get("github_workflow", ""),
        )
        return "", project_id
    except ReleasePending:
        error = "GitHub returned no published release on this track. You can enter the planned archive filename."
    except DestinationExists as exc:
        error = str(exc) if values.get("id") else ID_CHANGED
    except GitHubSignInRequired as exc:
        return _configure(state, values, error=str(exc), reconnect_github=True), ""
    except (DiscoveryError, ReleaseImportError) as exc:
        error = str(exc)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        error = ("Could not read the itch.io channels. Check your Butler sign-in or enter a channel name."
                 if step in {"choose", "channels"}
                 else "Could not configure this destination. Check the ID, channel, repository access, or build directories.")
    return _configure(state, values, error=error), ""
