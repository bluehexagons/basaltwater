"""Review a Git checkout or completed ZIP source and its storefronts."""

from __future__ import annotations

from common.service_tools.web_panel_publishing_components import (
    _disclose, _escape, _hidden, _input, _link, _panel,
)
from common.service_tools.web_panel_publishing_import import _button, _notice, _safe_address
from common.service_tools.web_panel_publishing_layout import STYLE, render_screen
from common.service_tools.web_panel_publishing_workflow import href
from lib.diagnostic_redaction import redact_diagnostic_text
from lib.publishing_git_project import review_git_project
from lib.publishing_rollouts import RolloutError, git_build_source

ACTION = "/actions/publishing/git-project"
FIELDS = {"step", "location", "title", "archive_root", "itch_live", "itch_test", "channel", "app", "depot", "beta", "username", "revision"}


def render(state, style: str, values: dict | None = None, *, plan: dict | None = None, error: str = "") -> str:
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
        for stage, address, branch in zip(("Testing", "Default"), plan["targets"], (plan["beta"], "default")):
            detail = '<p>itch.io · ' + _escape(address) + '</p>' if address else ""
            if plan["app"] and branch:
                detail += (f'<p>Steam App {plan["app"]} · Depot {plan["depot"]} · ' +
                           _escape(branch) + ' · ' + _escape(plan["username"]) + '</p>')
            fields += _panel(stage, detail or '<p>No Testing stage. Edit selections to add a restricted page or beta branch.</p>')
        fields += ('<p>Saving connects these destinations. You’ll review the build before uploading.</p>'
                   '<div class="publishing-flow-actions">' + _button("Save and open releases", "save", primary=True) +
                   _button("Edit selections", "edit") + '</div>')
    else:
        title = "Import from Git"

        def field(key, label, hint="", default=""):
            return _input(key, label, values.get(key, default), hint=hint, required=key == "location")

        fields += _panel("Git source", '<p>Publish one finished build from any Git host. The panel does not clone or compile code.</p>'
                         '<div class="publishing-form">' +
                         field("location", "Git checkout or repository URL", "Absolute path on this VM or an HTTPS URL without credentials.") +
                         field("archive_root", "Completed ZIP directory", "Required for a URL. Leave blank for a local export.") +
                         field("title", "Project name", "Defaults to the repository name.") + '</div>')
        if "butler" in tools:
            fields += _panel("itch.io", '<div class="publishing-form">' +
                             field("itch_live", "Public project", "Game URL or owner/game for Default") +
                             field("itch_test", "Restricted testing project", "Separate page for testers") +
                             field("channel", "Channel", "Use the same channel on both pages.", "windows") + '</div>')
        if "steamcmd" in tools:
            steam = ('<div class="publishing-form">' + field("app", "Steam AppID") + field("depot", "Depot ID") +
                     field("beta", "Testing beta branch") + field("username", "Steam build account", "Defaults to the saved account.") + '</div>')
            fields += _disclose("Publish to Steam", steam, opened="butler" not in tools or any(
                values.get(key) for key in ("app", "depot", "beta", "username")))
        fields += '<div>' + _button("Review publishing setup", "review", primary=True) + '</div>'
    content = ('<p>' + _link("Projects") + '</p>' +
               f'<form class="publishing-flow" method="post" action="{ACTION}">' + fields + '</form>')
    return render_screen(state, style + STYLE, title, "git-import", content, steam="steamcmd" in tools)


def action(state, style: str, values: dict[str, str]) -> tuple[str, str]:
    values = values.copy()
    step = values.pop("step", "")
    expected = values.pop("revision", "")
    if step not in {"review", "edit", "save"} or (step == "save" and not expected):
        raise ValueError("Invalid Git import")
    clean = {key: _safe_address(value) if len(value) <= 512 and redact_diagnostic_text(value) == value else ""
             for key, value in values.items()}
    if clean != values:
        return render(state, style, clean, error="Use short, credential-free addresses and plain names."), ""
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
