"""Shared itch.io embed setup for release reviews and upload receipts."""

from __future__ import annotations

from common.service_tools.web_panel_publishing_components import _checkbox, _escape, _hidden, _status, _time
from common.service_tools.web_panel_publishing_playtest import itch_page
from lib.publishing_browser_play import setup_for


def setup_card(run, setups, form, *, rollout=""):
    setup = setup_for(run, setups)
    if not setup:
        return ""
    config = run["project_config"]
    game, _, channel = config["target"].partition(":")
    anchor = "browser-" + run["id"]
    page = _escape(itch_page(game))
    editor = "/publishing/itch-editor?run=" + _escape(run["id"])
    external = 'target="_blank" rel="noopener noreferrer"'
    steps = (
        f'<ol><li><a href="{editor}" {external}>Edit game on itch.io ↗</a> and set <strong>Kind of project</strong> '
        f'to <strong>HTML</strong>. If the dashboard opens, choose <strong>{_escape(game)}</strong> and select Edit game.</li>'
        f'<li>For <code>{_escape(channel)}</code>, check <strong>This file will be played in the browser</strong>.</li>'
        '<li>Choose an embed size or fullscreen launch and save changes.</li>'
        f'<li><a href="{page}" {external}>Play on itch.io ↗</a> and check that the game loads and the controls work.</li></ol>')
    fields = _hidden("run", run["id"]) + (_hidden("rollout", rollout) if rollout else "")
    fields += _checkbox("confirmation", "I played the game in my browser on " + game, required=True)
    confirmed = setup["confirmed"]
    if confirmed:
        version = " · " + _escape(confirmed["version"]) if confirmed["version"] else ""
        summary = (_status("Browser setup confirmed", "success") + " " + _escape(confirmed["by"]) +
                   version + " · " + _time(confirmed["at"]))
        if confirmed["run"] != run["id"]:
            summary += ' · Playtest this build'
            steps = ('<p>The page was set up earlier. Play this upload to check it still works.</p>'
                     f'<a href="{page}" {external}>Play on itch.io ↗</a>'
                     '<details><summary>Review browser settings</summary>' + steps + '</details>')
            steps += form("itch-browser-play", fields, "Confirm this build", fragment=anchor)
        return (f'<details id="{anchor}" data-publishing-card="{anchor}" class="publishing-disclosure"><summary>{summary}</summary>' +
                steps + '</details>')
    return (f'<section class="publishing-approval publishing-browser-play" id="{anchor}" aria-labelledby="{anchor}-title">'
            f'<h3 id="{anchor}-title">Set up browser play on itch.io</h3>'
            f'<p>Uploaded to <strong>{_escape(config["target"])}</strong>. Enable browser play once for this page.</p>' +
            steps + form("itch-browser-play", fields, "Confirm browser play", fragment=anchor, style="primary") +
            '<p class="publishing-muted">Confirmation saves a record in Basaltwater. Only the itch.io editor changes your game page.</p></section>')
