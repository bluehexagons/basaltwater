"""Publishing management in the existing authenticated web panel."""

from __future__ import annotations

import os

from common.service_tools.web_panel_publishing_accounts import (
    ACCOUNT_STATUS_PATH, render_accounts, render_publishing_account_status,
)
from common.service_tools.web_panel_publishing_actions import (
    FIELDS, STEAM_API_ACTIONS, STEAM_LOOKUPS, publishing_action, save_feedback, utc_instant,
)
from common.service_tools.web_panel_publishing_activity import (
    WORKFLOW_STATUS_PATH, PublishingActivity, project_progress, render_activity,
)
from common.service_tools.web_panel_publishing_build_jobs import BUILD_STATUS_PATH, render_build_job_section, render_build_jobs
from common.service_tools.web_panel_publishing_builds import render_builds
# The existing setup, rollout and release screens also import these helpers from this module.
from common.service_tools.web_panel_publishing_components import (
    _checkbox, _destination, _disclose, _escape, _fact, _fieldset, _github_repository_field,
    _hidden, _input, _itch_channel_help, _link, _panel, _publishing_form, _screen_intro, _select,
    _source_fact, _status, _time, _web_build_check,
)
from common.service_tools.web_panel_publishing_destinations import IMPORT_PATH, render_destination, render_schedules
from common.service_tools.web_panel_publishing_history import (
    RunHistory, render_history, render_release_overview, render_steam_releases,
)
from common.service_tools.web_panel_publishing_navigation import SCREENS, TOOL_SCREENS, href
from common.service_tools.web_panel_publishing_writing import render_writing
from common.service_tools.web_panel_templates import render_document
from lib.publishing_rollouts import project_organization
from lib.publishing_steam import api_key_saved


def publishing_save_feedback(action: str, values: dict[str, str], exc: Exception) -> dict:
    # The import screen consumes the panel helpers above. Keep that dependency out of the action module.
    from common.service_tools.web_panel_publishing_import import validate_destination_source

    return save_feedback(action, values, exc, validate_destination_source)


def _publishing_screen(state, page_style: str, title: str, view: str, content: str, *, steam: bool = False) -> str:
    active = view if view in {"builds", "history", "accounts", "releases"} else "tools" if (
        view in TOOL_SCREENS or view == "tools") else "projects"
    tabs = ["projects", "builds", "history", *(["releases"] if steam else []), "accounts", "tools"]
    navigation = '<nav class="publishing-nav" aria-label="Publishing screens">' + "".join(
        f'<a href="{_escape(href(tab))}"' + (' aria-current="page"' if tab == active else "") + f'>{SCREENS[tab]}</a>'
        for tab in tabs
    ) + '</nav>'
    return render_document(title=title + " · Publishing", style=page_style + _STYLE, navigation=state.navigation("publishing"),
                           header='<header class="dashboard-header"><div><p class="eyebrow">Publishing</p><h1>' + _escape(title) + '</h1></div></header>',
                           content='<div class="publishing publishing-screen" data-publishing-screen>' + navigation + content + '</div>',
                           footer="")


