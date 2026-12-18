"""Set up GitHub release roles and storefronts together."""

from __future__ import annotations

import json
import re

from common.service_tools.web_panel_credentials import GITHUB_SIGN_IN_LINK
from common.service_tools.web_panel_publishing_branches import policy_label, version_fields
from lib.publishing_branches import previous_branch
from common.service_tools.web_panel_publishing_components import _catalog, _checkbox, _disclose, _escape, _hidden, _input, _panel, _select, _setup_steps
from common.service_tools.web_panel_publishing_import import _button, _notice, _safe_address
from common.service_tools.web_panel_publishing_layout import destination_row, rows
from common.service_tools.web_panel_publishing_navigation import record_href
from common.service_tools.web_panel_publishing_workflow import href
from lib.publishing_github import GitHubSignInRequired, ReleaseImportError, RepositoryFileMissing, suggest_asset_pattern
from lib.publishing_plan import parse_plan, read_plan, review_plan
from lib.publishing_platforms import archive_role
from lib.publishing_project_import import list_itch_games
from lib.publishing_release_workflow import release_catalog
from lib.publishing_rollouts import EDITIONS, RolloutError
from lib.publishing_steam import partner_apps, testing_branches
from lib.publishing_store import digest

PLATFORMS = {"web": "Browser play", "windows": "Windows", "linux": "Linux", "mac": "macOS", "android": "Android"}
ROLES = {prefix + key: label for prefix in ("", "demo-") for key, label in PLATFORMS.items()}
FIELDS = {"checklist", "username", "itch_live", "itch_test", "itch_demo", "itch_demo_test", "steam_full", "steam_demo",
          "version_branch_full", "version_branch_demo", "stable_line_full", "stable_line_demo",
          "beta_full", "beta_demo"} | {"include_" + role for role in ROLES} | {"role_" + role for role in ROLES} | {"depot_" + role for role in ROLES if not role.endswith("web")}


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
        policy = {key: values[key + "_" + edition].strip() for key in ("version_branch", "stable_line")
                  if values.get(key + "_" + edition, "").strip()}
        if policy and not app:
            raise RolloutError("Enter a Steam AppID for the version branches.")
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
            steam[edition] = {"app": app, "depots": depots, **policy, **({"testing_branch": beta} if beta else {})}
    if not (channels or steam):
        raise RolloutError("Connect itch.io or Steam and select the builds to publish.")
    plan = {"version": 2, "builds": builds, "steam": steam}
    if live:
        plan["itch"] = {"game": live, "channels": channels, "testing_game": testing,
                        "demo_game": demo, "demo_testing_game": demo_test}
    tracks = parse_plan(json.dumps(plan).encode())
    if testing or demo_test or any(item.get("testing_branch") for item in steam.values()):
        for edition, config in steam.items():
            if not config.get("testing_branch"):
                raise RolloutError(f"Add a Steam beta branch for {EDITIONS[edition]} so every Default build goes through Testing.")
        # Beside a Steam beta branch, channels without a testing page are published and checked first.
        for edition, page in (("full", testing), ("demo", demo_test or testing)):
            if live and not page and edition not in steam and any(item["edition"] == edition for item in builds.values()):
                raise RolloutError(f"Add a restricted itch.io testing project for {EDITIONS[edition]} so every Default build goes through Testing.")
    return tracks


