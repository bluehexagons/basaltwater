"""Set up GitHub release roles and storefronts together."""

from __future__ import annotations

import json
import re

from common.service_tools.web_panel_credentials import GITHUB_SIGN_IN_LINK
from common.service_tools.web_panel_publishing import _escape, _hidden, _input, _panel, _select
from common.service_tools.web_panel_publishing_import import _button, _notice
from common.service_tools.web_panel_publishing_navigation import record_href
from common.service_tools.web_panel_publishing_workflow import href
from lib.publishing_github import GitHubSignInRequired, ReleaseImportError, RepositoryFileMissing, suggest_asset_pattern
from lib.publishing_plan import parse_plan, read_plan, review_plan
from lib.publishing_platforms import archive_role
from lib.publishing_project_import import list_itch_games
from lib.publishing_release_workflow import release_catalog
from lib.publishing_rollouts import EDITIONS, RolloutError
from lib.publishing_steam import partner_apps
from lib.publishing_store import digest

PLATFORMS = {"web": "Browser play", "windows": "Windows", "linux": "Linux", "mac": "macOS", "android": "Android"}
ROLES = {prefix + key: label for prefix in ("", "demo-") for key, label in PLATFORMS.items()}
FIELDS = {"itch_live", "itch_test", "itch_demo", "itch_demo_test", "steam_full", "steam_demo",
          "beta_full", "beta_demo"} | {"role_" + role for role in ROLES} | {"depot_" + role for role in ROLES if not role.endswith("web")}


def _latest(state, group: dict, tag: str = "") -> tuple:
    releases = release_catalog(state.publishing, group["id"], tag)
    if recent := [item for item in releases if item[2]]:
        return next((item for item in recent if not item[1]), recent[0])
    raise RolloutError("Publish a GitHub release with build archives or add a publishing plan to the repository.")


def _tracks(values: dict, tag: str, archives: dict) -> list[dict]:
    builds, channels, steam = {}, {}, {}
    live, testing = values.get("itch_live", "").strip(), values.get("itch_test", "").strip()
    demo, demo_test = values.get("itch_demo", "").strip(), values.get("itch_demo_test", "").strip()
    if (testing or demo or demo_test) and not live:
        raise RolloutError("Enter the main itch.io project before adding separate demo or testing pages.")
    for edition in EDITIONS:
        depots = {}
        app = values.get("steam_" + edition, "").strip()
        beta = values.get("beta_" + edition, "").strip()
        if beta and not app:
            raise RolloutError("Enter a Steam app for each beta branch.")
        for role in ROLES:
            if role.startswith("demo-") != (edition == "demo"):
                continue
            file = values.get("role_" + role, "")
            depot = values.get("depot_" + role, "").strip()
            if depot and not (app and file):
                raise RolloutError("Choose an archive and Steam app for each depot you enter.")
            if not file:
                continue
            if file not in archives:
                raise RolloutError("An archive changed on GitHub. Open the latest release and review the files again.")
            builds[role] = {"edition": edition, "archive": suggest_asset_pattern(file, tag) or file}
            if live:
                channels[role] = role
            if depot:
                if depot in depots:
                    raise RolloutError("Each Steam depot can use one archive. Enter a different depot for each selected build.")
                depots[depot] = role
        if app:
            steam[edition] = {"app": app, "depots": depots, **({"testing_branch": beta} if beta else {})}
    if not (channels or steam):
        raise RolloutError("Connect itch.io or Steam and select the builds to publish.")
    plan = {"version": 2, "builds": builds, "steam": steam}
    if live:
        plan["itch"] = {"game": live, "channels": channels, "testing_game": testing,
                        "demo_game": demo, "demo_testing_game": demo_test}
    return parse_plan(json.dumps(plan).encode())