def render_publishing(state, page_style: str, *, error: str = "", account_error: str = "", beta_review_error: str = "",
                      workflow_only: bool = False, read_only: bool = False, steam_catalog=(), run_id: str = "",
                      open_release_id: str = "", artifact_id: str = "", preparation_id: str = "", view: str = "",
                      group_id: str = "", track_id: str = "", destination_id: str = "", storefront: str = "",
                      settings_draft: dict | None = None) -> str:
    """Render saved observations and exact text only; GET never runs a tool."""
    from common.service_tools.web_panel_publishing_rollouts import _STYLE_ROLLOUTS, render_projects, rollout_href

    view = view or ("accounts" if account_error else "releases" if beta_review_error or open_release_id else
                    "history" if run_id else "builds" if artifact_id or preparation_id else "projects")
    secure = not read_only and state.credential_transport_available() and os.geteuid() != 0
    features = state.features()
    steam = "steamcmd" in features.tools
    steam_key = steam and secure and api_key_saved(state.publishing)
    form = _publishing_form(state, secure)
    organization = ([], [], [], {})
    try:
        if view == "accounts" and not workflow_only:
            snapshot = state.publishing.account_status()
            sessions = state.publishing_auth.views() if secure else []
        else:
            snapshot = state.publishing.status(include_tools=False, include_uploads=True, run_id=run_id,
                                               artifact_id=artifact_id, preparation_id=preparation_id)
        if not workflow_only and view in {"projects", "project", "project-settings", "track-settings",
                                         "destination", "destination-settings", "history"}:
            organization = project_organization(state.publishing)
    except (OSError, RuntimeError, ValueError):
        if workflow_only:
            raise
        snapshot = {key: [] for key in ("projects", "tools", "accounts", "artifacts", "runs", "jobs", "drafts", "releases", "preparations")}
        sessions = []
        error = "Publishing state is unavailable. Check the VM account's private state directory and permissions."
    notice = '<aside class="status failed" role="alert" tabindex="-1" autofocus>' + _escape(error) + '</aside>' if error else ""
    if not secure:
        notice += '<p class="status">Read-only access. Open the panel over HTTPS as a non-root account to sign in or make changes.</p>'
    show_steam_releases = bool(steam or snapshot.get("releases") or view == "releases")

    def screen(title: str, content: str) -> str:
        return _publishing_screen(state, page_style + _STYLE_ROLLOUTS, title, view, notice + content,
                                  steam=show_steam_releases)

    if view == "accounts" and not workflow_only:
        content = render_accounts(snapshot, sessions, form, features.tools, secure=secure, account_error=account_error,
                                  steam_key=steam_key)
        return screen("Accounts", content)
    if view == "tools" and not workflow_only:
        return screen("Publishing tools", '<div class="publishing-tool-grid">' + "".join(
            _panel(SCREENS[tool], _link("Open " + SCREENS[tool].lower(), tool)) for tool in TOOL_SCREENS
        ) + '</div>')

    activity = PublishingActivity(snapshot)
    intro = render_activity(activity, workflow_only=workflow_only, run_id=run_id,
                            preparation_id=preparation_id, artifact_id=artifact_id)
    projects = activity.projects

    def builds() -> str:
        return render_builds(activity, form, features.tools, secure=secure, artifact_id=artifact_id,
                             preparation_id=preparation_id)

    def history(records: RunHistory) -> str:
        return render_history(records, form, features.tools, secure=secure, steam_key=steam_key)

    def releases(records: RunHistory) -> str:
        return render_steam_releases(records, form, steam=steam, secure=secure, steam_key=steam_key,
                                     beta_review_error=beta_review_error, open_release_id=open_release_id)

    def schedules() -> str:
        return render_schedules(snapshot["jobs"], projects, activity.artifact_ids, form, secure=secure)

    if workflow_only:
        records = RunHistory(activity, run_id)
        return (intro + builds() + history(records) + releases(records) + render_release_overview(snapshot, projects) +
                schedules() + "".join(project_progress(activity).values()))

    if view in {"projects", "project", "project-settings", "track-settings", "new-project"}:
        title, content = render_projects(organization, projects, project_progress(activity), form, features.tools,
                                         secure=secure, view=view, group_id=group_id, track_id=track_id, draft=settings_draft)
        return screen(title, intro + content)
    if view in {"destination", "destination-settings", "new-destination"}:
        title, content = render_destination(snapshot, projects, organization, project_progress(activity), form, features.tools,
                                            secure=secure, view=view, destination_id=destination_id, storefront=storefront,
                                            steam_key=steam_key, steam_catalog=steam_catalog, draft=settings_draft)
        return screen(title, intro + content)
    if view == "builds":
        return screen("Review build" if artifact_id or preparation_id else "Prepared builds", intro + builds())
    if view == "history":
        history_section = history(RunHistory(activity, run_id))
        recent = organization[2]
        if recent:
            entries = "".join(f'<li><a href="{rollout_href(item["id"])}">{_escape(item["project"])} · '
                              f'{_escape(item["name"])} · {_escape(item["version"])}</a></li>' for item in recent)
            history_section += _panel("Track rollouts", '<ul class="publishing-track-targets">' + entries + '</ul>')
        return screen("Publish history", intro + history_section)
    if view == "releases":
        return screen("Steam releases", intro + releases(RunHistory(activity, run_id)))
    if view == "jobs":
        return screen("Preparation schedules", intro + schedules())
    if view == "release-overview":
        return screen("GitHub release activity", intro + render_release_overview(snapshot, projects))
    if view == "build-jobs":
        return screen("Build jobs", intro + render_build_job_section(state, snapshot["projects"]))
    return screen("Writing and translations", intro + render_writing(snapshot, projects, form, secure=secure,
                                                                     prompts=features.prompts))


