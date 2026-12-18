"""Project versions, next steps and release history."""

from __future__ import annotations

from common.service_tools.web_panel_publishing_activity import WORKFLOW_STATUS_PATH
from common.service_tools.web_panel_publishing_branches import policy_label
from common.service_tools.web_panel_publishing_components import _disclose, _escape, _hidden, _link, _panel, _status, _time
from common.service_tools.web_panel_publishing_playtest import itch_page
from lib.publishing_branches import previous_branch
from lib.publishing_release_workflow import STAGES, _stage, workspace_route_available
from lib.publishing_rollouts import EDITIONS, git_build_source


def _action(group, item, primary=False):
    from common.service_tools.web_panel_publishing_rollouts import rollout_href
    from common.service_tools.web_panel_publishing_workflow import href

    url = href(group, item["workspace"]) if item["workspace"] else rollout_href(item["id"])
    label = "Open review" if item["complete"] or item["changed"] or item.get("replaced") else "Resume release"
    if item.get("browser") and item["complete"] and not item["changed"]:
        label = "Finish browser setup"
        url += "#browser-" + item["browser"]
    elif item["promote"] and primary:
        label = "Continue to " + STAGES[item["next"]]
        url += "#promote"
    style = "primary" if primary else "secondary"
    return f'<a class="publishing-button {style}" href="{_escape(url)}">{label}</a>'


def next_action(info):
    history = info.get("history", [])
    if history and not history[0]["changed"] and not history[0].get("replaced") and (
            history[0]["promote"] or history[0].get("browser") or not history[0]["complete"]):
        return history[0]
    return None


def _versions(info, tracks):
    versions = dict.fromkeys(target["tag"] for (key, _, _), target in info.get("recorded", {}).items() if key in tracks)
    return ", ".join(versions)


def add_completed_versions(monitor, groups, summaries, group_id):
    sources = {g["id"]: git_build_source(g) for g in groups if g.get("git_source") and not g.get("archived")
               and (not group_id or g["id"] == group_id)}
    if sources:
        monitor.request(sources.values(), partial=True)
        readings = monitor.readings()
        for key, source in sources.items():
            reading = readings.get(source, {})
            data = reading.get("data", {})
            if data.get("version") and not (reading.get("error") or data.get("completion_error")):
                summaries.setdefault(key, {})["completed"] = data["version"]


def available(group, info, *, linked=True):
    from common.service_tools.web_panel_publishing_workflow import href

    watch = info.get("watch", {})
    seen = {item["tag"] for item in info.get("history", [])}
    labels = [("Completed build", info.get("completed"))]
    if not watch.get("failed"):
        labels.extend([("Release available", watch.get("tag")), ("Prerelease", watch.get("prerelease"))])
    items = ""
    for label, version in labels:
        if version and version not in seen:
            seen.add(version)
            text = _escape(label + " · " + version)
            if linked:
                items += '<a href="' + _escape(href(group, tag=version)) + '">' + text + '</a>'
            else:
                items += '<span>' + text + '</span>'
    return items


def release_checks(identity, info, form):
    watch = info.get("watch", {})
    enabled = watch.get("enabled")
    status = "Hourly checks on" if enabled else "Hourly checks off"
    mode, label = ("disable", "Turn off checks") if enabled else ("enable", "Turn on hourly checks")
    body = ('<p>Show GitHub releases with build archives on Projects. These checks never prepare or upload files.</p>'
            '<div class="publishing-links">' + _status(status) +
            form("group-releases", identity + _hidden("mode", mode), label) +
            form("group-releases", identity + _hidden("mode", "check"), "Check now") + '</div>')
    return body


def check_result(group, info):
    watch = info.get("watch", {})
    if not watch:
        return ""
    if watch.get("next_at") == 0:
        return '<p>Checking GitHub… ' + _link("Refresh", "project", group=group) + '</p>'
    if watch.get("failed"):
        return '<p>GitHub check failed. Check repository access under <a href="/credentials">Git &amp; credentials</a>.</p>'
    result = "GitHub checked" if watch.get("tag") or watch.get("prerelease") else "No releases with build archives found"
    return '<p class="publishing-muted">' + result + ' · ' + _time(watch["checked"]) + '</p>'


def notice_content(group, tracks, info):
    pending = info.get("watch", {}).get("next_at") == 0
    return (f'<div data-notice-result data-pending="{str(pending).lower()}">' +
            '<div class="publishing-links">' + available(group, info, linked=workspace_route_available(tracks)) +
            '</div>' + check_result(group, info) + '</div>')


def notifications(group, tracks, info):
    source = _escape(WORKFLOW_STATUS_PATH + "?group=" + group)
    return (f'<div data-release-notice="{source}" role="status">' + notice_content(group, tracks, info) +
            '<span data-notice-error></span></div>')


def summary(group, tracks, info, secure):
    statuses = []
    empty = []
    for stage, label in STAGES.items():
        ids = {track["id"] for track in tracks if _stage(track) == stage}
        if ids:
            versions = _versions(info, ids)
            if versions:
                statuses.append(_status(label + " · " + versions))
            else:
                empty.append(label)
    if empty:
        statuses.append(_status(" + ".join(empty) + " · No release recorded"))
    action = ""
    if secure:
        statuses.append(available(group, info, linked=workspace_route_available(tracks)))
    if pending := next_action(info):
        statuses.append(_status(pending["tag"] + " · " + pending["status"], "active"))
        if secure:
            action = _action(group, pending, True)
    return ('<div class="publishing-links">' + "".join(statuses) + '</div>' if any(statuses) else ""), action


