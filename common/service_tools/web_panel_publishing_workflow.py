"""The publishing operator's project release and promotion screen."""

from __future__ import annotations

from urllib.parse import parse_qs, urlencode

from common.service_tools.web_panel_credentials import GITHUB_SIGN_IN_LINK
from common.service_tools.web_panel_publishing_branches import branch_inventory, previous_instructions, previous_recorded
from common.service_tools.web_panel_publishing_components import (
    _checkbox, _destination, _disclose, _escape, _hidden, _input, _link, _panel, _publishing_form, _screen_intro, _select, _status, _time,
)
from common.service_tools.web_panel_publishing_layout import STYLE as FLOW_STYLE, destination_row, render_screen, rows
from common.service_tools.web_panel_publishing_playtest import itch_page, storefronts
from common.service_tools.web_panel_publishing_rollouts import itch_first_upload_guidance, rollout_href, testing_setup
from common.service_tools.web_panel_publishing_dashboard import comparison
from common.service_tools.web_panel_publishing_readiness import readiness
from common.service_tools.web_panel_publishing_journey import approval_checks, rehearsal, timeline
from lib.publishing_platforms import archive_role
from lib.publishing_browser_play import browser_setups, setup_for
from lib.publishing_dashboard import dashboard
from lib.publishing_github import GitHubSignInRequired, ReleaseImportError
from lib.publishing_itch import failed_check, rollout_channel_status, status_build_id
from lib.publishing_release_workflow import (
    SCOPES, STAGES, approve_stage, check_stage_channels, confirm_stage_previous, confirm_stage_steam, prepare_live, release_catalog,
    release_group, release_preview, release_scopes, stage_itch_uploads, start_release, workspace_details,
)
from lib.publishing_rollouts import (
    EDITIONS, SUCCESS, UNCERTAIN, RolloutError, allow_rollout_itch_retry, can_reprepare, check_rollout_channel,
    git_build_source, pending_previous_branch, pending_steam_branch, restore_rollout_archive, retry_rollout_preparation, steam_ready,
)
from lib.publishing_store import identifier
from lib.publishing_steam import STEAM_ERRORS, PreviousBuildMismatch, api_key_saved, previous_build, verify_live_build
from lib.release_management import validate_release_tag

PATH = "/publishing/release"
STATUS_PATH = "/publishing/release-status"
ACTION = "/actions/publishing/release"
_ACTION_FIELDS = {
    "prepare": {"tag", "scope", "revision"},
    "rehearse": {"tag", "scope", "revision"},
    "branches": {"tag", "scope", "revision"},
    "repeat": {"tag", "scope", "revision", "id", "confirmation"},
    "approve": {"id", "revision", "confirmation", "checks"},
    "promote": {"id", "confirmation"},
    "retry": {"id", "rollout", "destination"},
    "restore": {"id", "rollout", "artifact"},
    "check": {"id", "rollout", "destination"},
    "check-stage": {"id", "revision"},
    "allow-retry": {"id", "rollout", "run", "observed"},
    "steam": {"id", "rollout", "build_id"},
    "verify-steam": {"id", "rollout"},
    "steam-version": {"id", "rollout", "version_branch", "build_id"},
    "verify-version": {"id", "rollout", "version_branch"},
    "previous": {"id", "rollout", "build_id"},
    "first-default": {"id", "rollout"},
    "verify-previous": {"id", "rollout"},
}
FIELDS = {"step", "group"}.union(*_ACTION_FIELDS.values())
_STYLE = """
.release-progress { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:8px 16px; }
.release-steps { display:flex; flex-wrap:wrap; gap:4px 12px; list-style:none; padding:0; margin:0; }
.release-steps li { color:var(--muted); padding:5px 9px; border-radius:6px; font-size:.875rem; }
.release-steps [aria-current=step] { color:var(--accent); background:var(--accent-soft); font-weight:700; }
.release-catalog { list-style:none; padding:0; margin:0 0 12px; }
.release-catalog a { display:flex; flex-wrap:wrap; gap:3px 14px; align-items:baseline; padding:10px 12px;
  border-radius:6px; border-inline-start:3px solid transparent; text-decoration:none; }
.release-catalog a:hover, .release-catalog [aria-current] { background:var(--accent-soft); border-color:var(--accent); }
.release-catalog a:hover strong { text-decoration:underline; }
.release-catalog span { color:var(--muted); font-size:.875rem; }
.release-catalog time { margin-inline-start:auto; font-size:.8125rem; }
.release-checks { padding:10px 0; }
.release-checks ul { margin-block:6px; }
.release-select select { width:100%; }
.release-change { display:none; }
/* A preparation belongs only to the server-rendered tag and edition. */
.publishing-flow:has(.release-select option:checked:not([selected])) > .release-preview { display:none; }
.publishing-flow:has(.release-select option:checked:not([selected])) > .release-change { display:block; }
.release-preview > .release-selection { margin:0 0 14px; display:flex; gap:6px 12px; align-items:center; flex-wrap:wrap; }
.release-preview .publishing-form { margin-bottom:0; }
.release-audiences { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,20rem),1fr)); gap:4px 24px; }
.release-audiences h2 { margin:0; font-size:1.05rem; }
.release-steps li:has(~ [aria-current=step]) { color:var(--ok); }
.release-preview .publishing-flow-rows { margin-block:8px 16px; }
.release-preview .publishing-flow-row { border-color:var(--divider); }
.release-confirm { margin:6px 0; font-size:.9375rem; }
.release-launch { list-style:none; margin:12px 0; padding:0; display:grid; gap:10px;
  grid-template-columns:repeat(auto-fit,minmax(min(100%,16rem),1fr)); }
.release-launch li { min-width:0; background:var(--panel); padding:6px 14px 12px; border:1px solid var(--divider); border-radius:8px; }
.release-launch a { display:inline-flex; align-items:center; min-height:44px; max-width:100%; font-weight:700; }
.release-launch div { font-size:.9rem; }
.release-launch .publishing-links, .release-launch p { margin:8px 0 0; }
.release-launch button[hidden] { display:none; }
.release-receipts > summary { cursor:pointer; font-weight:650; padding-block:12px; }
.release-refresh { justify-content:space-between; font-size:.9rem; }
.release-refresh .publishing-form { margin:0; }
.release-select { align-items:end; }
.release-steps { counter-reset:stage; }
.release-steps li::before { counter-increment:stage; content:counter(stage); padding-inline-end:6px; }
.release-history .publishing-flow-row { grid-template-columns:minmax(0,1fr) auto; align-items:center; }
.release-history .publishing-flow-row > .publishing-button { justify-self:end; }
.release-cards .publishing-card { margin:0; }
.release-events { list-style:none; padding:0; margin:12px 0 0; }
.release-events li {
  display:flex; justify-content:space-between; flex-wrap:wrap; gap:4px 16px;
  border-top:1px solid var(--divider); padding:12px 0;
}
.release-events small { display:block; color:var(--muted); margin-top:4px; }
.release-events li > div { min-width:0; }
.release-events li > div + div { text-align:end; }
ol.release-events li { border-inline-start:3px solid var(--accent-soft); padding-inline-start:14px; }
@media(max-width:38rem) {
  .release-events li > div + div { width:100%; text-align:start; }
  .release-history .publishing-flow-row { grid-template-columns:minmax(0,1fr); }
  .release-history .publishing-flow-row > .publishing-button { justify-self:start; }
}
"""


