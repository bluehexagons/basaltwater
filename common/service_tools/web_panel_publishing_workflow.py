"""The publishing operator's project release and promotion screen."""

from __future__ import annotations

from urllib.parse import parse_qs, urlencode

from common.service_tools.web_panel_credentials import GITHUB_SIGN_IN_LINK
from common.service_tools.web_panel_publishing import (
    _destination, _escape, _hidden, _input, _link, _publishing_screen, _screen_intro, _select,
)
from common.service_tools.web_panel_publishing_rollouts import itch_first_upload_guidance, rollout_href
from lib.publishing_github import GitHubSignInRequired, ReleaseImportError
from lib.publishing_itch import failed_check, rollout_channel_status, status_build_id
from lib.publishing_release_workflow import (
    SCOPES, STAGES, approve_stage, prepare_live, recent_workspaces, release_catalog, release_preview, release_scopes, start_release,
    workspace_details,
)
from lib.publishing_rollouts import (
    EDITIONS, SUCCESS, UNCERTAIN, RolloutError, allow_rollout_itch_retry, can_reprepare, check_rollout_channel, confirm_steam,
    github_group, restore_rollout_archive, retry_rollout_preparation, steam_ready,
)
from lib.publishing_store import identifier
from lib.publishing_steam import api_key_saved, verify_live_build
from lib.release_management import validate_release_tag

PATH = "/publishing/release"
STATUS_PATH = "/publishing/release-status"
ACTION = "/actions/publishing/release"
_ACTION_FIELDS = {
    "prepare": {"tag", "scope", "revision"},
    "approve": {"id", "revision", "confirmation"},
    "promote": {"id", "confirmation"},
    "retry": {"id", "rollout", "destination"},
    "restore": {"id", "rollout", "artifact"},
    "check": {"id", "rollout", "destination"},
    "allow-retry": {"id", "rollout", "run", "observed"},
    "steam": {"id", "rollout", "build_id"},
    "verify-steam": {"id", "rollout"},
}
FIELDS = {"step", "group"}.union(*_ACTION_FIELDS.values())
_STYLE = """
.release-workspace { max-width:64rem; margin-inline:auto; }
.release-workspace section { margin-block:14px; }
.release-workspace h2 { margin-top:0; }
.release-workspace .publishing-form { margin-block:8px 0; }
.release-workspace .publishing-form label { min-width:0; }
.release-workspace .publishing-form label:has(select) { flex:1 1 14rem; }
.release-rows { display:grid; margin:0; padding:0; list-style:none; }
.release-row { display:flex; flex-wrap:wrap; gap:6px 18px; align-items:center; padding:10px 0;
  border-top:1px solid var(--line); overflow-wrap:anywhere; }
.release-row > div:first-child { flex:1 1 15rem; min-width:0; }
.release-row small { display:block; color:var(--muted); }
.release-row code { overflow-wrap:anywhere; }
.release-row .publishing-form { margin:0; }
.release-steps { display:flex; flex-wrap:wrap; gap:8px 20px; list-style:none; padding:0; }
.release-steps li { color:var(--muted); }
.release-steps [aria-current=step] { color:var(--text); font-weight:750; border-bottom:2px solid var(--accent); }
.release-workspace details { margin:12px 0 0; }
.release-workspace summary { cursor:pointer; }
"""


def href(group: str, workspace: str = "") -> str:
    return PATH + "?" + urlencode({"group": group, **({"id": workspace} if workspace else {})})


def parse_query(raw: str) -> tuple[str, str, str, str]:
    query = parse_qs(raw, strict_parsing=True, max_num_fields=3)
    if "group" not in query or query.keys() - {"group", "id", "tag", "scope"} or any(len(v) != 1 for v in query.values()):
        raise ValueError("Invalid release selection")
    values = {key: value[0] for key, value in query.items()}
    group = identifier(values["group"])
    if "id" in values:
        if set(values) != {"group", "id"}:
            raise ValueError("Invalid release selection")
        return group, identifier(values["id"]), "", "all"
    scope = values.get("scope", "all")
    if scope not in SCOPES:
        raise ValueError("Choose which editions to include.")
    return group, "", validate_release_tag(values["tag"]) if "tag" in values else "", scope


def _button(label: str, *, primary: bool = False) -> str:
    return f'<button class="publishing-button {"primary" if primary else "secondary"}" type="submit">{_escape(label)}</button>'