def _storefront_fields(values: dict, tools: frozenset[str], *, games=(), apps=(), branches=None) -> str:
    branches = branches or {}
    html = ""
    if "butler" in tools:
        def game(key, label, hint=""):
            return _input(key, label, _safe_address(values.get(key, "")), required=False, hint=hint, suggestions="quick-itch-games" if games else "")

        itch = game("itch_live", "Public project", "Game URL or owner/game") + game("itch_test", "Restricted testing project", "Optional. A separate URL or owner/game for testers.")
        itch += _disclose("Use separate pages for the demo", '<div class="publishing-form publishing-setup-fields">' +
                          game("itch_demo", "Public demo project") + game("itch_demo_test", "Restricted demo testing project") + '</div>',
                          opened=bool(values.get("itch_demo") or values.get("itch_demo_test")))
        itch += _catalog("quick-itch-games", [(item["game"], item["title"]) for item in games])
        itch += '<div class="publishing-flow-actions">' + _button("Find my itch.io projects", "quick-itch-catalog")
        if games:
            itch += '<span role="status" class="publishing-muted">Type in a project field to see your itch.io projects.</span>'
        itch += '</div>'
        html += _panel("itch.io", '<p>Uploads to your public page reach players right away. Without a testing project, releases go to itch.io first, so you can check them there before Steam. To test privately, add a second page and restrict it on itch.io.</p><div class="publishing-form publishing-setup-fields">' + itch + "</div>")
    if "steamcmd" in tools:
        fields = ""
        for edition, label in EDITIONS.items():
            app = _input("steam_" + edition, label + " AppID", values.get("steam_" + edition, ""), required=False,
                             suggestions="quick-steam-apps" if apps else "")
            options = branches.get(edition, [])
            app += _input("beta_" + edition, label + " beta branch", values.get("beta_" + edition, ""), required=False,
                          suggestions="quick-branches-" + edition if options else "")
            app += _catalog("quick-branches-" + edition, options)
            app += version_fields(values, "_" + edition)
            app += '<div class="publishing-flow-actions">' + _button("Find " + label.lower() + " branches", "quick-branches-" + edition)
            if options:
                app += '<span role="status">Available betas · ' + _escape(", ".join(name for name, _ in options)) + '</span>'
            app += '</div>'
            fields += app if edition == "full" else _disclose(
                "Add a Steam demo", '<div class="publishing-form publishing-setup-fields">' + app + '</div>',
                opened=bool(values.get("steam_demo") or values.get("beta_demo")))
        fields += _input("username", "Steam build account", values.get("username", ""), required=False,
                         hint="Leave blank to use the saved account.")
        hint = '<span role="status" class="publishing-muted">Type in an AppID field to see your Steam apps.</span>' if apps else ''
        steam = ('<p>Default uses the default branch. Enter a beta branch for Testing and a depot for each Steam build below. <a href="/publishing?view=accounts#account-steamcmd" target="_blank" rel="noopener noreferrer">Open publishing accounts (new tab)</a></p>'
                       '<div class="publishing-form publishing-setup-fields">' + fields + _catalog("quick-steam-apps", apps) +
                       '<div class="publishing-flow-actions">' + _button("Find my Steam apps", "quick-steam-catalog") + hint + "</div></div>")
        opened = bool(apps or any(value for key, value in values.items() if key.startswith(("steam_", "beta_", "depot_", "username"))))
        html += ('<section class="publishing-card setup-steam">' + _disclose("Publish to Steam", steam, opened=opened) +
                 '</section>') if html else _panel("Steam", steam)
    return html


def _draft(values: dict) -> str:
    return "".join(_hidden(key, _safe_address(value) if key.startswith("itch_") else value)
                   for key, value in values.items() if key in FIELDS)


def render_manual(state, group: dict, values: dict, form, *, error: str = "", games=(), apps=(), branches=None) -> str:
    message = _notice(error, error=True) if error else ""
    try:
        tag, _, assets = _latest(state, group, values.get("tag", ""))
    except (ReleaseImportError, RolloutError) as exc:
        notice = _notice(str(exc), error=True)
        if isinstance(exc, GitHubSignInRequired):
            notice += '<p>' + GITHUB_SIGN_IN_LINK + ', then retry here.</p>'
        tag = values.get("tag", "")
        fields = _draft(values)
        if tag:
            notice += '<p>Retry with your selections for <strong>' + _escape(tag) + '</strong> or check them against the latest release.</p>'
            fields += _hidden("tag", tag)
        retry = form(state, fields + _button("Retry release lookup", "quick-edit", primary=True), group=group["id"])
        if tag:
            retry += form(state, _draft(values) + _button("Use latest release", "quick-edit"), group=group["id"])
        return notice + retry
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
            checked = values.get("include_" + role) == "yes" if values.get("checklist") else bool(selected)
            row = '<div class="publishing-form publishing-setup-fields release-setup-row">'
            row += _checkbox("include_" + role, platform, checked=checked)
            row += _select("role_" + role, platform + " archive", options, optional=True,
                           empty_label="Choose an archive", selected=selected)
            if "steamcmd" in tools and not role.endswith("web"):
                row += _input("depot_" + role, platform + " Steam depot", values.get("depot_" + role, ""), required=False)
            if len(suggested) > 1:
                row += '<small class="publishing-wide">More than one match. Choose the archive to publish.</small>'
            row += '</div>'
            if checked or suggested or selected or values.get("depot_" + role):
                visible += row
            else:
                optional += row
        if not visible and edition == "demo":
            fields += _disclose("Add demo builds", optional)
            continue
        if optional:
            visible += _disclose("Add another build" if visible else "Choose builds", optional, opened=not visible)
        fields += '<fieldset class="publishing-setup-edition"><legend>' + label + '</legend>' + visible + '</fieldset>'
    releases_url = 'https://github.com/' + _escape(group["github_repository"]) + '/releases'
    content = (_setup_steps(2) + _storefront_fields(values, tools, games=games, apps=apps, branches=branches) + _panel("Build archives",
               '<p class="publishing-muted">Check the matches from <a target="_blank" rel="noopener noreferrer" href="' +
               releases_url + '">' + _escape(tag) + ' on GitHub (new tab)</a>. Check each platform to include, then confirm its archive.</p>' + fields))
    submit = '<button type="submit" name="step" value="quick-review" hidden></button>'
    form_body = submit + _hidden("checklist", "yes") + _hidden("tag", tag) + content + '<div>' + _button("Review publishing setup", "quick-review", primary=True) + '</div>'
    return message + form(state, form_body, group=group["id"], layout="publishing-flow")