def href(group: str, workspace: str = "", *, tag: str = "", scope: str = "all") -> str:
    query = {"group": group}
    if workspace:
        query["id"] = workspace
    else:
        if tag:
            query["tag"] = tag
        if scope != "all":
            query["scope"] = scope
    return PATH + "?" + urlencode(query)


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


def _page(state, style: str, group: dict, title: str, content: str, *, actions: list[str] | None = None) -> str:
    intro = _screen_intro(_link(group["title"], "project", group=group["id"]), _escape(group.get("github_repository") or group["git_source"]), actions or [])
    return render_screen(state, style + FLOW_STYLE + _STYLE, title, "project",
                              intro + '<div class="publishing-flow">' + content + '</div>',
                              steam="steamcmd" in state.features().tools)


def _notice(error: str) -> str:
    return '<p class="status failed" role="alert" tabindex="-1" autofocus>' + _escape(error) + "</p>" if error else ""


def _preview_rows(proposal: dict) -> str:
    content = ""
    for stage, entries in proposal["entries"].items():
        if not entries:
            continue
        items = ""
        for entry in entries:
            for row in sorted(entry["rows"], key=lambda item: (item["name"], item["label"])):
                fix = _link("Fix archive mapping", "destination-settings", destination=row["project"]["id"]) if row["error"] else ""
                items += destination_row(row["label"], row["name"], status=row["error"] or EDITIONS[entry["edition"]],
                                         tone="attention" if row["error"] else "neutral", actions=fix)
            if branch := entry.get("version_branch"):
                items += destination_row("Steam rollback · " + branch, "Same BuildID before Default",
                                         note="Create the branch in Steamworks if missing. Older lines stay unchanged.")
        content += '<section><h2>' + STAGES[stage] + ' destinations</h2>' + rows(items) + '</section>'
    return '<div class="release-audiences">' + content + '</div>'


def _catalog(group, releases, scope, selected, previous):
    links = []
    for key, prerelease, assets in releases:
        platforms = sorted({role.replace("demo-", "").title() for file in assets if (role := archive_role(file))})
        notes = ["Prerelease"] if prerelease else []
        notes.append(f"{len(assets)} archives" if len(assets) != 1 else "1 archive")
        if platforms:
            notes.append(", ".join(platforms))
        if prior := next((item for item in previous if item["tag"] == key), None):
            notes.append(STAGES[prior["stage"]] + " · " + prior["status"])
        published = getattr(assets, "published_at", None)
        date = _time(published) if published else ""
        current = ' aria-current="true"' if key == selected else ""
        url = _escape(href(group, tag=key, scope=scope))
        links.append(f'<li><a href="{url}"{current}><strong>{_escape(key)}</strong><span>' +
                     _escape(" · ".join(notes)) + '</span>' + date + '</a></li>')
    limit = 4
    if len(links) > limit:
        links.sort(key=lambda row: 'aria-current=' not in row)
    recent = '<ul class="release-catalog">' + "".join(links[:limit]) + '</ul>'
    if len(links) > limit:
        recent += _disclose("More releases", '<ul class="release-catalog">' + "".join(links[limit:]) + '</ul>')
    return recent