def _form(state, group: str, step: str, content: str, label: str, *, primary: bool = False) -> str:
    fields = _hidden("csrf", state.csrf_token) + _hidden("group", group) + _hidden("step", step)
    return (f'<form method="post" action="{ACTION}" class="publishing-form">' + fields +
            content + _button(label, primary=primary) + "</form>")


def _confirmation(label: str) -> str:
    return ('<label class="publishing-checkbox"><input name="confirmation" value="yes" type="checkbox" required>' +
            '<span>' + _escape(label) + '</span></label>')


def _page(state, style: str, group: dict, title: str, content: str) -> str:
    intro = _screen_intro(_link(group["title"], "project", group=group["id"]), _escape(group["github_repository"]), [])
    return _publishing_screen(state, style + _STYLE, title, "project",
                              intro + '<div class="release-workspace">' + content + '</div>',
                              steam="steamcmd" in state.features().tools)


def _notice(error: str) -> str:
    return '<p class="status failed" role="alert">' + _escape(error) + "</p>" if error else ""


def _itch_page(target: str) -> str:
    game, _, _ = target.partition(":")
    owner, slug = game.split("/", 1)
    return f"https://{owner}.itch.io/{slug}"


def _preview_rows(proposal: dict) -> str:
    content = ""
    for stage, entries in proposal["entries"].items():
        if not entries:
            continue
        rows = ""
        for entry in entries:
            for row in entry["rows"]:
                value = _escape(row["error"]) if row["error"] else "<code>" + _escape(row["name"]) + "</code>"
                rows += ('<li class="release-row"><div><strong>' + _escape(EDITIONS[entry["edition"]] + " · " + row["label"]) +
                         "</strong></div><span>" + value + "</span></li>")
        # The first stage is visible by default. The second stage shows its
        # exact destinations on demand since the files are already listed.
        summary = "<ul class=\"release-rows\">" + rows + "</ul>"
        if stage == "live" and proposal["entries"]["testing"]:
            content += "<details><summary>Where these builds go live</summary>" + summary + "</details>"
        else:
            content += '<h2>' + STAGES[stage] + ' destinations</h2>' + summary
    return content


def render_picker(state, style: str, group_id: str, *, tag: str = "", scope: str = "all", error: str = "") -> str:
    manager = state.publishing
    group = github_group(manager, group_id)
    releases, proposal, sign_in = [], None, False
    try:
        releases = release_catalog(manager, group_id)
        if tag and not any(item[0] == tag for item in releases):
            releases.extend(release_catalog(manager, group_id, tag))
        if releases:
            chosen = next((item for item in releases if item[0] == tag), None) if tag else next(
                (item for item in releases if not item[1] and item[2]), releases[0])
            if chosen:
                proposal = release_preview(manager, group_id, state.features().tools, scope, chosen)
    except (ReleaseImportError, RolloutError) as exc:
        error = error or str(exc)
        sign_in = isinstance(exc, GitHubSignInRequired)
    content = _notice(error)
    if sign_in:
        content += "<p>" + GITHUB_SIGN_IN_LINK + " to load releases.</p>"
    if releases:
        selected = proposal["tag"] if proposal else tag
        choices = [(key, key + (" · prerelease" if pre else "")) for key, pre, _ in releases]
        picker = _select("tag", "GitHub release", choices, selected=selected)
        scopes = release_scopes(manager, group_id)
        picker += (_select("scope", "Include", list(scopes.items()), selected=scope) if len(scopes) > 1 else _hidden("scope", "all"))
        content += ('<form class="publishing-form" method="get" action="' + PATH + '">' + _hidden("group", group_id) +
                    picker + _button("Check release") + "</form>")
    elif not error:
        content += "<p>Publish a GitHub release with your game archives to get started.</p>"
    if proposal:
        content += '<section class="publishing-card">' + _preview_rows(proposal)
        if proposal["blocked"]:
            content += _notice(proposal["plan_error"])
            content += '<p>' + _link("Project settings", "project-settings", group=group_id) + '</p>'
        elif proposal["prerelease"] and not proposal["plan"]["testing"]:
            content += _notice("Set up Testing to use a GitHub prerelease.")
        else:
            previous = next((item for item in recent_workspaces(manager, group_id) if item["id"] == proposal["id"]), None)
            if previous:
                content += '<p><a class="publishing-button primary" href="' + _escape(href(group_id, previous["id"])) + '">Resume release</a></p>'
            else:
                fields = _hidden("tag", proposal["tag"]) + _hidden("scope", scope) + _hidden("revision", proposal["id"])
                content += _form(state, group_id, "prepare", fields, "Prepare for testing" if proposal["plan"]["testing"]
                                 else "Prepare for release", primary=True)
        content += "</section>"
    previous = recent_workspaces(manager, group_id)
    if previous:
        links = "".join('<li><a href="' + _escape(href(group_id, item["id"])) + '">' + _escape(
            item["tag"] + " · " + item["label"]) + "</a></li>" for item in previous)
        content += "<details><summary>Recent release reviews</summary><ul>" + links + "</ul></details>"
    content += ('<details><summary>Find an older release by tag</summary>'
                f'<form class="publishing-form" method="get" action="{PATH}">' + _hidden("group", group_id) +
                _hidden("scope", scope) + _input("tag", "GitHub tag") + _button("Find release") + "</form></details>")
    return _page(state, style, group, "GitHub releases", content)