def _catalog(name: str, items: list[tuple[str, str]]) -> str:
    return '<datalist id="' + name + '">' + "".join(
        f'<option value="{_escape(key)}" label="{_escape(label)}"></option>' for key, label in items
    ) + "</datalist>" if items else ""


def _storefront_fields(values: dict, tools: frozenset[str], *, games=(), apps=()) -> str:
    html = ""
    if "butler" in tools:
        def game(key, label, hint=""):
            return _input(key, label, values.get(key, ""), required=False, hint=hint, suggestions="quick-itch-games" if games else "")

        itch = game("itch_live", "Public itch.io project", "Game URL or owner/game") + game("itch_test", "Restricted testing project")
        open_demo = " open" if values.get("itch_demo") or values.get("itch_demo_test") else ""
        itch += (f'<details{open_demo}><summary>Use separate pages for the demo</summary>' + game("itch_demo", "Public demo project") +
                 game("itch_demo_test", "Restricted demo testing project") + '</details>')
        itch += _catalog("quick-itch-games", [(item["game"], item["title"]) for item in games])
        itch += _button("Find my itch.io projects", "quick-itch-catalog")
        html += _panel("itch.io", '<div class="publishing-form">' + itch + "</div>")
    if "steamcmd" in tools:
        fields = ""
        for edition, label in EDITIONS.items():
            fields += _input("steam_" + edition, label + " AppID", values.get("steam_" + edition, ""), required=False,
                             suggestions="quick-steam-apps" if apps else "")
            fields += _input("beta_" + edition, label + " beta branch", values.get("beta_" + edition, ""), required=False)
        html += _panel("Steam", '<p>Use the signed-in Steam build account. <a href="/publishing?view=accounts#account-steamcmd">Open publishing accounts</a></p>'
                       '<div class="publishing-form">' + fields + _catalog("quick-steam-apps", apps) +
                       _button("Find my Steam apps", "quick-steam-catalog") + "</div>")
    return html


def render_manual(state, group: dict, values: dict, form, *, error: str = "", games=(), apps=()) -> str:
    message = _notice(error, error=True) if error else ""
    try:
        tag, _, assets = _latest(state, group, values.get("tag", ""))
    except GitHubSignInRequired as exc:
        return message + _notice(str(exc), error=True) + '<p>' + GITHUB_SIGN_IN_LINK + ' to load release files.</p>'
    except (ReleaseImportError, RolloutError) as exc:
        return message + _notice(str(exc), error=True)
    for role in ROLES:
        previous = values.get("role_" + role)
        if previous and previous not in assets:
            message += _notice("A selected archive is no longer available. Choose its replacement.", error=True)
            break
    displayed = sorted(assets, key=str.casefold)
    options = [(name, name) for name in displayed]
    tools = state.features().tools
    fields = ""
    for edition, label in EDITIONS.items():
        visible, optional = "", ""
        for role, platform in ROLES.items():
            if role.startswith("demo-") != (edition == "demo"):
                continue
            suggested = [name for name in displayed if archive_role(name) == role]
            selected = values.get("role_" + role, suggested[0] if len(suggested) == 1 else "")
            row = '<div class="release-setup-row">' + _select("role_" + role, label + " · " + platform, options,
                                                            optional=True, empty_label="Skip this build", selected=selected)
            if len(suggested) > 1:
                row += '<small>More than one match</small>'
            if "steamcmd" in tools and not role.endswith("web"):
                row += _input("depot_" + role, label + " · " + platform + " Steam depot", values.get("depot_" + role, ""), required=False)
            row += '</div>'
            if suggested or selected or values.get("depot_" + role):
                visible += row
            else:
                optional += row
        if optional:
            visible += '<details><summary>Add another ' + ("demo" if edition == "demo" else "full-game") + ' build</summary>' + optional + '</details>'
        fields += _panel(label + " archive roles", visible)
    content = (_storefront_fields(values, tools, games=games, apps=apps) +
               '<p>Archive suggestions from <strong>' + _escape(tag) + '</strong>.</p>' + fields)
    return message + form(state, _hidden("tag", tag) + content + _button("Review publishing setup", "quick-review", primary=True),
                          group=group["id"])


