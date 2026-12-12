"""Publishing activity, refresh links and progress for each destination."""

from __future__ import annotations

from urllib.parse import urlencode

from common.service_tools.web_panel_publishing_components import _escape, _link, _run_href
from common.service_tools.web_panel_publishing_navigation import href as screen_href, record_href
from lib.publishing_browser_play import setup_for


WORKFLOW_STATUS_PATH = "/publishing/workflow-status"
_RECONCILE = {"unknown", "uploaded-unverified"}
_IN_PROGRESS = {"queued", "running"}


class PublishingActivity:
    """Index one saved snapshot for full screens and workflow refreshes."""

    def __init__(self, snapshot: dict):
        self.snapshot = snapshot
        self.projects = {item["id"]: item for item in snapshot["projects"]}
        self.artifact_ids = {artifact["id"] for artifact in snapshot["artifacts"]}
        self.attention = [run for run in snapshot["runs"] if run["state"] in _RECONCILE]
        self.active = [run["id"] for run in snapshot["runs"]
                       if run["state"] in _IN_PROGRESS or run.get("itch_check", {}).get("state") in _IN_PROGRESS]
        self.active_preparations = [item for item in snapshot.get("preparations", []) if item["state"] in _IN_PROGRESS]
        self.preparing_projects = {item["project"]: item["id"] for item in self.active_preparations
                                   if not item.get("restore_archive")}
        self.unresolved_uploads = {(run["project_config"]["provider"], run["project_config"]["target"]): run["id"]
                                   for run in reversed(self.attention) if run["operation"] == "upload"}


def render_activity(activity: PublishingActivity, *, workflow_only: bool, run_id: str,
                    preparation_id: str, artifact_id: str) -> str:
    snapshot = activity.snapshot
    attention = activity.attention
    active = activity.active
    pending_preparations = bool(activity.active_preparations)
    pending_comparisons = [artifact["id"] for artifact in snapshot["artifacts"]
                           if artifact.get("itch_preview", {}).get("state") in _IN_PROGRESS]
    pending_steam_previews = [artifact["id"] for artifact in snapshot["artifacts"]
                              if artifact.get("steam_preview", {}).get("state") in _IN_PROGRESS]
    workflow_active = bool(active or pending_preparations or pending_comparisons or pending_steam_previews)
    schedules_enabled = any(job["state"] == "enabled" for job in snapshot["jobs"])
    selected = ({"run": run_id} if run_id else {"preparation": preparation_id} if preparation_id else
                {"build": artifact_id} if artifact_id else {})
    workflow_url = WORKFLOW_STATUS_PATH + ("?" + urlencode(selected) if selected else "")
    intro = (f'<div id="publishing-activity" data-publishing-workflow="{_escape(workflow_url)}"'
              f' data-active="{str(workflow_active).lower()}" data-watch-schedules="{str(schedules_enabled).lower()}">')
    if attention or workflow_active:
        intro += '<ul class="publishing-activity" aria-label="Release activity">'
        if attention:
            intro += '<li>' + _link(f'{len(attention)} to reconcile', "history", run=attention[0]["id"],
                                   anchor="run-" + attention[0]["id"]) + '</li>'
        if active:
            runs_label = "run" if len(active) == 1 else "runs"
            intro += '<li>' + _link(f'{len(active)} {runs_label} in progress', "history", run=active[0],
                                   anchor="run-" + active[0]) + '</li>'
        if pending_preparations:
            intro += '<li>' + _link("Build preparations in progress", "builds", anchor="build-preparations") + '</li>'
        if pending_comparisons:
            intro += '<li>' + _link("itch.io file comparison in progress", "builds", build=pending_comparisons[0]) + '</li>'
        if pending_steam_previews:
            intro += '<li>' + _link("SteamPipe preview in progress", "builds", build=pending_steam_previews[0]) + '</li>'
        intro += '</ul>'
    intro += '</div>'
    if not workflow_only and (workflow_active or schedules_enabled):
        intro += ('<p class="publishing-error" data-workflow-update-error role="status"></p>'
                  '<span class="panel-announcement" data-workflow-announcement role="status"></span>')
    return intro


def project_progress(activity: PublishingActivity) -> dict[str, str]:
    """Link each destination to the exact preparation, build or upload."""
    snapshot = activity.snapshot
    projects = activity.projects
    current_builds = {}
    latest_preparations = {}
    latest_uploads = {}
    for artifact in sorted(snapshot["artifacts"], key=lambda item: item["created"], reverse=True):
        project = projects[artifact["project"]]
        if artifact["project_revision"] == project.get("revision"):
            current_builds.setdefault(project["id"], artifact)
    for request in sorted(snapshot.get("preparations", []), key=lambda item: item["created"], reverse=True):
        project = projects[request["project"]]
        if not request.get("restore_archive") and request["project_revision"] == project.get("revision"):
            latest_preparations.setdefault(project["id"], request)
    for run in sorted(snapshot["runs"], key=lambda item: item["created"], reverse=True):
        project = projects[run["project"]]
        config = run["project_config"]
        if run["operation"] == "upload" and (config["provider"], config["target"]) == (project["provider"], project["target"]):
            latest_uploads.setdefault(project["id"], run)

    progress = {}
    artifacts = {artifact["id"]: artifact for artifact in snapshot["artifacts"]}
    reservations = snapshot.get("artifact_uploads", {})
    for project_id, project in projects.items():
        build = current_builds.get(project_id)
        preparation = latest_preparations.get(project_id)
        if preparation and build and preparation.get("finished", preparation["created"]) < build["created"]:
            preparation = None
        upload = latest_uploads.get(project_id)
        setup = setup_for(upload, snapshot.get("browser_setups", {}))
        target = (project["provider"], project["target"])
        label = href = ""
        if active := activity.preparing_projects.get(project_id):
            label, href = "View preparation progress", record_href("preparation-" + active)
        elif unresolved := activity.unresolved_uploads.get(target):
            label, href = "Reconcile previous upload", _run_href(unresolved)
        elif upload and upload["state"] in _IN_PROGRESS:
            label, href = "View upload progress", _run_href(upload["id"])
        elif preparation and preparation["state"] == "failed":
            label, href = "Review preparation failure", record_href("preparation-" + preparation["id"])
        elif setup and not setup["confirmed"] and (not build or build["id"] == upload.get("artifact")):
            label = "Finish browser setup"
            href = screen_href("history", run=upload["id"], anchor="browser-" + upload["id"])
        else:
            if preparation and preparation["state"] == "prepared":
                prepared = artifacts.get(preparation.get("artifact"))
                if prepared and prepared["project_revision"] == project.get("revision"):
                    build = prepared
            previous = reservations.get(build["id"]) if build else None
            if previous:
                label, href = "View upload status", _run_href(previous["id"])
            elif build:
                label = ("Inspect prepared build " if build.get("invalid_snapshot") or build.get("archive_needs_restore")
                         else "Review prepared build ") + build["build_id"]
                href = record_href("build-" + build["id"])
            elif upload:
                label, href = "View latest upload", _run_href(upload["id"])
        link = f'<a href="{_escape(href)}">{_escape(label)}</a>' if href else ""
        progress[project_id] = (f'<div class="publishing-project-progress" data-publishing-project-progress="{_escape(project_id)}"'
                                f' aria-live="polite">{link}</div>')
    return progress