def render_picker(state, style: str, group_id: str, *, tag: str = "", scope: str = "all", error: str = "") -> str:
    manager = state.publishing
    group = release_group(manager, group_id)
    git = group.get("git_source")
    releases, proposal, sign_in = [], None, False
    info = dashboard(manager, group_id).get(group_id, {})
    previous = [item for item in info.get("history", []) if item["workspace"]]
    scopes = release_scopes(manager, group_id)
    if len(scopes) == 1:
        scope = "all"
    try:
        if git:
            source = git_build_source(group)
            state.publishing_build_status.request([source], partial=True)
            reading = state.publishing_build_status.readings().get(source, {})
            data = reading.get("data", {})
            error = error or reading.get("error") or data.get("completion_error", "")
            tag = tag or (data.get("version", "") if not error else "")
            if tag:
                proposal = release_preview(manager, group_id, state.features().tools, scope, (tag, False, {}))
        else:
            releases = release_catalog(manager, group_id)
        if not git and tag and not any(item[0] == tag for item in releases):
            releases.extend(release_catalog(manager, group_id, tag))
        if not git and tag and not any(item[0] == tag for item in releases):
            error = error or "GitHub did not return this tag. Choose another release or check the tag spelling."
        elif releases:
            chosen = next((item for item in releases if item[0] == tag), None) if tag else next(
                (item for item in releases if not item[1] and item[2]), releases[0])
            if chosen:
                proposal = release_preview(manager, group_id, state.features().tools, scope, chosen)
    except (ReleaseImportError, RolloutError) as exc:
        error = error or str(exc)
        sign_in = isinstance(exc, GitHubSignInRequired)
    content = _notice(error)
    existing = None
    if error and not proposal and not git:
        links = GITHUB_SIGN_IN_LINK if sign_in else ""
        retry = _escape(href(group_id, tag=tag, scope=scope))
        content += f'<div class="publishing-flow-actions">{links}<a class="publishing-button secondary" href="{retry}">Retry release lookup</a></div>'
    if git:
        command = ("basaltw publish archive-complete /path/to/builds game.zip v1.2.3" if group["archive_root"] else
                   "basaltw publish complete /path/to/repo exports/windows v1.2.3")
        info = ('<p>Use the exact version from the completion record in <code>' + _escape(source.location) + '</code>.</p>' +
                _disclose("How to mark a build complete", '<p>Run this on the build machine with your paths and version.</p><code>' +
                          command + '</code>'))
        choose = ('<form class="publishing-form" method="get" action="' + PATH + '">' + _hidden("group", group_id) +
                  _input("tag", "Completed build version", tag, hint="For example, v1.2.3") + _button("Show destinations") + '</form>')
        info += _disclose("Enter a different version", choose) if proposal else choose
        info += '<p><a href="' + _escape(href(group_id)) + '">Check latest build</a></p>'
        content += _panel("Completed build", info)
    elif releases:
        selected = proposal["tag"] if proposal else tag
        picker = _catalog(group_id, releases, scope, selected, previous)
        if len(scopes) > 1 and proposal:
            picker += ('<form class="publishing-form release-select" method="get" action="' + PATH + '">' +
                       _hidden("group", group_id) + _hidden("tag", selected) +
                       _select("scope", "Include", list(scopes.items()), selected=scope) + _button("Show destinations") + "</form>")
        content += _panel("Select a release", picker)
    elif not error:
        content += '<p class="empty">No published releases found. Publish a GitHub release with your game archives to get started.</p>'
    if proposal:
        content += ('<p class="status release-change" role="status">Selection changed. Choose <strong>Show destinations</strong> '
                    'to review the new files and storefronts.</p>'
                    '<section class="publishing-card publishing-screen-card release-preview" aria-label="Selected release">'
                    '<p class="release-selection"><strong>' + _escape(proposal["tag"]) + '</strong>' +
                    _status(scopes[scope], "active") + (_status("Prerelease", "attention") if proposal["prerelease"] else "") +
                    '</p>' + _preview_rows(proposal) + readiness(manager, proposal))
        fields = _hidden("tag", proposal["tag"]) + _hidden("scope", scope) + _hidden("revision", proposal["id"])
        content += _form(state, group_id, "rehearse", fields, "Rehearse launch")
        if proposal["default_error"] and proposal["plan"]["testing"]:
            content += _notice("Testing only. " + proposal["default_error"])
        if any(track["steam"] for track in proposal["tracks"]):
            if api_key_saved(manager):
                content += _form(state, group_id, "branches", fields, "Check live Steam branches")
            else:
                content += ('<p>Check branch access in Steamworks. ' +
                            _link("Save a Steam publisher API key", "accounts", anchor="steamworks-api") + ' for live branch checks.</p>')
        projects = {row["project"]["id"]: row["project"] for entry in proposal["entries"]["live"] for row in entry["rows"]}
        setup = testing_setup(group, proposal["tracks"], projects, _publishing_form(state, True), tag=proposal["tag"], scope=scope)
        if proposal["blocked"]:
            content += _notice(proposal["plan_error"])
        elif proposal["prerelease"] and not proposal["plan"]["testing"]:
            content += _notice("Set up Testing to use a GitHub prerelease.")
        else:
            existing = next((item for item in previous if item.get("original", item["id"]) == proposal["id"]), None)
            if existing:
                content += '<p class="publishing-flow-actions"><a class="publishing-button primary" href="' + _escape(href(group_id, existing["id"])) + '">Open release review</a></p>'
                if existing["replaced"] or existing["stage"] == "live" and existing["complete"]:
                    repeat = fields + _hidden("id", existing["id"]) + _checkbox(
                        "confirmation", "Start a fresh review of " + proposal["tag"], required=True)
                    content += _disclose("Restart Testing" if existing["stage"] == "testing" else "Republish this version",
                        '<p>Prepare these files again. Each stage needs fresh approval. itch.io channels will be uploaded again. '
                        'Steam reuses the BuildID and needs a new branch switch.</p>' +
                        _form(state, group_id, "repeat", repeat, "Prepare again"))
            else:
                if not proposal["plan"]["testing"]:
                    content += '<p class="status">Default only. There is no Testing stage for this selection.</p>'
                content += '<p class="publishing-muted">Preparation checks the files on this VM. Uploads require a separate approval.</p>'
                content += _form(state, group_id, "prepare", fields, "Prepare for testing" if proposal["plan"]["testing"]
                                 else "Prepare for Default", primary=True)
        content += setup + "</section>"
    if not git:
        editions = (_select("scope", "Editions for this tag", list(scopes.items()), selected=scope)
                    if len(scopes) > 1 else _hidden("scope", "all"))
        content += _disclose("Find an older release by tag", f'<form class="publishing-form" method="get" action="{PATH}">' +
                             _hidden("group", group_id) + _input("tag", "GitHub tag", tag) + editions +
                             _button("Find release") + "</form>", opened=bool(tag and not proposal and not sign_in))
    previous = [item for item in previous if item is not existing]
    if previous:
        items = "".join('<li class="publishing-flow-row"><div><strong>' + _escape(item["tag"]) + '</strong><small class="publishing-muted">' +
                        _escape(item["label"]) + '</small></div><a class="publishing-button secondary" href="' + _escape(href(group_id, item["id"])) +
                        '" aria-label="Open release review for ' + _escape(item["tag"] + " · " + item["label"]) + '">Open review</a></li>'
                        for item in previous[:12])
        content += '<div class="release-history">' + _panel("Recent release reviews", rows(items)) + '</div>'
    return _page(state, style, group, "Completed builds" if git else "GitHub releases", content,
                 actions=[_link("Project settings", "project-settings", group=group_id)])


