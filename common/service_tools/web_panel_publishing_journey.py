"""Operator-facing release history and read-only launch rehearsal."""

from __future__ import annotations

from common.service_tools.web_panel_publishing_components import _escape, _link, _panel, _status, _time
from common.service_tools.web_panel_publishing_layout import destination_row, rows
from common.service_tools.web_panel_publishing_readiness import readiness
from common.service_tools.web_panel_publishing_rollouts import rollout_href
from common.service_tools.web_panel_storage_usage import _size
from lib.publishing_archive import load_archive
from lib.publishing_artifacts import load_completion
from lib.publishing_branches import previous_branch
from lib.publishing_itch import rollout_channel_status
from lib.publishing_release_workflow import STAGES, prepare_issue
from lib.publishing_rollouts import EDITIONS, SUCCESS, UNCERTAIN, pending_steam_branches, ready_uploads, steam_ready
from lib.publishing_steam import api_key_saved
from lib.publishing_store import now


def _next_step(view):
    if view["blocked"] or view["web_missing"]:
        return "Start again with the current files and settings."
    for details in view["current"]:
        for item in details["members"]:
            target = item["member"]["target"]
            run = item["run"] or {}
            if item.get("unresolved_upload") or run.get("state") in UNCERTAIN:
                return f"Record how the upload to {target} ended."
            if item["block"]:
                return target + " · " + item["block"]
            if (item["request"] or {}).get("state") == "failed":
                return f"Check the failed preparation for {target}."
            if run.get("state") in SUCCESS and item["member"]["provider"] == "butler":
                if rollout_channel_status(run) in {"failed", "different-build", "unverified"}:
                    return f"Check the channel on itch.io for {target}."
        if steam_ready(details) and (branches := pending_steam_branches(details)):
            return "Set this build live on " + " and ".join(branches) + "."
    if view["complete"]:
        if view["next"] and not prepare_issue(view, view["next"]):
            return f"This step is done. {STAGES[view['next']]} is the suggested next step."
        return "Nothing left to do for this step."
    if view["ready"]:
        return "Upload the builds that are ready."
    return "Follow the status of each destination in the open step."


def timeline(view):
    """Only show saved evidence for this release, across all of its steps."""
    workspace = view["workspace"]
    events = []

    def event(at, title, detail, link):
        if at is not None:
            events.append((at, '<li><div><strong>' + _escape(title) + '</strong><small>' + _escape(detail) +
                           '</small></div><div>' + link + '<small>' + _time(at) + '</small></div></li>'))

    for stage, details_list in view["stages"].items():
        for details in details_list:
            rollout = details["rollout"]
            name = STAGES[stage] + " · " + EDITIONS[rollout["track"].get("edition", "full")]
            history = f'<a href="{_escape(rollout_href(rollout["id"]))}">Build and upload history</a>'
            requested = [item["request"]["created"] for item in details["members"] if item["request"]]
            event(min([rollout["created"], *requested]), "Step started", name, history)
            if rollout.get("approved_at"):
                event(rollout["approved_at"], "Uploads started", name + " · " + rollout["approved_by"], history)
            for item in details["members"]:
                request, build, run = item["request"] or {}, item["artifact"], item["run"]
                target = name + " · " + item["member"]["target"]
                if request.get("state") == "failed":
                    event(request.get("finished", request["created"]), "Preparation failed", target,
                          _link("Preparation", "builds", preparation=request["id"]))
                elif build:
                    reused = build["created"] < request["created"]
                    label = "Prepared build reused" if reused else "Build prepared"
                    event(request.get("finished") or max(request["created"], build["created"]), label if item["same_build"] else "Build mismatch",
                          target + " · " + build["build_id"], _link("Build", "builds", build=build["id"]))
                if not run or run["id"] != item["member"].get("run"):
                    continue
                link = _link("Receipt", "history", run=run["id"])
                status = run["state"]
                title = "Upload confirmed" if status in SUCCESS else (
                    "Reconciliation needed" if status in UNCERTAIN else "Upload " + status.replace("-", " "))
                event(run.get("confirmed_at") or run.get("finished") or run.get("started") or run["created"],
                      title, target + (" · " + run["receipt"] if run.get("receipt") else ""), link)
                observation = run.get("itch_observation", {})
                if observation.get("at"):
                    event(observation["at"], "itch.io check · " + observation["result"].replace("-", " "), target, link)
            if kept := rollout.get("previous"):
                event(kept["at"], "Previous release kept" if kept["build_id"] else "No earlier Default build",
                      name + " · " + kept["branch"] + (" · BuildID " + kept["build_id"] if kept["build_id"] else ""), history)
            for switch in (details.get("version_release"), details["release"]):
                if switch:
                    event(switch.get("confirmed_at", switch["created"]),
                          "Steam switch verified" if switch.get("verified_with") else "Steam switch recorded",
                          name + " · " + switch["branch"] + " · BuildID " + switch["build_id"], history)
    events.sort(key=lambda entry: entry[0])
    return ('<details class="publishing-card release-receipts" data-publishing-card="timeline">'
            '<summary>Details and history</summary>'
            '<p><strong>Next step</strong> · ' + _escape(_next_step(view)) + '</p>'
            '<ol class="release-events">' + "".join(row for _, row in events) + '</ol></details>')


