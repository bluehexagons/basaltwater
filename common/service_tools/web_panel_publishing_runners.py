"""Project-scoped Actions registration, capacity and build receipts."""

from __future__ import annotations

from common.service_tools.web_panel_publishing_components import (
    _checkbox, _disclose, _escape, _hidden, _input, _link, _panel, _select, _status, _time,
)
from common.service_tools.web_panel_publishing_navigation import href
from lib.publishing_release_workflow import workspace_route_available
from lib.publishing_runners import ACTIVE, pool_for, revision, route_state


_STATES = {
    "idle": ("Idle", "success"), "busy": ("Busy", "active"), "offline": ("Offline", "neutral"),
    "unavailable": ("Check label or ID", "attention"), "reserved": ("Reserved", "active"),
    "unknown": ("Check dispatch", "attention"), "queued": ("Queued on GitHub", "active"), "running": ("Running", "active"),
    "waiting": ("Waiting for runner", "active"), "branch-changed": ("Branch changed", "attention"),
    "passed": ("Passed", "success"), "failed": ("Failed", "error"), "cancelled": ("Cancelled", "neutral"),
    "rejected": ("Dispatch rejected", "error"), "released": ("Reservation released", "neutral"),
}


def _receipt(group, job, form, identity, ready, position=None):
    from common.service_tools.web_panel_publishing_workflow import href as review

    actions = "https://github.com/" + group["github_repository"] + "/actions"
    state = job["state"]
    version = job["version"]
    fields = identity + _hidden("job", job["id"])
    controls = ""
    note = ""
    if job["run"]:
        controls += f'<a href="{_escape(actions)}/runs/{job["run"]}">Run #{job["run"]}</a>'
    if state == "waiting":
        controls = form("runner-cancel", fields, "Cancel request")
    elif state == "branch-changed":
        note = '<p>The default branch changed. Review the new branch and submit a new build if needed.</p>'
    elif state in ACTIVE:
        if job["run"]:
            controls += form("runner-check", fields, "Check run")
        else:
            note = (f'<p role="alert">GitHub did not confirm this request. Check <a href="{_escape(actions)}">Actions</a> '
                    'for this workflow and version before trying again.</p>')
        note += _disclose("Release reservation", '<p>This only frees the runner in this publisher. It cannot cancel a GitHub run.</p>' +
                          form("runner-release", fields + _checkbox("confirmation", "I checked Actions and no build is pending or running.",
                                                                   required=True), "Release reservation", style="danger"))
    elif state == "passed":
        controls += (f'<a href="{_escape(review(group["id"], tag=version))}">Open release</a>' if ready else
                     _link("Open project", "project", group=group["id"]))
    elif state == "rejected":
        note = '<p>Check Actions write access, rate limits and the workflow’s dispatch inputs.</p>'
    details = [job["workflow"], job["branch"]]
    if position:
        details.append(f"Queue position {position}")
    elif job.get("name"):
        details.append(job["name"])
    return ('<li><div class="runner-row"><div><strong>' + _escape(version) + '</strong> ' + _status(*_STATES[state]) +
            '<small>' + _escape(" · ".join(details)) +
            ' · ' + _time(job["created"]) + '</small></div><div class="publishing-links">' + controls + '</div></div>' + note + '</li>')


def _registration(pool, form, identity, draft):
    choices = [(f"{item['id']}:{label}", f"{item['name']} · {item['os']} · {label} ({item['state']})")
               for item in pool["inventory"] for label in item["labels"]]
    if choices:
        body = form("runner-register", identity +
                    _select("choice", "Runner and unique label", choices, selected=draft.get("choice", "")) +
                    _input("workflow", "Workflow filename", draft.get("workflow", "build.yml")),
                    "Register runner", style="primary")
    else:
        body = '<p>No unique custom labels found. Assign a distinct label to each runner, then refresh.</p>'
    body += ('<p class="publishing-muted">Use a trusted build workflow with <code>workflow_dispatch</code> inputs '
             '<code>runner_label</code> and <code>version</code>. Route the job to the selected self-hosted label. '
             'Register more runners for the same workflow to share builds. '
             '<a href="https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/publishing-runners.md">'
             'Workflow example and permissions</a></p>')
    if pool["routes"]:
        return _disclose("Register another runner", body, opened=draft.get("action") == "runner-register")
    return '<h3>Register a runner</h3>' + body