def action(state, group: dict, values: dict, form, document, render_plan) -> tuple[str, str]:
    def page(content):
        return document("Set up publishing", content, record_href("publishing-project-" + group["id"])), ""

    step = values["step"]
    tools = state.features().tools
    if step == "quick-open":
        try:
            _, tracks = read_plan(state.publishing, group["id"])
        except RepositoryFileMissing:
            return page(render_manual(state, group, {}, form))
        except GitHubSignInRequired as exc:
            return page(_notice(str(exc), error=True) + '<p>' + GITHUB_SIGN_IN_LINK + ' to check the repository setup.</p>')
        except (ReleaseImportError, RolloutError) as exc:
            return page(render_manual(state, group, {}, form, error=str(exc)))
        try:
            review = review_plan(state.publishing, group, tracks, tools)
        except RolloutError as exc:
            return render_plan(group, tracks=tracks, error=str(exc)), ""
        return render_plan(group, tracks=tracks, review=review), ""

    if step == "quick-edit":
        return page(render_manual(state, group, values, form))
    if step in {"quick-itch-catalog", "quick-steam-catalog"}:
        service = "butler" if step == "quick-itch-catalog" else "steamcmd"
        if service not in tools:
            raise ValueError("Publishing tool unavailable")
        try:
            if service == "butler":
                games = list_itch_games(state.publishing)
                if games:
                    return page(render_manual(state, group, values, form, games=games))
            else:
                apps = partner_apps(state.publishing)
                if apps:
                    return page(render_manual(state, group, values, form, apps=apps))
        except (OSError, RuntimeError, ValueError):
            return page(render_manual(state, group, values, form,
                                      error="Could not list storefront projects. Check Accounts or enter their addresses or AppIDs."))
        return page(render_manual(state, group, values, form, error="The storefront returned no projects. Enter an address or AppID."))
    try:
        tag, _, archives = _latest(state, group, values.get("tag", ""))
        tracks = _tracks(values, tag, archives)
        selected = {key: archives[filename] for key, filename in values.items() if key.startswith("role_") and filename}
        archive_review = digest([tag, selected])
        supplied = values.get("plan_review", "")
        if step == "quick-save":
            if not re.fullmatch(r"[0-9a-f]{64}\.[0-9a-f]{64}", supplied) or supplied.split(".")[0] != archive_review:
                raise RolloutError("A reviewed archive changed. Check the current files and review setup again.")
        reviewed = review_plan(state.publishing, group, tracks, tools, expected=supplied.partition(".")[2])
    except (ReleaseImportError, RolloutError, ValueError) as exc:
        return page(render_manual(state, group, values, form, error=str(exc)))
    if step == "quick-save":
        return "", href(group["id"])
    rows = ""
    for track in tracks:
        destinations = [(item["target"], item["archive"]) for item in track["itch"]]
        if steam := track["steam"]:
            destinations.extend((f'Steam App {steam["app"]} · {steam["branch"]} · Depot {depot}', archive)
                                for depot, archive in steam["depots"].items())
        entries = "".join(f'<li>{_escape(destination)} · <code>{_escape(archive)}</code></li>' for destination, archive in destinations)
        rows += '<li><strong>' + _escape(track["name"].replace("Default", "Live")) + '</strong><ul>' + entries + '</ul></li>'
    saved = "".join(_hidden(key, value) for key, value in values.items() if key in FIELDS)
    return page(_panel("Review storefront setup", '<ul>' + rows + '</ul>' + form(
        state, saved + _hidden("tag", tag) + _hidden("plan_review", archive_review + "." + reviewed) +
        _button("Save and open releases", "quick-save", primary=True) + _button("Edit selections", "quick-edit"),
        group=group["id"])))