def _writing(manager, projects):
    instant = now()
    items = ""
    with manager.store.transaction() as db:
        records = db.execute("""
            SELECT id, json_extract(document,'$.project'), json_extract(document,'$.title'),
                   json_extract(document,'$.language'), json_extract(document,'$.state'),
                   json_extract(document,'$.publish_at'), json_extract(document,'$.late_minutes'),
                   json_extract(document,'$.release')
            FROM records WHERE kind='drafts' AND json_extract(document,'$.publish_at')>0
            AND json_extract(document,'$.state') NOT IN ('superseded','withdrawn','operator-confirmed')
            ORDER BY json_extract(document,'$.publish_at')""")
        for key, project, title, language, state, start, minutes, gate in records:
            if project not in projects:
                continue
            end = start + minutes * 60
            timing = "Expired" if instant > end else "Upcoming" if instant < start else "Window open"
            detail = projects[project]["target"] + " · " + language + " · " + state.replace("-", " ")
            if gate:
                detail += " · Release gate required"
            items += ('<li><div>' + _link(title, "writing", draft=key, anchor="draft-" + key) + '<small>' + _escape(detail) +
                      '</small></div><div>' + _status(timing, "attention" if timing == "Expired" else "neutral") +
                      '<small>' + _time(start) + ' – ' + _time(end) + '</small></div></li>')
    if not items:
        return "<p>No scheduled handoffs for these destinations.</p>"
    return ('<p>These windows share a destination with the release. Check which posts belong to this version.</p>'
            '<ul class="release-events">' + items + '</ul>')


def upload_warnings(manager, view):
    """Recheck accounts and unfinished uploads. Download space is only needed before preparation."""
    projects = {item["project"]["id"]: item["project"] for details in view["ready"] for item in ready_uploads(details)}
    entries = [{"rows": [{"project": project} for project in projects.values()]}]
    return readiness(manager, {"entries": {view["stage"]: entries}}, passed=False)


def rehearsal(manager, proposal):
    group, tag = proposal["group"], proposal["tag"]
    projects = {}
    issues = [STAGES[stage] + " can’t start yet. " + error for stage, error in proposal["errors"].items() if error]
    issues += proposal["notes"]
    if group.get("git_source"):
        try:
            current = (load_archive(group["archive_root"])[0] if group["archive_root"] else
                       load_completion(group["git_source"], ".basaltwater/publishing-complete.json")[0]["build_id"])
            if current != tag:
                issues.append("The completion record points to " + current + ". Check the requested version.")
        except (OSError, ValueError, RuntimeError):
            issues.append("Could not verify the completed export. Check the completion record and source path.")
    content = ""
    tracks = {track["id"]: track for track in proposal["tracks"]}
    automatic = api_key_saved(manager)
    for stage, entries in proposal["entries"].items():
        if not entries:
            continue
        items = ""
        for entry in entries:
            for row in entry["rows"]:
                project = row["project"]
                projects[project["id"]] = project
                if project["provider"] == "butler":
                    audience = ("Hidden upload requested. Verify access on itch.io." if project.get("hidden") else
                                "May reach players immediately. Check page visibility on itch.io.")
                else:
                    track = tracks[entry["track"]]
                    others = [name for name in (track["branch"], entry.get("version_branch")) if name and name != "default"]
                    replaced = previous_branch(track)
                    audience = ""
                    if others:
                        audience += ("The panel sets " if automatic else "Set ") + " and ".join(others) + " live after the upload. "
                    if replaced:
                        audience += "The build it replaces " + ("goes" if automatic else "can go") + " on " + replaced + ". "
                    if track["branch"] == "default":
                        audience += "Set Default live in Steamworks. "
                    audience += "Verify branch access."
                size = " · " + _size(row["size"]) if row.get("size") else ""
                items += destination_row(row["label"], row["name"] + size, note=audience,
                                         status=row["error"] or EDITIONS[entry["edition"]],
                                         tone="attention" if row["error"] else "neutral")
        content += _panel(STAGES[stage], rows(items))
    if not proposal["plan"]["testing"]:
        issues.append("This project has no Testing step.")
    warnings = "".join('<p class="status">' + _escape(issue) + '</p>' for issue in issues)
    return (_panel("Rehearsal · " + tag, '<p>Read-only preview. No files prepared, uploads queued or posts sent.</p>' +
                   warnings + readiness(manager, proposal) +
                   '<p>Archive contents and actual storefront access remain unverified.</p>') +
            content + _panel("Scheduled writing", _writing(manager, projects)))
