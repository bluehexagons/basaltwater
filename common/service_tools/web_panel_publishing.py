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
from common.service_tools.web_panel_publishing_components import _escape, _link, _panel, _publishing_form
from common.service_tools.web_panel_publishing_dashboard import activity_list, add_completed_versions, notice_content
from common.service_tools.web_panel_publishing_destinations import IMPORT_PATH, render_destination, render_schedules
from common.service_tools.web_panel_publishing_history import (
    RunHistory, render_history, render_release_overview, render_steam_releases,
)
from common.service_tools.web_panel_publishing_import import validate_destination_source
from common.service_tools.web_panel_publishing_layout import render_screen
from common.service_tools.web_panel_publishing_navigation import SCREENS, TOOL_SCREENS
from common.service_tools.web_panel_publishing_rollouts import _STYLE_ROLLOUTS, render_projects, rollout_href
from common.service_tools.web_panel_publishing_runners import render_runners
from common.service_tools.web_panel_publishing_storage import render_storage
from common.service_tools.web_panel_publishing_writing import render_writing
from common.service_tools.web_panel_templates import render_notice
from lib.publishing.dashboard import dashboard
from lib.publishing.browser_play import browser_setups, browser_upload
from lib.publishing.rollouts import destination_removable, project_organization, removal_review, steam_upload_context
from lib.publishing.steam import api_key_saved


def publishing_save_feedback(action: str, values: dict[str, str], exc: Exception) -> dict:
    return save_feedback(action, values, exc, validate_destination_source)