def _row(state, group_id: str, context: str, details: dict, item: dict) -> str:
    project, run = item["project"], item["run"] or {}
    request = item["request"] or {}
    artifact = item["artifact"] or {}
    source = item["member"].get("selected_source", {})
    archives = ", ".join(value["asset"] for value in source.get("depots", {}).values()) or source.get("asset", "")
    destination = _destination(project)
    if project["provider"] == "steamcmd":
        destination += " · " + details["rollout"]["track"]["branch"]
    status = item["block"]
    if not status:
        if run.get("state") in SUCCESS:
            observed = rollout_channel_status(run) if project["provider"] == "butler" else ""
            status = {"current": "Current on itch.io", "checking": "Checking itch.io", "processing": "Processing on itch.io",
                      "different-build": "Different build on itch.io", "failed": "Processing failed",
                      "unverified": "Uploaded · verify on itch.io"}.get(observed, "Uploaded")
        elif run:
            status = {"queued": "Upload queued", "running": "Uploading", "unknown": "Needs reconciliation",
                      "uploaded-unverified": "Needs reconciliation"}.get(run["state"], "Upload needs attention")
        elif request.get("state") == "failed":
            status = request.get("message") or "Preparation failed"
        elif item["same_build"]:
            status = "Ready for approval" if item["web_entry"] != 0 else "Browser archive needs index.html at its root"
        else:
            status = "Preparing archive" if details["active"] else "Build needs attention"
    controls = ""
    if can_reprepare(details, item):
        controls += _form(state, group_id, "retry", context + _hidden("destination", project["id"]), "Retry preparation")
    if artifact.get("archive_needs_restore") and item.get("restore", {}).get("state") not in {"queued", "running"}:
        controls += _form(state, group_id, "restore", context + _hidden("artifact", artifact["id"]), "Restore archive")
    if project["provider"] == "butler" and item["member"].get("run") and status_build_id(run):
        check = rollout_channel_status(run)
        if observation := failed_check(run):
            controls += _form(state, group_id, "allow-retry", context + _hidden("run", run["id"]) +
                              _hidden("observed", str(observation["at"])), "Reset failed upload for approval")
        elif check not in {"checking", "current"}:
            controls += _form(state, group_id, "check", context + _hidden("destination", project["id"]), "Check itch.io")
    link = item.get("unresolved_upload") or run.get("id")
    if link:
        controls += _link("Upload details", "history", run=link)
    elif artifact:
        controls += _link("Build details", "builds", build=artifact["id"])
    if project["provider"] == "butler" and run.get("state") in SUCCESS:
        page = _escape(_itch_page(project["target"]))
        controls += f'<a href="{page}" target="_blank" rel="noopener noreferrer">Open itch.io page</a>'
    return ('<li class="release-row"><div><strong>' + _escape(destination) + '</strong><small>' +
            _escape(archives) + '</small></div><span>' + _escape(status) + '</span>' + controls + '</li>')