def _row(state, group_id: str, context: str, details: dict, item: dict) -> str:
    project, run = item["project"], item["run"] or {}
    request = item["request"] or {}
    artifact = item["artifact"] or {}
    source = item["member"].get("selected_source", {})
    archives = ", ".join(value["asset"] for value in source.get("depots", {}).values()) or source.get("asset", "")
    archives = archives or details["rollout"]["version"]
    destination = _destination(project)
    if project["provider"] == "steamcmd":
        destination += " · " + details["rollout"]["track"]["branch"]
    status, tone = item["block"], "attention"
    if not status:
        if run.get("state") in SUCCESS:
            observed = rollout_channel_status(run) if project["provider"] == "butler" else ""
            status = {"current": "Current at last itch.io check", "checking": "Checking itch.io", "processing": "Processing on itch.io",
                      "different-build": "Different build on itch.io", "failed": "Processing failed",
                      "unverified": "Uploaded · verify on itch.io"}.get(observed, "Uploaded")
            tone = {"checking": "active", "processing": "active", "different-build": "attention", "failed": "error",
                    "unverified": "attention"}.get(observed, "success")
        elif run:
            status = {"queued": "Upload queued", "running": "Uploading", "unknown": "Needs reconciliation",
                      "uploaded-unverified": "Needs reconciliation"}.get(run["state"], "Upload needs attention")
            tone = "active" if run["state"] in {"queued", "running"} else "attention"
        elif request.get("state") == "failed":
            status = request.get("message") or "Preparation failed"
            tone = "error"
        elif artifact and not item["same_build"] and artifact.get("build_id") != details["rollout"]["version"]:
            status = "Found " + artifact["build_id"] + ". Choose this version or restore the requested build."
        elif item["same_build"]:
            status = "Ready for approval" if item["web_entry"] != 0 else "Browser archive needs index.html at its root"
            tone = "neutral" if item["web_entry"] != 0 else "error"
        else:
            pending = request.get("state") in {"queued", "running"}
            status, tone = ("Preparing archive", "active") if pending else ("Build needs attention", "attention")
    if item.get("replace_run") and not item["block"]:
        status = "Upload again on approval"
    if item.get("superseded"):
        status, tone = "A newer build was recorded for Testing", "attention"
    controls = note = ""
    if can_reprepare(details, item):
        controls += _form(state, group_id, "retry", context + _hidden("destination", project["id"]), "Retry preparation")
    if artifact.get("archive_needs_restore") and item.get("restore", {}).get("state") not in {"queued", "running"}:
        controls += _form(state, group_id, "restore", context + _hidden("artifact", artifact["id"]), "Restore archive")
    if project["provider"] == "butler" and item["member"].get("run") and status_build_id(run):
        check = rollout_channel_status(run)
        latest = run.get("itch_check", {})
        if latest.get("state") == "failed":
            note = latest.get("message", "The latest itch.io check failed. Try again.")
            controls += _link("Check itch.io sign-in", "accounts", anchor="account-butler")
        if check == "checking" and latest.get("next_at"):
            controls += '<small>Next check after ' + _time(latest["next_at"]) + '</small>'
        elif check not in {"checking", "unverified"} and (at := run.get("itch_observation", {}).get("at")):
            controls += '<small>Checked ' + _time(at) + '</small>'
        if observation := failed_check(run):
            controls += _form(state, group_id, "allow-retry", context + _hidden("run", run["id"]) +
                              _hidden("observed", str(observation["at"])), "Reset failed upload for approval")
        elif check != "checking":
            label = "Check itch.io again" if check == "current" else "Check itch.io"
            controls += _form(state, group_id, "check", context + _hidden("destination", project["id"]), label)
    link = item.get("unresolved_upload") or run.get("id")
    if link:
        controls += _link("Upload details", "history", run=link)
    elif artifact:
        controls += _link("Build details", "builds", build=artifact["id"])
    if project["provider"] == "butler" and run.get("state") in SUCCESS:
        page = _escape(itch_page(item["member"]["target"]))
        controls += f'<a href="{page}" target="_blank" rel="noopener noreferrer">Open itch.io page</a>'
    return destination_row(destination, archives, note=note, status=status, tone=tone, actions=controls)


