"""Saved builder and GitHub Actions observations for the publishing panel."""

from __future__ import annotations

from pathlib import Path
import time

from common.service_tools.web_panel_publishing_components import _escape, _link, _record, _time
from lib.publishing.build_reports import ACTIVE, STALE_AFTER
from lib.publishing.build_status import BuildSource, project_build_sources


BUILD_STATUS_PATH = "/publishing/build-status"
_BUILD_JOB_STATES = {
    "building": ("Building", "active"), "packaging": ("Packaging and sending", "active"),
    "submitted": ("Sent to inbox", "success"), "failed": ("Build or handoff failed", "error"),
    "cancelled": ("Cancelled", "neutral"), "received": ("ZIP received", "success"),
    "rejected": ("Handoff rejected", "error"),
    "recording": ("Recording export", "active"), "completed": ("Export completed", "success"),
}
_GITHUB_JOB_STATES = {
    "requested": ("Queued", "active"), "queued": ("Queued", "active"),
    "pending": ("Queued", "active"), "waiting": ("Waiting", "active"),
    "in_progress": ("Running", "active"), "success": ("Passed", "success"),
    "failure": ("Failed", "error"), "timed_out": ("Timed out", "error"),
    "cancelled": ("Cancelled", "neutral"), "neutral": ("Neutral", "neutral"),
    "skipped": ("Skipped", "neutral"), "action_required": ("Action required", "attention"),
    "stale": ("Stale", "attention"), "startup_failure": ("Could not start", "error"),
}
_INBOX_RECEIPT_WAIT = 300


def _sources(state, projects):
    with state.publishing.store.transaction() as db:
        if projects is None:
            projects = state.publishing.store.records(db, "projects", limit=200)
        # A project can start builds before it has any storefront destinations.
        registered = db.execute("""
            SELECT DISTINCT json_extract(g.document, '$.title'), json_extract(g.document, '$.github_repository'),
                   json_extract(route.value, '$.workflow')
            FROM records g JOIN records p ON p.id=g.id, json_each(p.document, '$.routes') route
            WHERE g.kind='publishing_groups' AND p.kind='runner_pools'
              AND NOT coalesce(json_extract(g.document, '$.archived'), 0)
            LIMIT 200""").fetchall()
    sources = {}
    for project in projects:
        for source in project_build_sources(project):
            sources.setdefault(source, []).append(project.get("title") or project["id"])
    for title, repo, workflow in registered:
        source = BuildSource("github", repo.lower(), private=True, workflow=workflow)
        sources.setdefault(source, []).append(title)
    return sources


def render_build_jobs(state, projects: list[dict] | None = None, *, refresh: bool = False) -> str:
    return _render_sources(state, _sources(state, projects), refresh)


def _render_sources(state, sources, refresh):
    if refresh:
        state.publishing_build_status.request(sources)
    readings = state.publishing_build_status.readings()
    content = '<div data-build-job-list>'
    if not sources:
        content += '<p class="empty">Add a <a href="/publishing">project with a build source</a> to see its status.</p>'
    for source, names in sources.items():
        reading = readings.get(source, {})
        data = reading.get("data", {})
        title = {"github": "GitHub Actions · " + source.location, "archive": "Shared ZIPs · " + Path(source.location).name,
                 "local": "Completed export"}[source.kind]
        if source.workflow:
            title += " · " + source.workflow
        content += '<article class="publishing-card"><h2>' + _escape(title) + '</h2><p>' + _escape(", ".join(dict.fromkeys(names))) + '</p>'
        if not reading:
            content += '<p class="empty">Waiting for the first check.</p>'
        elif reading["error"]:
            content += '<p class="publishing-error">' + _escape(reading["error"]) + '</p>'
        if source.kind == "github":
            runs = data.get("runs", [])
            if runs:
                content += '<ul class="publishing-preparations">'
                for run in runs:
                    label, tone = _GITHUB_JOB_STATES.get(run["state"], ("Unknown", "neutral"))
                    context = f"Run #{run['number']}" + (" · " + run["ref"] if run["ref"] else "")
                    key = ("private:" if source.private else "public:") + source.workflow
                    content += (f'<li><a href="{_escape(run["url"])}" data-build-run="{_escape(key)}">'
                                + _record(run["name"], context, label, tone, timestamp=run["updated"]) + '</a></li>')
                content += '</ul>'
            elif reading.get("observed"):
                content += '<p class="empty">No recent workflow runs.</p>'
        elif reading.get("observed"):
            report = data.get("job")
            if report:
                label, tone = _BUILD_JOB_STATES[report["state"]]
                age = time.time() - report["updated"]
                if report["state"] in ACTIVE and age > STALE_AFTER:
                    label, tone = "Build status stale", "attention"
                elif report["state"] == "submitted" and age > _INBOX_RECEIPT_WAIT:
                    label, tone = "Inbox receipt overdue", "attention"
                content += '<div class="publishing-build-reading">' + _record(
                    report["version"], "Builder job " + report["job"][:12], label, tone, timestamp=report["updated"]) + '</div>'
            if data.get("job_error"):
                content += '<p class="publishing-error">' + _escape(data["job_error"]) + '</p>'
            version = data.get("version")
            label = "Latest received ZIP" if source.kind == "archive" else "Latest completed export"
            if data.get("completion_error"):
                content += '<p class="publishing-error">' + _escape(data["completion_error"]) + '</p>'
            else:
                content += '<p>' + label + (' <code>' + _escape(version) + '</code>' if version else ' · None recorded') + '</p>'
        if reading.get("checked"):
            checked = reading["observed"] if reading["error"] and reading["observed"] else reading["checked"]
            content += '<p class="muted">' + ("Last successful check " if reading["error"] and reading["observed"] else "Checked ") + _time(checked) + '</p>'
        content += '</article>'
    return content + '</div>'


def render_build_job_section(state, projects: list[dict]) -> str:
    sources = _sources(state, projects)
    watch = f' data-publishing-build-jobs="{BUILD_STATUS_PATH}"' if sources else ""
    return ('<section id="build-jobs" class="publishing-section"' + watch +
            '><div class="publishing-screen-intro"><p class="publishing-breadcrumb">Recent builds by source</p>' +
            _link("Manage runners", "runners", style="secondary") + '</div>'
            '<p class="publishing-error" data-build-job-error role="status"></p>'
            + _render_sources(state, sources, False) + '</section>')