def render_status(state, view: dict) -> str:
    release, group, stage = view["workspace"], view["group"], view["stage"]
    current = view["current"]
    group_id = group["id"]
    can_verify_steam = any(item["rollout"]["track"]["steam"] for item in current) and api_key_saved(state.publishing)
    fields = _hidden("id", release["id"])
    watching = any(item["active"] and not item["changed"] for item in current)
    recovering = any(member.get("unresolved_upload") or (member["run"] or {}).get("state") in UNCERTAIN
                     for item in current if not item["changed"] for member in item["members"])
    content = (f'<div tabindex="-1" data-rollout-content data-active="{str(watching).lower()}" '
               f'data-watch-recovery="{str(recovering).lower()}">')
    steps = (("testing", "Testing"), ("playtest", "Playtest"), ("live", "Live")) if release["plan"]["testing"] else (("live", "Live"),)
    step = "playtest" if stage == "testing" and view["complete"] else stage
    content += '<ol class="release-steps" aria-label="Release stages">' + "".join(
        ("<li aria-current=\"step\">" if key == step else "<li>") + value + "</li>" for key, value in steps) + "</ol>"
    if view["blocked"]:
        content += _notice("Builds or settings changed. Open the project’s release picker to prepare a new review.")
    if view["web_missing"]:
        content += _notice("A browser build is missing index.html at the archive root.")
    if view["complete"]:
        if stage == "testing" and release["plan"]["live"]:
            content += '<section class="publishing-card"><h2>Ready for playtesting</h2>'
            content += _form(state, group_id, "promote", fields + _confirmation("I tested these builds and want to use them for Live"),
                             "Prepare tested build for Live", primary=True) + "</section>"
        else:
            content += '<p class="publishing-status">' + ("Release complete" if stage == "live" else "Testing uploads complete") + '</p>'
    elif view["review"]:
        retry = any(item["rollout"].get("approved_by") for item in current)
        label = ("Approve remaining uploads" if retry else "Send to testing" if stage == "testing" else
                 "Publish tested builds" if release.get("tested_by") else "Publish these builds")
        content += '<section class="publishing-card"><h2>' + ("Review testing uploads" if stage == "testing" else "Review live uploads") + "</h2>"
        content += _form(state, group_id, "approve", fields + _hidden("revision", view["review"]) +
                         _confirmation("I reviewed these files and storefronts"), label, primary=True) + '</section>'
    for details in current:
        rollout = details["rollout"]
        track = rollout["track"]
        context = fields + _hidden("rollout", rollout["id"])
        content += '<section class="publishing-card"><h2>' + _escape(EDITIONS[track.get("edition", "full")]) + '</h2>'
        content += '<ul class="release-rows">' + "".join(_row(state, group_id, context, details, item)
                                                       for item in details["members"]) + '</ul>'
        itch_uploads = [item for item in details["members"] if item["member"]["provider"] == "butler"
                        and (item["run"] or {}).get("state") in SUCCESS]
        content += itch_first_upload_guidance(itch_uploads, track.get("edition", "full"))
        if details["release"]:
            text = "Steam switch verified" if details["release"].get("verified_with") else "Steam switch recorded"
            content += '<p>' + text + ' · BuildID <code>' + _escape(details["release"]["build_id"]) + '</code></p>'
        elif steam_ready(details) and not view["blocked"]:
            steam = next(item for item in details["members"] if item["member"]["project"] == track["steam"])
            build = steam["run"]["receipt"]
            if any(rollout_channel_status(item["run"]) == "unverified" for item in itch_uploads):
                content += '<p>Confirm the current builds on itch.io before switching Steam.</p>'
            content += ('<p>Set BuildID <strong><code>' + _escape(build) + '</code></strong> live on <strong>' +
                        _escape(track["branch"]) + '</strong> in <a target="_blank" rel="noopener noreferrer" href="https://partner.steamgames.com/apps/builds/' +
                        _escape(steam["project"]["target"]) + '">Steamworks</a>.</p>')
            if can_verify_steam:
                content += _form(state, group_id, "verify-steam", context, "Verify Steam switch", primary=True)
                content += '<details><summary>Record the switch manually</summary>'
            content += _form(state, group_id, "steam", context + _input("build_id", "Live Steam BuildID"), "Record Steam switch")
            if can_verify_steam:
                content += '</details>'
        links = '<a href="' + _escape(rollout_href(rollout["id"])) + '">Detailed ' + _escape(STAGES[stage].lower()) + ' history</a>'
        steam = next((item for item in details["members"] if item["member"]["project"] == track["steam"]), None)
        if details["release"] and steam:
            links += (f' · <a href="steam://run/{_escape(steam["project"]["target"])}">Open in Steam</a>')
        content += '<p>' + links + '</p></section>'
    if release.get("tested_by"):
        links = " · ".join('<a href="' + _escape(rollout_href(item["rollout"]["id"])) + '">' +
                           _escape(EDITIONS[item["rollout"]["track"].get("edition", "full")]) + '</a>'
                           for item in view["stages"]["testing"])
        content += '<p>Tested by ' + _escape(release["tested_by"]) + ' · ' + links + '</p>'
    return content + '</div>'