def _refresh_channels(state, view: dict, *, show_links: bool) -> str:
    uploads, revision = stage_itch_uploads(view)
    if not uploads or "butler" not in state.features().tools:
        return ""
    statuses = [rollout_channel_status(run) for run in uploads]
    if "checking" in statuses or not show_links and len(uploads) == 1:
        return ""
    verified = statuses.count("current")
    if len(uploads) == 1:
        if not verified:
            return ""  # The unverified receipt is already expanded.
        label, summary = "Check itch.io status", "itch.io upload verified"
    else:
        label, summary = "Check all itch.io uploads", f"{verified} of {len(uploads)} itch.io uploads verified"
    if verified == len(uploads) and (oldest := min(run["itch_observation"].get("at", 0) for run in uploads)):
        summary += " · " + ("Oldest check " if len(uploads) > 1 else "Checked ") + _time(oldest)
    fields = _hidden("id", view["workspace"]["id"]) + _hidden("revision", revision)
    return ('<div class="publishing-flow-actions release-refresh"><span>' + summary + '</span>' +
            _form(state, view["group"]["id"], "check-stage", fields, label) + '</div>')


def _previous_step(state, group_id: str, context: str, details: dict, branch: str, can_verify: bool) -> str:
    """Keep the outgoing Default build before the switch that replaces it."""
    content = previous_instructions(details, branch)
    manual = (_form(state, group_id, "previous", context + _input("build_id", "BuildID on " + branch), "Record " + branch) +
              _form(state, group_id, "first-default", context, "Default had no earlier build"))
    if not can_verify:
        return content + manual
    current = details.get("on_default")
    if current and current.receipt:
        content += _publishing_form(state, True)("beta-prepare", _hidden("run", current.run) + _hidden("branch", branch),
                                                 "Review promotion to " + branch, fragment="releases")
    return (content + _form(state, group_id, "verify-previous", context, "Verify " + branch, primary=True) +
            '<details data-publishing-card="previous-' + _escape(details["rollout"]["id"]) +
            '"><summary>Record it manually</summary>' + manual + '</details>')