_STYLE = '''
.publishing { --publishing-padding: clamp(12px, 2vw, 20px); }
.publishing a { color: var(--accent); text-underline-offset: .18em; }
.publishing-nav, .publishing-activity, .publishing-links, .publishing-actions {
  display: flex; flex-wrap: wrap; align-items: center; gap: 4px 14px;
}
.publishing-nav {
  gap: 4px; padding-bottom: 4px; border-bottom: 1px solid var(--divider);
}
.publishing-nav a, .publishing-activity a {
  display: inline-flex; align-items: center; min-height: 44px; padding: 6px 10px;
  border-radius: 6px; font-weight: 650;
}
.publishing-nav a { text-decoration: none; }
.publishing-nav a:hover { text-decoration: underline; background: var(--accent-soft); }
.publishing-nav a[aria-current="page"] { color:var(--workspace); background:var(--workspace-soft); box-shadow:inset 0 -2px var(--workspace); }
.publishing-links a, .publishing-breadcrumb a, .publishing-github-picker a {
  display:inline-flex; align-items:center; min-height:44px; max-width:100%;
}
.publishing-screen :is(label, .publishing-form, .publishing-card, .publishing-flow) { min-width:0; }
.publishing-screen .publishing-card { border-color:var(--divider); }
.publishing-screen .publishing-disclosure { border-color:var(--divider); }
.publishing-screen .publishing-disclosure > summary { min-height:44px; align-content:center; }
.publishing-screen .publishing-form :is(input:not([type=checkbox]),textarea,select) { min-width:0; font-weight:400; }
.publishing-screen .publishing-form select { width:100%; }
.publishing-fields > label:not(.publishing-checkbox) { align-self:end; }
.publishing-screen .publishing-form .publishing-actions { gap:10px; }
.publishing-screen .publishing-github-picker { grid-template-columns:minmax(0,1fr); padding:12px; background:var(--bg); border-radius:8px; }
.publishing-github-picker select[size] { padding:4px; background-image:none; }
.publishing-github-picker option { padding:5px 6px; }
.publishing-github-picker [data-github-results-status] { color:var(--muted); font-size:.9rem; }
.publishing-github-picker [data-github-results-status][data-error] { color:var(--bad); }
.publishing-github-picker :is(label,select)[hidden] { display:none; }
.publishing-github-picker [data-github-retry][hidden] { display:none; }
.publishing-screen [role=alert]:focus { outline:3px solid var(--accent); outline-offset:2px; }
@media(max-width:35rem) {
  .publishing-nav { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); font-size:.875rem; }
  .publishing-nav a { padding:5px 7px; }
  .publishing-screen .publishing-github-picker { padding:10px; }
}
.publishing-screen { max-width: 72rem; margin-inline: auto; overflow-wrap: anywhere; }
.publishing-screen > .publishing-nav { margin-bottom: 20px; }
.publishing-screen-intro, .publishing-list-row {
  display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 6px 16px;
}
.publishing-screen-intro { margin-bottom: 12px; }
.publishing-breadcrumb { margin: 0; color: var(--muted); }
.publishing-list-row { padding: 14px 16px; border-bottom: 1px solid var(--line); }
.publishing-list-row h2, .publishing-list-row h3 { margin: 0; font-size: 1.08rem; }
.publishing-list-row p { margin: 4px 0 0; color: var(--muted); }
.publishing-screen-card h2 { margin: 0; font-size: 1.12rem; }
.publishing-tool-grid { display: grid; grid-template-columns: repeat(auto-fit,minmax(min(100%,16rem),1fr)); gap: 12px; }
.publishing-tool-grid .publishing-card { margin: 0; }
.publishing-focus-heading {
  display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap;
  margin: 0; padding: 12px var(--publishing-padding); font-size: 1.1rem;
}
a.publishing-button { display: inline-flex; align-items: center; padding: 8px 12px; border-radius: 6px; text-decoration: none; font-weight: 700; }
.publishing a.publishing-button.primary { color: var(--bg); background: var(--accent); }
.publishing a.publishing-button:hover { text-decoration: underline; }
.publishing-activity { list-style: none; padding: 0; margin: 12px 0 0; }
.publishing-activity a { background: var(--accent-soft); }
.publishing-activity a.attention { color: var(--warning); background: color-mix(in srgb, var(--warning) 12%, var(--panel)); }
.publishing-section { margin-top: 30px; }
.publishing-section > h2 { margin-bottom: 12px; }
.publishing-section > p:not(.empty) { color: var(--muted); margin: 0 0 12px; }
.publishing [id] { scroll-margin-block-start: 18px; }
.publishing-card {
  min-width: 0; padding: var(--publishing-padding); margin: 10px 0;
  background: var(--panel); border: 1px solid var(--line); border-radius: 10px;
}
.publishing-card:is(:target, :has(> :target)) { outline: 2px solid var(--accent); outline-offset: 2px; }
.publishing-section:target > h2 { color: var(--accent); }
.publishing-card h3, .publishing-card h4 { margin: 0; }
.publishing-card p { margin: 8px 0; }
.publishing-card > :last-child, .publishing-record-content > :last-child { margin-bottom: 0; }
.publishing-grid, .publishing-comparison {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 280px), 1fr)); gap: 12px;
}
.publishing-grid > .publishing-card { margin: 0; }
.publishing-project-actions { display: flex; flex-wrap: wrap; gap: 8px; margin: 12px 0; }
.publishing-project-actions .publishing-form { margin: 0; }
.publishing-project-progress:not(:empty) { margin: 10px 0; }
.publishing-project-progress a {
  display: inline-flex; align-items: center; min-height: 44px; max-width: 100%;
  padding: 8px 12px; border-radius: 6px; background: var(--accent-soft);
  font-weight: 650; overflow-wrap: anywhere;
}
.publishing-session, .publishing-approval {
  padding: var(--publishing-padding); border: 1px solid var(--line); border-radius: 8px; background: var(--bg);
}
.publishing-session, .publishing-approval { border-inline-start: 3px solid var(--accent); }
.publishing-approval { background: color-mix(in srgb, var(--accent-soft) 45%, var(--panel)); }
.publishing-heading, .publishing-subheading {
  display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 6px 16px;
}
.publishing-subheading h3 { margin: 4px 0; font-size: 1rem; }
.publishing-destination { font: .9rem "DejaVu Sans Mono", monospace; }
.publishing-muted, .publishing-record > span, .publishing-record-status time { color: var(--muted); }
.publishing-muted, .publishing-activity, .publishing-record > span, .publishing-record-status time { font-size: .85rem; }
.publishing-error { color: var(--bad); }
.publishing-error:empty { margin: 0; }
.publishing-status {
  --status-ink: var(--muted);
  padding: 3px 8px; border-radius: 6px; color: var(--status-ink);
  background: color-mix(in srgb, var(--status-ink) 10%, var(--panel));
  font-size: .8rem; font-weight: 650;
}
.publishing-status.active { --status-ink: var(--accent); }
.publishing-status.attention { --status-ink: var(--warning); }
.publishing-status.error { --status-ink: var(--bad); }
.publishing-status.success { --status-ink: var(--ok); }
.publishing-preparations {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 245px), 1fr)); gap: 8px;
  list-style: none; padding: 0; margin: 8px 0 16px;
}
.publishing-preparations li { padding: 10px 12px; border: 1px solid var(--line); border-radius: 8px; background: var(--panel); }
.publishing-preparations li:target { outline: 2px solid var(--accent); outline-offset: 2px; }
.publishing-preparations p { margin: 4px 0; }
[data-build-job-list] { display: grid; gap: 12px; }
[data-build-job-list] article { min-width: 0; overflow-wrap: anywhere; }
[data-build-job-list] .publishing-preparations a { display: flex; justify-content: space-between; gap: 12px; }
[data-build-job-list] .publishing-preparations a:focus-visible { outline-offset: 4px; }
.publishing-record-card { padding: 0; }
.publishing-summary {
  width: 100%; display: grid; grid-template-columns: 12px minmax(0, 1fr) minmax(0, 42%);
  align-items: center; gap: 4px 12px; padding: 12px var(--publishing-padding);
  border-radius: 9px; color: var(--text); list-style: none;
}
.publishing-summary::-webkit-details-marker { display: none; }
.publishing-summary::before {
  content: ""; width: 7px; height: 7px; margin-left: 1px; color: var(--accent);
  border: solid currentColor; border-width: 0 2px 2px 0; transform: rotate(-45deg);
}
.publishing-record-card[open] > .publishing-summary::before { transform: translateY(-2px) rotate(45deg); }
.publishing-summary:hover, .publishing-record-card[open] > .publishing-summary { background: var(--accent-soft); }
.publishing-record { display: grid; gap: 2px; min-width: 0; }
.publishing-record-status { display: grid; justify-items: end; gap: 4px; text-align: end; }
.publishing-record-content { padding: var(--publishing-padding); border-top: 1px solid var(--line); }
.publishing-facts {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 190px), 1fr)); gap: 8px 16px;
  padding: 10px 12px; margin: 0 0 12px; border-radius: 8px; background: var(--bg);
}
.publishing-facts dt { color: var(--muted); font-size: .82rem; }
.publishing-facts dd { margin: 2px 0 0; }
.publishing-disclosure { margin-top: 4px; border-top: 1px solid var(--line); }
.publishing-disclosure > summary { font-weight: 650; }
.publishing-disclosure > summary:hover { text-decoration: underline; }
.publishing-card > .publishing-disclosure:first-child { border-top: 0; margin-top: -5px; }
.publishing-older { padding-inline: 4px; }
.publishing-block { margin-bottom: 12px; padding-bottom: 8px; }
.publishing-form {
  display: flex; flex-wrap: wrap; align-items: end; gap: 12px; margin: 12px 0 16px;
}
.publishing-form > label { flex: 1 1 210px; }
.publishing-form > .publishing-wide, .publishing-form > .publishing-checkbox { flex: 1 1 100%; }
.publishing-github-repository { grid-column:1/-1; min-width:0; }
.publishing-github-repository > label { display:grid; gap:4px; }
.publishing-github-picker { display:grid; gap:8px; margin-top:10px; }
.publishing-github-picker label { display:grid; gap:4px; }
.publishing-github-picker select { max-width:100%; }
.publishing-github-picker [data-github-results-status] { margin:0; }
.publishing-form label { min-width: 0; font-weight: 650; }
.publishing-form small { display: block; color: var(--muted); font-weight: 400; }
.publishing-form input:not([type="checkbox"], [type="hidden"]), .publishing-form textarea {
  display: block; width: 100%; min-height: 44px; margin-top: 6px; padding: 8px; font: inherit;
  background: var(--panel); color: var(--text); border: 1px solid var(--line); border-radius: 8px;
}
.publishing-form select { min-width: 0; }
.publishing-form textarea { resize: vertical; }
.publishing :is(summary, button, textarea):focus-visible { outline: 3px solid var(--accent); outline-offset: 2px; }
.publishing-fields {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 210px), 1fr)); gap: 10px;
  flex: 1 1 100%; min-width: 0; padding: 10px 12px 12px; margin: 0;
  border: 1px solid var(--line); border-radius: 8px;
}
.publishing-fields legend { padding: 0 4px; font-weight: 650; }
.publishing-form[action="/actions/publishing/project"] .publishing-fields {
  grid-template-columns:repeat(auto-fit,minmax(min(100%,16rem),1fr)); gap:14px 18px; padding:12px 16px 16px;
  border-color:var(--divider);
}
.publishing-source-hint { flex-basis:100%; margin:6px 0 0; }
.publishing-fields > :is(.publishing-wide,.publishing-options) { grid-column:1/-1; }
.publishing-options { display:grid; grid-template-columns:subgrid; align-items:center; }
.publishing-fields .publishing-wide textarea { font-family:monospace; }
.publishing-fields > .publishing-field-help { grid-column: 1 / -1; }
.publishing-checkbox { display: flex; align-items: center; min-height: 44px; gap: 9px; }
.publishing-checkbox input { flex: none; width: 18px; height: 18px; margin: 0; accent-color: var(--accent); }
.publishing-button { min-height: 44px; max-width: 100%; white-space: normal; overflow-wrap: anywhere; border: 1px solid var(--accent); }
.publishing-button.secondary { background: var(--panel); color: var(--accent); }
.publishing-button.danger { background: var(--panel); color: var(--bad); border-color: var(--bad); }
.publishing-button:hover { filter: brightness(.94); }
.publishing-comparison pre { max-height: 32rem; overflow-wrap: anywhere; margin-top: 6px; font-size: .875rem; }
@media (max-width: 700px) {
  .publishing-summary { grid-template-columns: 12px minmax(0, 1fr); }
  .publishing-record-status { grid-column: 2; display: flex; align-items: center; flex-wrap: wrap; gap: 4px 8px; text-align: start; }
}
'''