def action(state, group: dict, values: dict, form, document, render_plan) -> tuple[str, str]:
    def page(content, *, title="Set up publishing"):
        return document(title, content, record_href("publishing-project-" + group["id"]), project=group), ""

    step = values["step"]
    tools = state.features().tools
    if step == "quick-open":
        try:
            _, tracks = read_plan(state.publishing, group["id"])
        except RepositoryFileMissing:
            return page(render_manual(state, group, {}, form))
        except GitHubSignInRequired as exc:
            return page(_notice(str(exc), error=True) + '<p>' + GITHUB_SIGN_IN_LINK + ' to check the repository setup.</p>' +
                        form(state, _button("Retry setup", "quick-open", primary=True), group=group["id"]))
        except (ReleaseImportError, RolloutError) as exc:
            return page(render_manual(state, group, {}, form, error=str(exc)))
        try:
            review = review_plan(state.publishing, group, tracks, tools)
        except RolloutError as exc:
            return render_plan(group, tracks=tracks, error=str(exc), setup=True), ""
        return render_plan(group, tracks=tracks, review=review, setup=True), ""

    if step == "quick-edit":
        return page(render_manual(state, group, values, form))
    if step in {"quick-branches-full", "quick-branches-demo"}:
        if "steamcmd" not in tools:
            raise ValueError("Publishing tool unavailable")
        edition = step.removeprefix("quick-branches-")
        try:
            choices = testing_branches(state.publishing, values.get("steam_" + edition, ""))
        except (OSError, ValueError, RuntimeError):
            return page(render_manual(state, group, values, form, error="Check the AppID and Steamworks API key, or enter a beta branch manually."))
        if not choices:
            return page(render_manual(state, group, values, form, error="No beta branches found. Create one in Steamworks to use Testing."))
        return page(render_manual(state, group, values, form, branches={edition: choices}))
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
        selected_values = values.copy()
        if values.get("checklist") == "yes":
            for role, label in ROLES.items():
                if values.get("include_" + role) != "yes":
                    selected_values.pop("role_" + role, None)
                    selected_values.pop("depot_" + role, None)
                elif not values.get("role_" + role):
                    raise RolloutError(f"Choose the {label} archive or uncheck that platform.")
        tracks = _tracks(selected_values, tag, archives)
        selected = {key: archives[filename] for key, filename in selected_values.items() if key.startswith("role_") and filename}
        archive_review = digest([tag, selected])
        supplied = values.get("plan_review", "")
        if step == "quick-save":
            if not re.fullmatch(r"[0-9a-f]{64}\.[0-9a-f]{64}", supplied) or supplied.split(".")[0] != archive_review:
                raise RolloutError("A reviewed archive changed. Check the current files and review setup again.")
        reviewed = review_plan(state.publishing, group, tracks, tools, steam_username=values.get("username", ""),
                               expected=supplied.partition(".")[2])
    except (ReleaseImportError, RolloutError, ValueError) as exc:
        return page(render_manual(state, group, values, form, error=str(exc)))
    if step == "quick-save":
        return "", href(group["id"], tag=tag)
    audiences = {"itch.io first": "", "Testing": "", "Default": ""}
    for track in tracks:
        destinations = [(item["target"], item["archive"]) for item in track["itch"]]
        if steam := track["steam"]:
            destinations.extend((f'Steam App {steam["app"]} · {steam["branch"]} · Depot {depot}', archive)
                                for depot, archive in steam["depots"].items())
            if steam.get("version_branch"):
                destinations.append(("Steam version branch", policy_label(steam, tag)))
            if kept := previous_branch(steam):
                destinations.append(("Steam previous release", kept))
        audience = next((name for name, suffix in (("itch.io first", "itch.io"), ("Testing", "Testing")) if track["name"].endswith(suffix)), "Default")
        audiences[audience] += "".join(destination_row(destination, archive, note=EDITIONS[track["edition"]])
                                       for destination, archive in destinations)
    saved = _draft(values)
    summary = ('<p>Based on <strong>' + _escape(tag) + '</strong>. Saving connects these destinations. '
               'You’ll approve uploads separately.</p><div class="publishing-setup-review">') + ''.join(
        '<div><h3>' + audience + '</h3>' + rows(items) + '</div>' for audience, items in audiences.items() if items) + '</div>'
    if not audiences["Testing"]:
        summary += '<p class="status">Default only. Edit selections and add a restricted page or beta branch to test first.</p>'
    return page(_setup_steps(3) + _panel("Storefronts and archives", summary) + form(state, saved + _hidden("tag", tag) + _hidden("plan_review", archive_review + "." + reviewed) +
                _button("Save and open releases", "quick-save", primary=True) + _button("Edit selections", "quick-edit"),
                group=group["id"], layout="publishing-flow-actions"), title="Review publishing setup")