def _receipts(state, view, setups, *, show_links: bool, unverified: list[str]) -> str:
    current = view["current"]
    group_id = view["group"]["id"]
    fields = _hidden("id", view["workspace"]["id"])
    can_verify_steam = any(item["rollout"]["track"]["steam"] and not item["release"] for item in current) and api_key_saved(state.publishing)
    content = ""
    guidance = ""
    for details in current:
        rollout = details["rollout"]
        track = rollout["track"]
        context = fields + _hidden("rollout", rollout["id"])
        content += '<section class="publishing-card"><h2>' + _escape(EDITIONS[track.get("edition", "full")]) + '</h2>'
        content += rows("".join(_row(state, group_id, context, details, item) for item in details["members"]))
        instructions = itch_first_upload_guidance(details, setups, _publishing_form(state, True))
        if show_links:
            guidance += instructions
        else:
            content += instructions
        if prior := details.get("version_release"):
            content += '<p>Version branch recorded · ' + _escape(prior["branch"]) + ' · BuildID ' + _escape(prior["build_id"]) + '</p>'
        content += previous_recorded(details)
        kept = pending_previous_branch(details)
        if details["release"]:
            text = "Steam switch verified" if details["release"].get("verified_with") else "Steam switch recorded"
            content += '<p>' + text + ' · BuildID <code>' + _escape(details["release"]["build_id"]) + '</code></p>'
        elif steam_ready(details) and not view["blocked"] and not view["replaced"]:
            steam = next(item for item in details["members"] if item["member"]["project"] == track["steam"])
            build = steam["run"]["receipt"]
            branch = pending_steam_branch(details)
            if kept and branch == track["branch"]:
                content += _previous_step(state, group_id, context, details, kept, can_verify_steam) + '</section>'
                continue
            rollback = branch != track["branch"]
            if rollback:
                context += _hidden("version_branch", branch)
                content += '<p>First, update the rollback branch. Default stays unchanged until you switch it separately.</p>'
            if any(item["member"]["target"] in unverified for item in details["members"]):
                content += '<p>Confirm the current builds on itch.io before switching Steam.</p>'
            content += ('<p>Set BuildID <strong><code>' + _escape(build) + '</code></strong> live on <strong>' +
                        _escape(branch) + '</strong> in <a target="_blank" rel="noopener noreferrer" href="https://partner.steamgames.com/apps/builds/' +
                        _escape(steam["project"]["target"]) + '">Steamworks</a>.</p>')
            if can_verify_steam:
                if branch != "default":
                    content += _publishing_form(state, True)("beta-prepare", _hidden("run", steam["run"]["id"]) +
                                                             _hidden("branch", branch), "Review promotion to " + branch, fragment="releases")
                content += _form(state, group_id, "verify-version" if rollback else "verify-steam", context,
                                 "Verify " + branch if rollback else "Verify Steam switch", primary=True)
                content += '<details data-publishing-card="switch-' + _escape(rollout["id"]) + '"><summary>Record the switch manually</summary>'
            content += _form(state, group_id, "steam-version" if rollback else "steam", context + _input("build_id", "Live Steam BuildID"),
                             "Record " + branch if rollback else "Record Steam switch")
            if can_verify_steam:
                content += '</details>'
        links = '<a href="' + _escape(rollout_href(rollout["id"])) + '">Build and upload history</a>'
        steam = next((item for item in details["members"] if item["member"]["project"] == track["steam"]), None)
        if details["release"] and steam and not show_links and not view["replaced"] and not view["historical"]:
            links += (f'<a href="steam://run/{_escape(steam["project"]["target"])}">Open in Steam</a>')
            if view["stage"] == "testing":
                content += '<p>Select <strong>' + _escape(track["branch"]) + '</strong> under Properties → Betas in Steam before launching.</p>'
        content += '<div class="publishing-flow-actions">' + links + '</div></section>'
    if show_links:
        opened = " open" if unverified else ""
        return (guidance + f'<details class="release-receipts" data-publishing-card="receipts"{opened}>'
                '<summary>Upload receipts and storefront checks</summary>' + content + '</details>')
    return content