def render_runners(manager, group_id, form, tools, draft):
    from common.service_tools.web_panel_publishing_github import PATH as github_import

    with manager.store.transaction() as db:
        groups = sorted((g for g in manager.store.records(db, "publishing_groups")
                         if g.get("github_private") and not g.get("archived")), key=lambda g: g["title"].casefold())
        group = next((g for g in groups if g["id"] == group_id), None) if group_id else (groups[0] if groups else None)
        if group:
            pool = pool_for(db, group["id"])
            ready = workspace_route_available([t for t in manager.store.records(db, "publishing_tracks") if t["group"] == group["id"]])
    if not groups or "gh" not in tools:
        next_step = (f'<a class="publishing-button primary" href="{github_import}">Import from GitHub</a>'
                     if "gh" in tools else '<p>Install GitHub CLI on the publisher with <code>--gh</code>.</p>')
        return _panel("Connect a private GitHub project",
                      '<p>Use your self-hosted Actions runners to build releases. Link a private repository from '
                      'Project settings or import one here.</p>' + next_step)
    if not group:
        return _panel("Project unavailable", _link("Choose an active private project", "runners"))
    identity = _hidden("group", group["id"]) + _hidden("revision", revision(group, pool))
    project = _link(group["title"], "project", group=group["id"])
    picker = ""
    if len(groups) > 1:
        options = [(g["id"], g["title"] + " · " + g["github_repository"]) for g in groups]
        picker = ('<form class="publishing-form" method="get" action="/publishing">' + _hidden("view", "runners") +
                  _select("group", "Project", options, selected=group["id"]) +
                  '<button class="publishing-button secondary">Switch project</button></form>')
    repo = _escape(group["github_repository"])
    branch = " · " + _escape(pool["branch"]) if pool["branch"] else ""
    content = ('<div class="runner-workspace"><div class="runner-row"><div><strong>' + project +
               '</strong><small>' + repo + branch + '</small></div>' + picker + '</div>')
    if pool["routes"]:
        workflows = sorted({r["workflow"] for r in pool["routes"]})
        idle = {r["runner"] for r in pool["routes"] if route_state(pool, r) == "idle"}
        capacity = _status(f"{len(idle)} idle", "success") if idle else _status("No idle runners at last check", "attention")
        build = form("runner-build", identity +
                     _select("workflow", "Build workflow", [(w, w) for w in workflows], selected=draft.get("workflow", "")) +
                     _input("version", "Release version", draft.get("version", "")), "Start build", style="primary")
        content += ('<section class="publishing-card runner-dispatch"><div class="runner-row"><h2>New build</h2>' +
                    capacity + '</div>' + build +
                    '<p class="publishing-muted">Runs on <strong>' + _escape(pool["branch"]) +
                    '</strong>. If no matching runner is free, the build waits and starts automatically when one is available. '
                    'Nothing uploads to a storefront until you choose to.</p></section>')
    content += '<div class="runner-columns">'
    rows = ""
    for route in pool["routes"]:
        status = route_state(pool, route)
        remove = form("runner-remove", identity + _hidden("route", route["id"]), "Unregister") if status != "reserved" else ""
        rows += ('<li class="runner-row"><div><strong>' + _escape(route["name"]) + '</strong> ' +
                 _status(*_STATES[status]) + '<small>' + _escape(route["label"] + " · " + route["workflow"]) +
                 '</small></div>' + remove + '</li>')
    checked = "Last checked " + _time(pool["checked"]) if pool.get("checked") else "Find self-hosted runners for this repository."
    content += ('<section class="publishing-card"><div class="runner-row"><div><h2>Registered runners</h2><small>' +
                checked + '</small></div>' + form("runner-refresh", identity, "Refresh runners" if pool.get("checked") else "Find runners",
                                                   style="secondary" if rows else "primary") + '</div>')
    if rows:
        content += '<ul class="runner-list">' + rows + '</ul>'
    if pool.get("checked"):
        content += _registration(pool, form, identity, draft)
    else:
        content += ('<p>Register runners with <a href="https://github.com/' + repo + '/settings/actions/runners">GitHub Actions</a> '
                    'and give each a unique custom label. Then choose which ones this publisher can use.</p>'
                    '<p class="publishing-muted">The <a href="/credentials#github-token">publisher’s GitHub account</a> needs '
                    'repository admin access to list runners and Actions write access to start builds.</p>')
    content += '</section>'
    waiting = [job for job in reversed(pool["jobs"]) if job["state"] == "waiting"]
    queue = ""
    if waiting:
        warning = ('<p role="alert">Could not check capacity. Check GitHub sign-in and repository access. '
                   'The publisher will retry automatically.</p>' if pool.get("failures") else "")
        queue = ('<h3 data-waiting>Waiting for a runner · ' + str(len(waiting)) + '</h3>' + warning +
                 '<p class="publishing-muted">Oldest eligible request first. Next check scheduled for ' +
                 _time(pool["next_at"]) + '.</p><ul class="runner-list">' +
                 "".join(_receipt(group, job, form, identity, ready, i) for i, job in enumerate(waiting, 1)) + '</ul>')
    receipts = "".join(_receipt(group, job, form, identity, ready) for job in pool["jobs"] if job["state"] != "waiting")
    if queue and receipts:
        queue += '<h3>Recent requests</h3>'
    content += ('<section class="publishing-card" id="build-requests"><div class="runner-row"><h2>Build requests</h2>' +
                _link("All build jobs", "build-jobs") + '</div>' + queue +
                ('<ul class="runner-list">' + receipts + '</ul>' if receipts else "") +
                ('' if pool["jobs"] else '<p class="publishing-muted">Builds started here will appear with their GitHub run links.</p>') +
                '</section>')
    content += '</div></div>'
    if waiting and not draft:
        return (f'<div data-runner-queue="{_escape(href("runners", group=group["id"]))}">'
                '<div role="status" data-queue-error></div>' + content + '</div>')
    return content