def render_workspace(state, style: str, group: str, workspace: str, *, error: str = "") -> str:
    view = workspace_details(state.publishing, group, workspace)
    url = STATUS_PATH + "?" + urlencode({"group": group, "id": workspace})
    content = _notice(error) + f'<div data-rollout-status="{_escape(url)}">' + render_status(state, view)
    content += '<p data-rollout-status-error role="status"></p></div><p><a href="' + _escape(href(group, workspace)) + '">Refresh release</a></p>'
    return _page(state, style, view["group"], view["workspace"]["tag"] + " · " + view["workspace"]["label"], content)


def render_request(state, style: str, group: str, workspace: str, tag: str, scope: str, *, fragment: bool = False) -> str:
    if fragment:
        return render_status(state, workspace_details(state.publishing, group, workspace))
    if workspace:
        return render_workspace(state, style, group, workspace)
    return render_picker(state, style, group, tag=tag, scope=scope)


def action(state, style: str, values: dict[str, str]) -> tuple[str, str]:
    step, group = values["step"], identifier(values["group"])
    manager = state.publishing
    tools = state.features().tools
    expected = _ACTION_FIELDS.get(step)
    supplied = set(values) - {"step", "group"}
    if expected is None or supplied - expected or expected - (supplied | {"confirmation"}) or any(
            len(value) > 160 for value in values.values()):
        raise ValueError("Invalid release action")
    if step == "prepare":
        tag, scope = validate_release_tag(values["tag"]), values["scope"]
        try:
            release = next(iter(release_catalog(manager, group, tag)), None)
            if release is None:
                raise RolloutError("GitHub no longer lists this release. Select the current release.")
            preview = release_preview(manager, group, tools, scope, release)
            record = start_release(manager, preview, values["revision"], tools)
        except (ReleaseImportError, RolloutError) as exc:
            return render_picker(state, style, group, tag=tag, scope=scope, error=str(exc)), ""
        manager.start_worker(queue="preparation")
        return "", href(group, record["id"])
    workspace = identifier(values["id"])
    try:
        if step in {"approve", "promote"} and values.get("confirmation") != "yes":
            raise RolloutError("Confirm that you reviewed the selected builds.")
        principal = state.manifest["username"]
        if step == "approve":
            approve_stage(manager, group, workspace, values["revision"], principal, tools)
            manager.start_worker(queue="dispatch")
        elif step == "promote":
            prepare_live(manager, group, workspace, principal, tools)
            manager.start_worker(queue="preparation")
        else:
            rollout = identifier(values["rollout"])
            view = workspace_details(manager, group, workspace)
            details = next((item for item in view["current"] if item["rollout"]["id"] == rollout), None)
            if details is None:
                raise RolloutError("Choose a destination from this stage of the release.")
            if step in {"steam", "verify-steam"} and view["blocked"]:
                raise RolloutError("Resolve the shared release review before recording a switch.")
            if step == "verify-steam":
                if not steam_ready(details):
                    raise RolloutError("Finish the release uploads before verifying the Steam switch.")
                track = details["rollout"]["track"]
                row = next(item for item in details["members"] if item["member"]["project"] == track["steam"])
                build = row["run"]["receipt"]
                try:
                    verified = verify_live_build(manager, row["project"]["target"], track["branch"], build)
                except (OSError, RuntimeError, ValueError):
                    raise RolloutError("Could not check Steamworks. Check the publisher key or record the switch manually.") from None
                if not verified:
                    raise RolloutError("Steamworks has not reported this BuildID live on the selected branch.")
                confirm_steam(manager, rollout, build, principal, checked=True)
            elif step == "steam":
                confirm_steam(manager, rollout, values["build_id"], principal)
            elif step == "retry":
                retry_rollout_preparation(manager, rollout, identifier(values["destination"]), tools)
                manager.start_worker(queue="preparation")
            elif step == "restore":
                restore_rollout_archive(manager, rollout, identifier(values["artifact"]))
                manager.start_worker(queue="preparation")
            elif step == "check":
                check_rollout_channel(manager, rollout, identifier(values["destination"]), tools)
                manager.start_worker(queue="preparation")
            elif step == "allow-retry":
                allow_rollout_itch_retry(manager, rollout, identifier(values["run"]), values["observed"], principal)
            else:
                raise ValueError("Invalid release action")
    except RolloutError as exc:
        return render_workspace(state, style, group, workspace, error=str(exc)), ""
    return "", href(group, workspace)