def render_status(state, view: dict) -> str:
    release, group, stage = view["workspace"], view["group"], view["stage"]
    current = view["current"]
    group_id = group["id"]
    setups = browser_setups(state.publishing)
    pending = [item["run"]["id"] for details in current for item in details["members"]
               if (setup := setup_for(item["run"], setups)) and not setup["confirmed"]
               and item["member"].get("run") == setup["run"]]
    fields = _hidden("id", release["id"])
    watching = any(item["active"] and not item["changed"] for item in current)
    recovering = any(member.get("unresolved_upload") or (member["run"] or {}).get("state") in UNCERTAIN
                     for item in current if not item["changed"] for member in item["members"])
    content = (f'<div tabindex="-1" class="publishing-flow release-cards" data-rollout-content data-active="{str(watching).lower()}" '
               f'data-watch-recovery="{str(recovering).lower()}">')
    steps = [("testing", "Testing"), ("playtest", "Playtest")] if release["plan"]["testing"] else []
    can_publish = bool(release["plan"]["live"]) and not view.get("default_error")
    promote = stage == "testing" and view["complete"] and can_publish
    if can_publish:
        if any(entry.get("version_branch") for entry in release["plan"]["live"]):
            steps.append(("rollback", "Version branch"))
        steps.append(("live", "Default"))
    step = "playtest" if stage == "testing" and view["complete"] else stage
    if stage == "live" and any(item["rollout"].get("version_branch") and not item.get("version_release") for item in current):
        step = "rollback"
    content += '<div class="release-progress"><ol class="release-steps" aria-label="Release stages">' + "".join(
        ("<li aria-current=\"step\">" if key == step else "<li>") + value + "</li>" for key, value in steps) + "</ol>"
    if view["complete"]:
        if view["historical"]:
            content += _status("Past release", "neutral")
            content += _link("View current destinations", "project", group=group_id)
        elif pending:
            content += _status("Uploads complete", "success")
            content += f'<a class="publishing-button primary" href="#browser-{_escape(pending[0])}">Finish browser setup</a>'
        elif stage == "live":
            content += _status("Release complete", "success")
            content += f'<a href="{_escape(href(group_id))}">Start another release</a>'
        elif not can_publish:
            content += _status("Testing uploads complete", "success")
    elif watching:
        content += _status("Updating automatically", "active")
    content += '</div>'
    if release.get("repeat"):
        content += '<p class="status">Republishing a previous version. Check every channel and branch before approving.</p>'
    if view.get("mismatch"):
        content += _notice("The build contents differ. Mark the new build complete with a new version and test it before publishing.")
    elif view["blocked"] or view["replaced"]:
        if view["testing_changed"]:
            reason = ("Testing settings changed after this review started." if release["plan"]["testing"] else
                      "Testing was added after this review started. Review this version to send it to Testing first.")
        elif view["default_changed"]:
            reason = "Default settings changed after this review started."
        elif view["blocked"]:
            reason = "Builds or settings changed. Prepare a new review."
        elif any(item.get("superseded") for details in current for item in details["members"]):
            reason = "A newer build was recorded for Testing. Restart Testing to play this version again."
        else:
            reason = "A different build is on itch.io. Start a fresh review to upload this version again."
        picker = _escape(href(group_id, tag=release["tag"], scope=release["scope"]))
        content += _notice(reason) + f'<p><a href="{picker}">Review this version</a></p>'
    if view["web_missing"]:
        content += _notice("A browser build is missing index.html at the archive root.")
    if view["historical"]:
        content += ('<p class="status">A newer Default build was recorded for ' + _escape(", ".join(view["historical"])) +
                    '. Storefront links may open a different version.</p>')
    show_links = view["complete"] and not view["historical"]
    unverified = [item["member"]["target"] for details in current for item in details["members"]
                  if item["member"]["provider"] == "butler" and item["run"]
                  and rollout_channel_status(item["run"]) == "unverified"]
    if view.get("default_error"):
        content += '<p class="status">Testing only. ' + _escape(view["default_error"]) + '</p>'
    if show_links:
        heading = "Test this release" if stage == "testing" else "Check the Default release"
        anchor = ' id="promote"' if promote else ""
        content += (f'<section{anchor} class="publishing-card" aria-labelledby="launch-title">'
                    f'<h2 id="launch-title">{heading}</h2>' + storefronts(current, stage))
        if unverified:
            content += ('<p class="status">Check the version on itch.io. The panel could not verify '
                        + _escape(", ".join(unverified)) + '.</p>')
        if promote:
            content += '<a href="#default-review">Review changes on Default ↓</a>'
        content += '</section>'
    if not view["blocked"] and not view["historical"] and not view["replaced"]:
        content += _refresh_channels(state, view, show_links=show_links)
    content += timeline(view)
    content += '<div id="release-results" class="publishing-flow">' + _receipts(
        state, view, setups, show_links=show_links, unverified=unverified) + '</div>'
    selection = '<p class="release-confirm"><strong>' + _escape(release["tag"]) + '</strong> · ' + _escape(release["label"]) + '</p>'
    changes = ""
    if promote or stage == "live" and view["review"]:
        changes = comparison(release["tag"], view["destinations"])
    if promote:
        content += '<section id="default-review" class="publishing-approval"><h2>Move to Default</h2>'
        content += selection + changes + '<p>When the playtest passes, prepare the same files for Default. You’ll approve uploads separately.</p>'
        content += _form(state, group_id, "promote", fields + _checkbox("confirmation", "I tested these builds and want to use them for Default", required=True),
                         "Prepare for Default", primary=True) + "</section>"
    elif view["review"]:
        retry = any(item["rollout"].get("approved_by") for item in current)
        label = ("Approve remaining uploads" if retry else "Send to testing" if stage == "testing" else
                 "Publish to Default")
        content += '<section class="publishing-approval"><h2>' + ("Approve testing uploads" if stage == "testing" else "Approve Default uploads") + "</h2>"
        warnings, writing, checks = approval_checks(state.publishing, view)
        content += selection + changes + warnings + _disclose("Scheduled writing", writing)
        content += _form(state, group_id, "approve", fields + _hidden("revision", view["review"]) + _hidden("checks", checks) +
                         _checkbox("confirmation", "I reviewed these files and storefronts", required=True), label, primary=True) + '</section>'
    if release.get("tested_by"):
        links = " · ".join('<a href="' + _escape(rollout_href(item["rollout"]["id"])) + '">' +
                           _escape(EDITIONS[item["rollout"]["track"].get("edition", "full")]) + '</a>'
                           for item in view["stages"]["testing"])
        content += '<p>Tested by ' + _escape(release["tested_by"]) + ' · ' + links + '</p>'
    return content + '</div>'