def _storefront(provider, target, branch):
    if provider == "steamcmd":
        return (f'<a href="https://partner.steamgames.com/apps/builds/{_escape(target)}">Steam · App {_escape(target)}</a>'
                f' · {_escape(branch)}')
    game, _, channel = target.partition(":")
    return (f'<a href="{_escape(itch_page(game))}" target="_blank" rel="noopener noreferrer">'
            f'Open {_escape(game)} on itch.io</a> · {_escape(channel)}')


def stage_cards(tracks, projects, info, *, secure):
    cards = ""
    has_records = False
    for stage, label in STAGES.items():
        body = ""
        for track in tracks:
            if _stage(track) != stage:
                continue
            for key in track["destinations"]:
                project = projects.get(key)
                if not project:
                    continue
                provider, target = project["provider"], project["target"]
                link = _storefront(provider, target, track["branch"])
                record = info.get("recorded", {}).get((track["id"], target, provider))
                status = "No release recorded"
                if record:
                    has_records = True
                    status = ('<strong>' + _escape(record["tag"]) + '</strong> · ' + record["status"] + ' · '
                              + _time(record.get("checked") or record["when"]))
                    if setup := record.get("browser"):
                        if setup["confirmed"]:
                            status += " · Browser setup confirmed"
                        elif secure:
                            status += " · " + _link("Finish browser setup", "history", run=setup["run"], anchor="browser-" + setup["run"])
                        else:
                            status += " · Browser setup pending"
                body += ('<li>' + EDITIONS[track.get("edition", "full")] + " · " + link +
                         '<div class="publishing-muted">' + status + '</div></li>')
                if provider == "steamcmd" and (kept := previous_branch(track)):
                    held = info.get("previous", {}).get(track["id"])
                    body += ('<li>Previous release · ' + _escape(kept) + '<div class="publishing-muted">' +
                             (_escape(held.get("version", "Earlier build")) + " · BuildID " + _escape(held["build_id"])
                              if held and held["branch"] == kept else "Recorded at the next Default switch") + '</div></li>')
                if provider == "steamcmd" and track.get("version_branch"):
                    lines = info.get("version_lines", {}).get(track["id"], {})
                    history = "".join('<li>' + _escape(name) + ' · BuildID ' + _escape(build.receipt or "unknown") + '</li>'
                                      for name, build in lines.items())
                    settings = _link("Edit version branches", "track-settings", track=track["id"]) if secure else ""
                    body += ('<li>Version branch · ' + _escape(policy_label(track)) + ' ' + settings +
                             _disclose("Recorded version branches", '<ul>' + history + '</ul>' if history else "") + '</li>')
        if body:
            cards += _panel(label, '<ul class="publishing-versions">' + body + '</ul>')
    if not cards:
        return ""
    legend = ('<p class="publishing-muted">Recorded means an upload or switch was logged. Verified means the storefront confirmed it at the last check.</p>'
              if has_records else "")
    return '<div class="publishing-track-grid">' + cards + '</div>' + legend


def history_row(group, item, *, title="", secure=True):
    from common.service_tools.web_panel_publishing_workflow import href

    name = _link(title, "project", group=group) + " · " if title else ""
    stage = STAGES.get(item["stage"], "Track")
    actions = _action(group, item, primary=bool(title and item["promote"])) if secure or not item["workspace"] else ""
    if secure and item["workspace"] and (
            item.get("replaced") or item["complete"] and item["stage"] != "testing" and not item["promote"]) and not title:
        url = href(group, tag=item["tag"], scope=item["scope"])
        actions += '<a href="' + _escape(url) + '">Review this version</a>'
    return ('<article class="publishing-list-row"><div><h3>' + name + _escape(item["tag"]) + '</h3><p>' +
            _escape(item["label"]) + ' · ' + stage + ' · ' + _time(item["created"]) + '</p>' +
            _status("Settings changed" if item["changed"] else item["status"],
                    "attention" if item["changed"] or item.get("browser") else "success" if item["complete"] else "neutral") +
            '</div><div class="publishing-links">' + actions + '</div></article>')


def project_history(group, info, *, featured):
    versions = {}
    for item in info.get("history", []):
        if item is featured:
            continue
        versions.setdefault(item["tag"], []).append(history_row(group, item))
    if not versions:
        return ""
    items = [rows[0] if len(rows) == 1 else _disclose(tag + f" · {len(rows)} reviews", "".join(rows))
             for tag, rows in versions.items()]
    older = _disclose("Earlier versions", "".join(items[4:])) if len(items) > 4 else ""
    return _panel("Release history", "".join(items[:4]) + older)


def activity_list(groups, summaries, secure):
    entries = [(item, group) for group in groups for item in summaries.get(group["id"], {}).get("history", [])]
    entries.sort(key=lambda pair: pair[0]["created"], reverse=True)
    return "".join(history_row(group["id"], item, title=group["title"], secure=secure) for item, group in entries[:50]) or (
        '<p class="empty">No project releases yet. ' + _link("Choose a project", "projects") +
        ' to start a release, or check ' + _link("Publish history", "history") + ' for individual uploads.</p>')


def comparison(tag, destinations, stage="live"):
    lines = ""
    for entry in destinations:
        before = "No release recorded"
        if build := entry["before"]:
            before = build.version or "Version unavailable"
            if str(build.receipt).isdecimal():
                before += f" · BuildID {build.receipt}"
        lines += ('<li>' + EDITIONS[entry["edition"]] + ' · ' + _storefront(entry["provider"], entry["target"], entry["branch"]) +
                  '<div>' + _escape(before) + ' → <strong>' + _escape(tag) + '</strong></div></li>')
    return '<h3>Changes on ' + STAGES[stage] + '</h3><ul class="publishing-versions">' + lines + '</ul>' if lines else ""
