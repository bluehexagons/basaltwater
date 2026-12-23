"""Shared HTML fields, links and record formatting for publishing screens."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone
import html
from urllib.parse import quote

from common.service_tools.web_panel_credentials import GITHUB_REPOSITORIES
from common.service_tools.web_panel_publishing_navigation import href, record_href
from lib.publishing.workflow import steam_depots
from lib.publishing.itch import rollout_channel_status
from lib.publishing.rollouts import SUCCESS


_PROVIDERS = {"butler": "itch.io", "steamcmd": "Steam"}


def _escape(value: object) -> str:
    return html.escape(str(value), quote=True)


def _input(name: str, label: str, value: str = "", *, kind: str = "text", required: bool = True, hint: str = "",
           suggestions: str = "", readonly: bool = False) -> str:
    help_text = '<small>' + _escape(hint) + '</small>' if hint else ""
    secret = ' autocomplete="off" spellcheck="false"' if kind == "password" else ""
    choices = f' list="{_escape(suggestions)}"' if suggestions else ""
    attributes = "readonly" if readonly else "required" if required else ""
    return f'<label><span>{_escape(label)}</span>{help_text}<input name="{name}" type="{kind}" value="{_escape(value)}" {attributes}{secret}{choices}></label>'


def _github_repository_field(value: str, *, browse: bool, required: bool = False, opened: bool = False,
                             submit: str = "") -> str:
    field = _input("github_repository", "GitHub repository", value, required=required, hint="Paste a GitHub URL or enter owner/repo.")
    if not browse:
        return field + submit
    if submit:
        field = '<div class="publishing-form github-manual">' + field + submit + '</div>'
    return f'''<div class="publishing-github-repository">{field}
<details class="publishing-disclosure" data-github-repository-picker="{GITHUB_REPOSITORIES}" hidden{" open" if opened else ""}>
<summary>Browse GitHub repositories</summary>
<div class="publishing-github-picker">
<label>Search repositories<input type="search" data-github-search autocomplete="off" disabled></label>
<label>Matching repositories<select size="5" data-github-results disabled></select></label>
<p data-github-results-status role="status"></p>
<div class="publishing-actions">
<button class="publishing-button primary" type="button" data-github-use disabled>Use selected repository</button>
<button class="publishing-button secondary" type="button" data-github-retry hidden>Reload repositories</button>
</div>
<a href="/credentials#github-token" target="_blank" rel="noopener">Manage GitHub sign-in in a new tab</a>
</div></details></div>'''


def _hidden(name: str, value: str) -> str:
    return f'<input type="hidden" name="{name}" value="{_escape(value)}">'


def _checkbox(name: str, label: str, *, required: bool = False, checked: bool = False) -> str:
    return f'<label class="publishing-checkbox"><input type="checkbox" name="{name}" value="yes" {"required" if required else ""} {"checked" if checked else ""}><span>{_escape(label)}</span></label>'


def _catalog(name: str, items: list[tuple[str, str]]) -> str:
    return '<datalist id="' + name + '">' + "".join(
        f'<option value="{_escape(key)}" label="{_escape(label)}"></option>' for key, label in items
    ) + "</datalist>" if items else ""


def _select(name: str, label: str, items: list[tuple[str, str]], *, optional: bool = False, selected: str = "",
            empty_label: str = "None") -> str:
    options = '<option value="">' + _escape(empty_label) + '</option>' if optional else ""
    options += "".join(f'<option value="{_escape(value)}"{" selected" if selected and value == selected else ""}>{_escape(text)}</option>'
                       for value, text in items)
    return f'<label>{_escape(label)}<select name="{name}" {"" if optional else "required"}>{options}</select></label>'


def _fieldset(legend: str, fields: str) -> str:
    return '<fieldset class="publishing-fields"><legend>' + _escape(legend) + '</legend>' + fields + '</fieldset>'


def _disclose(label: str, content: str, *, opened: bool = False) -> str:
    return f'<details class="publishing-disclosure"{" open" if opened else ""}><summary>{_escape(label)}</summary>{content}</details>' if content else ""


def _link(label: str, view: str = "projects", *, style: str = "", **selection: str) -> str:
    css = f' class="publishing-button {style}"' if style else ""
    return f'<a{css} href="{_escape(href(view, **selection))}">{_escape(label)}</a>'


def _setup_steps(current: int) -> str:
    return _journey(("Source", ""), ("Storefronts", ""), ("Review", ""), current=current)


def _journey(*steps: tuple[str, str], current: int = 0) -> str:
    items = ""
    for number, (title, note) in enumerate(steps, 1):
        active = ' aria-current="step"' if number == current else ""
        items += (f'<li{active}><strong>{_escape(title)}</strong>' +
                  (f'<span>{_escape(note)}</span>' if note else "") + '</li>')
    return '<ol class="publishing-journey">' + items + '</ol>'


def _panel(title: str, content: str) -> str:
    return f'<section class="publishing-card publishing-screen-card"><h2>{_escape(title)}</h2>{content}</section>'


def _screen_intro(back: str, context: str, actions: list[str]) -> str:
    return ('<div class="publishing-screen-intro"><p class="publishing-breadcrumb">' + back +
            (' <span aria-hidden="true">/</span> ' + context if context else "") + '</p>' +
            ('<div class="publishing-links">' + "".join(actions) + '</div>' if actions else "") + '</div>')


def _publishing_form(state, secure: bool):
    def form(action: str, fields: str, label: str, *, fragment: str = "", style: str = "secondary") -> str:
        if not secure:
            return ""
        # The browser carries this fragment through the panel's 303 redirect.
        url = "/actions/publishing/" + action + ("#" + fragment if fragment else "")
        return ('<form class="publishing-form" method="post" action="' + _escape(url) + '">' + _hidden("csrf", state.csrf_token) +
                fields + '<button class="publishing-button ' + style + '">' + _escape(label) + '</button></form>')
    return form


def _itch_channel_help() -> str:
    return '<div class="publishing-field-help">' + _disclose("Browser play or download?", (
        '<p><strong>Browser play.</strong> Use a channel such as <code>web</code> and a web export with '
        '<code>index.html</code> at its root. After the first upload, set the project to HTML in itch.io’s '
        'Edit game page and mark that upload as playable in the browser. '
        '<a href="https://itch.io/docs/creators/html5" target="_blank" rel="noopener">itch.io HTML5 guide (new tab)</a></p>'
        '<p><strong>Downloads.</strong> Use channels such as <code>windows</code>, <code>linux</code>, or <code>mac</code> '
        'with a packaged build for each platform. Verify the platform tags in Edit game. An HTML project can also offer downloads. '
        '<a href="https://itch.io/docs/butler/pushing.html#channel-names" target="_blank" rel="noopener">Butler channel guide (new tab)</a></p>'
    )) + '</div>'


def _web_build_check(entry: bool, settings: str) -> str:
    if entry:
        return '<p>Browser build · <code>index.html</code> found at the build root.</p>'
    return ('<p class="status">Browser play needs a lowercase <code>index.html</code> at the build root. '
            'Check the archive or enable <strong>Remove the outer archive folder</strong> in ' + settings + '.</p>')


def _time(value: float) -> str:
    instant = datetime.fromtimestamp(value, timezone.utc)
    return f'<time datetime="{instant.isoformat()}">{instant:%Y-%m-%d %H:%M} UTC</time>'


def _status(label: str, tone: str = "neutral") -> str:
    return f'<span class="publishing-status {tone}">{_escape(label)}</span>'


def _rollout_upload_status(run: dict, provider: str) -> tuple[str, str, str]:
    """Return the display label, tone and itch.io observation for an upload."""
    state = run["state"]
    if provider == "butler" and state in SUCCESS:
        channel = rollout_channel_status(run)
        label, tone = {
            "checking": ("Checking itch.io processing", "active"),
            "current": ("Current at last itch.io check", "success"),
            "failed": ("itch.io processing failed", "error"),
            "processing": ("itch.io processing is still pending at last check", "active"),
            "different-build": ("itch.io reported a different current build", "attention"),
            "unverified": ("Upload recorded · verify channel on itch.io", "attention"),
        }[channel]
        return label, tone, channel

    label, tone = {
        "queued": ("Upload queued", "active"),
        "running": ("Uploading", "active"),
        "uploaded": ("Upload received", "success"),
        "operator-confirmed": ("Upload confirmed", "success"),
        "unknown": ("Check storefront before retrying", "attention"),
        "uploaded-unverified": ("Check storefront before retrying", "attention"),
        "preflight-failed": ("Upload could not start", "attention"),
        "not-submitted": ("Upload cleared for retry", "attention"),
        "cancelled": ("Upload cancelled", "attention"),
        "processing-failed": ("Processing failure recorded · ready to retry", "attention"),
    }.get(state, ("Check upload history", "attention"))
    return label, tone, ""


def _record(title: str, context: str, status: str, tone: str, *, timestamp: float | None = None) -> str:
    time = _time(timestamp) if timestamp is not None else ""
    return (f'<span class="publishing-record"><strong>{_escape(title)}</strong><span>{_escape(context)}</span></span>'
            f'<span class="publishing-record-status">{_status(status, tone)}{time}</span>')


def _record_start(fragment: str, summary: str, *, opened: bool = False) -> str:
    return (f'<details class="publishing-card publishing-record-card" data-publishing-card="{_escape(fragment)}"'
            f'{" open" if opened else ""}>'
            f'<summary class="publishing-summary">{summary}</summary>'
            f'<div class="publishing-record-content" id="{_escape(fragment)}">')


def _fact(label: str, value: str) -> str:
    return f'<div><dt>{_escape(label)}</dt><dd>{value}</dd></div>'


def _source_label(source: dict | None) -> str:
    if source and source["kind"] == "github-depots":
        label = "Latest prerelease" if source.get("prerelease") else "Latest release"
        return source["repository"] + " / " + (source["tag"] or label) + " / " + str(len(source["depots"])) + " depots"
    if source and source["kind"] == "github":
        label = "Latest prerelease" if source.get("prerelease") else "Latest release"
        return source["repository"] + " / " + (source["tag"] or label) + " / " + source["asset"]
    if source and source["kind"] == "archive":
        return source.get("archive") or "Shared build ZIP"
    return "Completed export"


def _source_fact(source: dict | None) -> str:
    label = _escape(_source_label(source))
    if source and source["kind"] in {"github", "github-depots"} and source["tag"]:
        url = "https://github.com/" + source["repository"] + "/releases/tag/" + quote(source["tag"], safe="")
        return '<a href="' + _escape(url) + '">' + label + '</a>'
    return label


def _source_details(record: dict) -> str:
    source = record.get("source") or {}
    repository = source.get("repository")
    content = ""
    if source.get("kind") == "github-depots":
        for depot, archive in source["depots"].items():
            content += _fact("Depot " + depot, _escape(archive["asset"]) + " · <code>" + _escape(archive["sha256"]) + "</code>")
    if repository and (provenance := record.get("github_provenance")):
        base = "https://github.com/" + repository
        commit = provenance["commit"]
        content += _fact("Release commit", '<a href="' + _escape(base + "/commit/" + commit) + '"><code>' + _escape(commit[:12]) + '</code></a>')
        if verified := provenance.get("verified"):
            for depot, runs in verified.items():
                links = []
                for run in runs:
                    run_id, _, attempt = run.partition("/attempts/")
                    links.append('<a href="' + _escape(base + "/actions/runs/" + run) + '">Run ' +
                                 _escape(run_id) + ' · attempt ' + _escape(attempt) + '</a>')
                content += _fact("Verified attestation" + (" · Depot " + depot if depot != "archive" else ""),
                                 " · ".join(links) if links else "Signature verified")
        elif run := provenance.get("matched_run"):
            content += _fact("Actions run for tag and commit", '<a href="' + _escape(base + "/actions/runs/" + str(run)) + '">Run ' + str(run) + '</a>')
    return content


def _destination(project: dict) -> str:
    if project["provider"] == "steamcmd":
        label = " / depots " if project.get("extra_depots") else " / depot "
        return project["target"] + label + ", ".join(steam_depots(project))
    return project["target"]


def _run_href(run_id: str) -> str:
    return record_href("run-" + run_id)


def draft_options(drafts: Iterable[dict]) -> list[tuple[str, str]]:
    return [(item["id"], item["title"] + " · " + item["language"] + " · " + item["id"][:8]) for item in drafts]