def render_publishing(state, page_style: str, *, error: str = "", account_action: str = "", beta_review_error: str = "",
                      workflow_only: bool = False, read_only: bool = False, steam_catalog=(), run_id: str = "",
                      open_release_id: str = "", artifact_id: str = "", preparation_id: str = "", view: str = "",
                      group_id: str = "", track_id: str = "", destination_id: str = "", storefront: str = "",
                      settings_draft: dict | None = None, storage_selection: list[str] | None = None, draft_id: str = "") -> str:
    """Render saved observations and exact text only; GET never runs a tool."""
    view = view or ("accounts" if account_action else "releases" if beta_review_error or open_release_id else
                    "history" if run_id else "builds" if artifact_id or preparation_id else "projects")
    secure = not read_only and state.credential_transport_available() and os.geteuid() != 0
    features = state.features()
    steam = "steamcmd" in features.tools
    steam_key = steam and secure and api_key_saved(state.publishing)
    if workflow_only and group_id:
        if not secure:
            raise ValueError("Open the project over authenticated HTTPS.")
        with state.publishing.store.transaction() as db:
            tracks = [t for t in state.publishing.store.records(db, "publishing_tracks") if t["group"] == group_id]
        return notice_content(group_id, tracks, dashboard(state.publishing, group_id).get(group_id, {}))
    form = _publishing_form(state, secure)
    summaries = {}
    organization = ([], [], [], {})
    rollouts, beta_branches = {}, {}
    try:
        if view == "storage" and not workflow_only:
            storage = render_storage(state.publishing, form, storage_selection) if secure else ""
            snapshot = {}
        elif view == "runners" and not workflow_only:
            runners = render_runners(state.publishing, group_id, form, features.tools, settings_draft or {}) if secure else ""
            snapshot = {}
        elif view == "accounts" and not workflow_only:
            snapshot = state.publishing.account_status()
            sessions = state.publishing_auth.views() if secure else []
        else:
            snapshot = state.publishing.status(include_tools=False, include_uploads=True, run_id=run_id,
                                               writing=view == "writing", draft_id=draft_id,
                                               artifact_id=artifact_id, preparation_id=preparation_id,
                                               all_destinations=not workflow_only and view in {
                                                   "projects", "project-settings", "track-settings", "destination", "destination-settings"})
        if steam and (workflow_only or view == "history"):
            rollouts, beta_branches = steam_upload_context(state.publishing)
        if (secure and (workflow_only or view in {"projects", "project", "destination", "history", "activity"})
                and any(map(browser_upload, snapshot.get("runs", [])))):
            snapshot["browser_setups"] = browser_setups(state.publishing)
        if not workflow_only and view in {"projects", "project", "project-settings", "track-settings",
                                         "destination", "destination-settings", "history", "activity"}:
            organization = project_organization(state.publishing)
            if organization[0] and view in {"projects", "project", "activity"}:
                summaries = dashboard(state.publishing, group_id, setups=snapshot.get("browser_setups"))
                if secure and view in {"projects", "project"} and any(g.get("git_source") for g in organization[0]):
                    add_completed_versions(state.publishing_build_status, organization[0], summaries, group_id)
    except (OSError, RuntimeError, ValueError):
        if workflow_only:
            raise
        snapshot = {key: [] for key in ("projects", "tools", "accounts", "artifacts", "runs", "jobs", "drafts", "releases", "preparations")}
        sessions = []
        runners = ""
        storage = ""
        error = "Publishing state is unavailable. Check the VM account's private state directory and permissions."
    notice = render_notice(error, failed=True) if error else ""
    if not secure:
        notice += '<p class="status">Read-only access. Open the panel over HTTPS as a non-root account to sign in or make changes.</p>'
    show_steam_releases = bool(steam or snapshot.get("releases") or view == "releases")

    def screen(title: str, content: str) -> str:
        return render_screen(state, page_style + _STYLE_ROLLOUTS, title, view, notice + content,
                                  steam=show_steam_releases)

    if view == "storage" and not workflow_only:
        return screen("Storage planner", storage)
    if view == "runners" and not workflow_only:
        return screen("Build runners", runners)
    if view == "git-import" and not workflow_only:
        from common.service_tools.web_panel_publishing_git import render

        return render(state, page_style) if secure else screen("Import from Git", "")
    if view == "accounts" and not workflow_only:
        content = render_accounts(snapshot, sessions, form, features.tools, secure=secure, account_action=account_action,
                                  steam_key=steam_key, notice=notice)
        return render_screen(state, page_style + _STYLE_ROLLOUTS, "Accounts", view, content, steam=show_steam_releases)
    if view == "tools" and not workflow_only:
        return screen("Tools", '<div class="publishing-tool-grid">' + "".join(
            '<section class="publishing-card publishing-screen-card"><h2>' + _link(SCREENS[tool], tool) +
            '</h2><p>' + _escape(description) + '</p></section>' for tool, description in TOOL_SCREENS.items()
        ) + '</div>')

    activity = PublishingActivity(snapshot)
    intro = render_activity(activity, workflow_only=workflow_only, run_id=run_id,
                            preparation_id=preparation_id, artifact_id=artifact_id)
    projects = activity.projects

    def builds() -> str:
        if secure:
            from lib.publishing.build_playtest import current_playtest

            snapshot["playtest"] = current_playtest(state.publishing)
        return render_builds(activity, form, features.tools, secure=secure, artifact_id=artifact_id,
                             preparation_id=preparation_id)

    def history(records: RunHistory) -> str:
        return render_history(records, form, features.tools, secure=secure, steam_key=steam_key,
                              rollouts=rollouts, beta_branches=beta_branches)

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
        removal = removal_review(state.publishing, group_id) if secure and group_id and view == "project-settings" else None
        title, content = render_projects(organization, projects, project_progress(activity), form, features.tools,
                                         secure=secure, view=view, group_id=group_id, track_id=track_id, draft=settings_draft,
                                         summaries=summaries, removal=removal)
        return screen(title, intro + content)
    if view in {"destination", "destination-settings", "new-destination"}:
        title, content = render_destination(snapshot, projects, organization, project_progress(activity), form, features.tools,
                                            secure=secure, view=view, destination_id=destination_id, storefront=storefront,
                                            steam_key=steam_key, steam_catalog=steam_catalog, draft=settings_draft,
                                            removable=secure and view == "destination-settings" and destination_id in projects
                                            and destination_removable(state.publishing, destination_id))
        return screen(title, intro + content)
    if view == "activity":
        return screen("Project releases", intro + activity_list(organization[0], summaries, secure))
    if view == "builds":
        return screen("Prepared build" if artifact_id or preparation_id else "Prepared builds", intro + builds())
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
        return screen(SCREENS[view], intro + render_release_overview(snapshot, projects))
    if view == "build-jobs":
        return screen("Build jobs", intro + render_build_job_section(state, snapshot["projects"]))
    return screen("Writing and translations", intro + render_writing(snapshot, projects, form, secure=secure,
                                                                     prompts=features.prompts, submitted=settings_draft, draft_id=draft_id))