def render_workspace(state, style: str, group: str, workspace: str, *, error: str = "", reconnect: bool = False) -> str:
    view = workspace_details(state.publishing, group, workspace)
    release = view["workspace"]
    url = STATUS_PATH + "?" + urlencode({"group": group, "id": workspace})
    content = _notice(error)
    if reconnect:
        content += '<p>' + GITHUB_SIGN_IN_LINK + ', then retry preparation here.</p>'
    content += f'<div data-rollout-status="{_escape(url)}">' + render_status(state, view)
    content += '<p data-rollout-status-error role="status"></p></div><p><a href="' + _escape(href(group, workspace)) + '">Refresh release</a></p>'
    back = _escape(href(group, tag=release["tag"], scope=release["scope"]))
    back_label = "Back to completed builds" if view["group"].get("git_source") else "Back to GitHub releases"
    return _page(state, style, view["group"], release["tag"] + " · " + release["label"], content,
                 actions=[f'<a href="{back}">{back_label}</a>'])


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
    if expected is None or supplied - expected or expected - (supplied | {"confirmation", "checks"}) or any(
            len(value) > 160 for value in values.values()):
        raise ValueError("Invalid release action")
    if step in {"prepare", "repeat", "branches", "rehearse"}:
        tag, scope = validate_release_tag(values["tag"]), values["scope"]
        try:
            project = release_group(manager, group)
            release = (tag, False, {}) if project.get("git_source") else next(iter(release_catalog(manager, group, tag)), None)
            if release is None:
                raise RolloutError("GitHub no longer lists this release. Select the current release.")
            preview = release_preview(manager, group, tools, scope, release)
            if step in {"branches", "rehearse"}:
                if preview["id"] != values["revision"]:
                    raise RolloutError("The release changed. Review its current files and destinations.")
                back = '<a href="' + _escape(href(group, tag=tag, scope=scope)) + '">Back to release review</a>'
                if step == "rehearse":
                    return _page(state, style, project, "Launch rehearsal", rehearsal(manager, preview), actions=[back]), ""
                return _page(state, style, project, "Steam branches", branch_inventory(manager, preview), actions=[back]), ""
            if step == "repeat" and values.get("confirmation") != "yes":
                raise RolloutError("Confirm that you want to prepare this version again.")
            record = start_release(manager, preview, values["revision"], tools, repeat=identifier(values["id"]) if step == "repeat" else "")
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
            _, _, checks = approval_checks(manager, workspace_details(manager, group, workspace))
            if "checks" in values and checks != values["checks"]:
                raise RolloutError("Launch checks changed. Review the current warnings and writing windows before approving.")
            approve_stage(manager, group, workspace, values["revision"], principal, tools)
            manager.start_worker(queue="dispatch")
        elif step == "promote":
            prepare_live(manager, group, workspace, principal, tools)
            manager.start_worker(queue="preparation")
        elif step == "check-stage":
            check_stage_channels(manager, group, workspace, values["revision"], tools)
            manager.start_worker(queue="preparation")
        else:
            rollout = identifier(values["rollout"])
            view = workspace_details(manager, group, workspace)
            details = next((item for item in view["current"] if item["rollout"]["id"] == rollout), None)
            if details is None:
                raise RolloutError("Choose a destination from this stage of the release.")
            version = values.get("version_branch", "")
            if step in {"steam-version", "verify-version"} and (not version or version != details["rollout"].get("version_branch")):
                raise RolloutError("Check the version branch for this release.")
            switches = {"steam", "verify-steam", "steam-version", "verify-version", "previous", "first-default", "verify-previous"}
            if step in switches and (view["blocked"] or view["replaced"]):
                raise RolloutError("Resolve the shared release review before recording a switch.")
            if step in {"verify-steam", "verify-version", "verify-previous"}:
                if not steam_ready(details):
                    raise RolloutError("Finish the release uploads before verifying the Steam switch.")
                track = details["rollout"]["track"]
                row = next(item for item in details["members"] if item["member"]["project"] == track["steam"])
                build = row["run"]["receipt"]
                app = row["project"]["target"]
                holding = {}
                if not version:
                    if name := details["rollout"].get("version_branch"):
                        holding[name] = build
                    if (saved := details["rollout"].get("previous")) and saved["build_id"]:
                        holding[saved["branch"]] = saved["build_id"]
                try:
                    if step == "verify-previous":
                        kept = previous_build(manager, app, details["rollout"].get("previous_branch", ""), build)
                        confirm_stage_previous(manager, group, workspace, rollout, kept, principal, checked=True)
                        return "", href(group, workspace)
                    verified = verify_live_build(manager, app, version or track["branch"], build, holding=holding)
                except (PreviousBuildMismatch, RolloutError) as exc:
                    raise RolloutError(str(exc)) from None
                except STEAM_ERRORS:
                    raise RolloutError("Could not check Steamworks. Check the publisher key or record the switch manually.") from None
                if not verified:
                    kept = "".join(f", with {name} on {held}" for name, held in holding.items())
                    raise RolloutError(f"Steamworks has not reported BuildID {build} live on {version or track['branch']}{kept}.")
                confirm_stage_steam(manager, group, workspace, rollout, build, principal, checked=True, version_branch=version)
            elif step in {"previous", "first-default"}:
                if step == "previous" and not values["build_id"]:
                    raise RolloutError("Enter the BuildID the branch keeps now.")
                confirm_stage_previous(manager, group, workspace, rollout, values.get("build_id", ""), principal)
            elif step in {"steam", "steam-version"}:
                confirm_stage_steam(manager, group, workspace, rollout, values["build_id"], principal, version_branch=version)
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
    except GitHubSignInRequired as exc:
        return render_workspace(state, style, group, workspace, error=str(exc), reconnect=True), ""
    except (RolloutError, ReleaseImportError) as exc:
        return render_workspace(state, style, group, workspace, error=str(exc)), ""
    return "", href(group, workspace)
