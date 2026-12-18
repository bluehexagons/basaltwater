"""Review a Git checkout or completed ZIP source and its storefronts."""

from __future__ import annotations

from common.service_tools.web_panel_publishing_branches import policy_label, version_fields
from common.service_tools.web_panel_publishing_components import (
    _catalog, _disclose, _escape, _hidden, _input, _link, _panel,
)
from common.service_tools.web_panel_publishing_import import _button, _notice, _safe_address
from common.service_tools.web_panel_publishing_layout import STYLE, render_screen
from common.service_tools.web_panel_publishing_workflow import href
from lib.publishing_project_import import list_itch_games
from lib.publishing_steam import partner_apps, testing_branches
from lib.diagnostic_redaction import redact_diagnostic_text
from lib.publishing_git_project import git_project_stages, review_git_project
from lib.publishing_rollouts import RolloutError, git_build_source

ACTION = "/actions/publishing/git-project"
FIELDS = {"step", "location", "title", "archive_root", "itch_live", "itch_test", "channel", "app", "depot", "beta",
          "username", "revision", "version_branch", "stable_line"}


def render(state, style: str, values: dict | None = None, *, plan: dict | None = None, error: str = "",
           games=(), apps=(), branches=()) -> str:
    tools = state.features().tools
    values = values or {}
    fields = _hidden("csrf", state.csrf_token)
    if error:
        fields += _notice(error, error=True)
    if plan:
        title = "Review Git project"
        fields += _hidden("revision", plan["revision"]) + "".join(_hidden(key, value) for key, value in values.items())
        source = _escape(plan["git_source"]) + (" · " + _escape(plan["archive_root"]) if plan["archive_root"] else "")
        fields += _panel(plan["title"], f'<p>{source}</p>')
        for stage, address, branch in git_project_stages(plan["targets"], plan["app"], plan["beta"]):
            if stage == "itch.io" and not address:
                continue
            detail = '<p>itch.io · ' + _escape(address) + '</p>' if address else ""
            if branch:
                detail += (f'<p>Steam App {plan["app"]} · Depot {plan["depot"]} · ' +
                           _escape(branch) + ' · ' + _escape(plan["username"]) + '</p>')
                if stage == ("Testing" if plan["beta"] else "Default") and plan.get("version_branch"):
                    detail += '<p>Version branch · ' + _escape(policy_label(plan)) + '</p>'
            fields += _panel(stage, detail or '<p>No Testing stage. Edit selections to add a restricted page or beta branch.</p>')
        fields += ('<p>Saving connects these destinations. You’ll review the build before uploading.</p>'
                   '<div class="publishing-flow-actions">' + _button("Save and open releases", "save", primary=True) +
                   _button("Edit selections", "edit") + '</div>')
    else:
        title = "Import from Git"

        fields += '<button type="submit" name="step" value="review" hidden></button>'

        def field(key, label, hint="", default=""):
            choices = "git-games" if games and key.startswith("itch_") else "git-apps" if apps and key == "app" else (
                "git-betas" if branches and key == "beta" else "")
            return _input(key, label, values.get(key, default), hint=hint, required=key == "location", suggestions=choices)

        fields += _panel("Git source", '<p>Publish one finished build from any Git host. The panel does not clone or compile code.</p>'
                         '<div class="publishing-form">' +
                         field("location", "Git checkout or repository URL", "Absolute path on this VM or an HTTPS URL without credentials.") +
                         field("archive_root", "Completed ZIP directory", "Required for a URL. Leave blank for a local export.") +
                         field("title", "Project name", "Defaults to the repository name.") + '</div>')
        if "butler" in tools:
            fields += _panel("itch.io", '<div class="publishing-form">' +
                             field("itch_live", "Public project", "Game URL or owner/game for Default") +
                             field("itch_test", "Restricted testing project", "Separate page for testers. Leave blank to give your public itch.io page its own step.") +
                             field("channel", "Channel", "Use the same channel on both pages.", "windows") +
                             _catalog("git-games", [(item["game"], item["title"]) for item in games]) +
                             _button("Find my itch.io projects", "games") + '</div>' +
                             ('<p role="status">Choose a project in either project field.</p>' if games else ""))
        if "steamcmd" in tools:
            steam = ('<div class="publishing-form">' + field("app", "Steam AppID") + field("depot", "Depot ID") +
                     field("beta", "Testing beta branch") + field("username", "Steam build account", "Defaults to the saved account.") +
                     _catalog("git-apps", apps) + _catalog("git-betas", branches) + version_fields(values) +
                     '</div><div class="publishing-flow-actions">' + _button("Find my Steam apps", "apps") +
                     _button("Find beta branches", "branches") + '</div>')
            if apps or branches:
                steam += '<p role="status">' + ("Choose a Steam app in the AppID field." if apps else
                          "Available betas · " + _escape(", ".join(key for key, _ in branches))) + '</p>'
            fields += _disclose("Publish to Steam", steam, opened=bool(apps or branches) or "butler" not in tools or any(
                values.get(key) for key in ("app", "depot", "beta", "username", "version_branch", "stable_line")))
        fields += '<div>' + _button("Review publishing setup", "review", primary=True) + '</div>'
    content = ('<p>' + _link("Projects") + '</p>' +
               f'<form class="publishing-flow" method="post" action="{ACTION}">' + fields + '</form>')
    return render_screen(state, style + STYLE, title, "git-import", content, steam="steamcmd" in tools)


def action(state, style: str, values: dict[str, str]) -> tuple[str, str]:
    values = values.copy()
    step = values.pop("step", "")
    expected = values.pop("revision", "")
    if step not in {"review", "edit", "save", "apps", "games", "branches"} or (step == "save" and not expected):
        raise ValueError("Invalid Git import")
    clean = {key: _safe_address(value) if len(value) <= 512 and redact_diagnostic_text(value) == value else ""
             for key, value in values.items()}
    if clean != values:
        return render(state, style, clean, error="Use short, credential-free addresses and plain names."), ""
    if step in {"apps", "games", "branches"}:
        if ("butler" if step == "games" else "steamcmd") not in state.features().tools:
            raise ValueError("Publishing tool unavailable")
        try:
            lookup = {"apps": partner_apps, "games": list_itch_games,
                      "branches": lambda manager: testing_branches(manager, clean.get("app", ""))}
            choices = lookup[step](state.publishing)
            if choices:
                return render(state, style, clean, **{step: choices}), ""
            error = "No matching entries found. Enter the destination manually."
        except (OSError, RuntimeError, ValueError):
            error = "Check the storefront account and AppID or enter the destination manually."
        return render(state, style, clean, error=error), ""
    if step == "edit":
        return render(state, style, clean), ""
    try:
        plan = review_git_project(state.publishing, clean, state.features().tools, expected=expected if step == "save" else "")
    except RolloutError as exc:
        return render(state, style, clean, error=str(exc)), ""
    except (OSError, ValueError):
        return render(state, style, clean, error="Check the source directory, project manifest and storefront details."), ""
    if step == "save":
        state.publishing_build_status.request([git_build_source(plan)], partial=True)
        return "", href(plan["id"])
    return render(state, style, clean, plan=plan), ""
