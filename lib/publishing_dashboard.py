"""Local release summaries. Only the release workflow decides whether an action is safe."""

from __future__ import annotations

from json import loads

from lib.publishing_branches import version_lines
from lib.publishing_browser_play import browser_setups
from lib.publishing_itch import rollout_channel_status
from lib.publishing_playtest import PlaytestBuilds
from lib.publishing_release_workflow import _stage, changed_stages, current_stage, next_stage
from lib.publishing_rollouts import ACTIVE, SUCCESS, _find


def _observation(db, member, run, switch, builds):
    if not run:
        preparation = _find(db, "preparations", member["preparation"]) or {}
        if preparation.get("state") in ACTIVE:
            return "Preparing", 0
        return ("Review files" if preparation.get("artifact") else "Needs attention"), 0
    if run["state"] in ACTIVE:
        return "Uploading", 0
    if run["state"] not in SUCCESS:
        return "Needs attention", 0
    if member["provider"] == "steamcmd":
        if not switch:
            return "Switch Steam branch", 0
        if builds and builds.changed(member, run, switch):
            return "Past release", 0
        return ("Verified" if switch.get("verified_with") else "Recorded"), switch["confirmed_at"]
    status = rollout_channel_status(run)
    if status == "different-build":
        return "Replaced on itch.io", 0
    if status not in {"current", "unverified"}:
        return ("Processing" if status in {"processing", "checking"} else "Needs attention"), 0
    if builds and builds.changed(member, run, switch):
        return "Past release", 0
    return ("Verified" if status == "current" else "Recorded"), run.get("confirmed_at") or run.get("finished") or run["created"]


def _summary(db, rollout, tracks, setups, builds):
    track = rollout["track"]
    stage = _stage(track)
    switch = _find(db, "releases", rollout["release"]) if rollout.get("release") else None
    if rollout.get("version_branch") and not rollout.get("version_release"):
        switch = None
    observations = []
    for member in rollout["members"]:
        run = _find(db, "runs", member["run"]) if member.get("run") else None
        status, when = _observation(db, member, run, switch, builds if rollout.get("workspace") else None)
        if status == "Past release" and stage == "testing":
            status = "Testing build changed"
        setup = setups.get(member["target"]) if when else None
        # Rechecking an old receipt must not move it ahead of a newer upload.
        checked = run.get("itch_observation", {}).get("at") if status == "Verified" and member["provider"] == "butler" else None
        observations.append(dict(target=member["target"], provider=member["provider"], status=status, when=when, checked=checked,
                                 browser=setup if setup and setup["run"] == member.get("run") else None))
    states = {item["status"] for item in observations}
    status = next((key for key in ("Needs attention", "Preparing", "Uploading", "Processing", "Review files",
                                   "Switch Steam branch", "Replaced on itch.io", "Testing build changed", "Past release", "Recorded", "Verified")
                   if key in states), "Needs attention")
    pending = next((item["browser"]["run"] for item in observations if item["browser"] and not item["browser"]["confirmed"]), "")
    return dict(id=rollout["id"], track=track, stage=stage, tag=rollout["version"], created=rollout["created"], browser=pending,
                changed=tracks.get(track["id"]) != track, status=status, targets=observations,
                complete=status in {"Recorded", "Verified", "Past release"}, workspace=rollout.get("workspace"))


def dashboard(manager, group_id: str = "", *, setups=None) -> dict:
    """Keep unfinished reviews separate from the last recorded switch or channel upload."""
    with manager.store.transaction() as db:
        builds = PlaytestBuilds(db)
        if setups is None:
            setups = browser_setups(manager, db, channels=builds.channels)
        tracks = {track["id"]: track for track in manager.store.records(db, "publishing_tracks")}
        sources = {}
        results = {}
        summaries = {}

        def summarize(key, record=None):
            if key not in summaries:
                summaries[key] = _summary(db, record or manager.store.get(db, "rollouts", key), tracks, setups, builds)
            return summaries[key]

        query = "SELECT document FROM records WHERE kind='rollouts'"
        if group_id:
            query += " AND json_extract(document, '$.track.group')=?"
        for row in db.execute(query + " ORDER BY rowid DESC", (group_id,) if group_id else ()):
            rollout = loads(row[0])
            key = rollout["track"]["group"]
            project = results.setdefault(key, {"history": [], "recorded": {}})
            item = summarize(rollout["id"], rollout)
            if (kept := rollout.get("previous")) and kept["build_id"]:
                project.setdefault("previous", {}).setdefault(rollout["track"]["id"], kept)
            if not item["changed"]:
                for target in item["targets"]:
                    if target["when"]:
                        slot = item["track"]["id"], target["target"], target["provider"]
                        if target["when"] > project["recorded"].get(slot, {}).get("when", 0):
                            project["recorded"][slot] = {**target, "tag": item["tag"]}
            if not item["workspace"]:
                project["history"].append(dict(item, label=item["track"]["name"], tracks=[item], promote=False))
                continue
            if item["workspace"] in project.setdefault("reviews", {}):
                continue
            workspace = _find(db, "publishing_workspaces", item["workspace"])
            if not workspace:
                continue
            stage = current_stage(workspace)
            following = next_stage(workspace["plan"], stage)
            current = [summarize(rid) for rid in workspace["rollouts"][stage]]
            if stage == "itch" and following:
                # A newer upload replaced the build that still has to be checked here.
                current = [dict(entry, status="Replaced on itch.io", complete=False,
                                targets=[dict(target, status="Replaced on itch.io") if target["status"] == "Past release" else target
                                         for target in entry["targets"]])
                           if any(target["status"] == "Past release" for target in entry["targets"]) else entry for entry in current]
            complete = all(entry["complete"] for entry in current)
            statuses = {target["status"] for entry in current for target in entry["targets"]}
            replacements = {"Replaced on itch.io", "Testing build changed"}
            replaced = bool(statuses & replacements) and statuses <= replacements | {
                "Recorded", "Verified", "Past release", "Switch Steam branch"}
            changed = bool(changed_stages(db, workspace, tracks, sources))
            promote = (complete and not changed and bool(following)
                       and not (following == "live" and workspace.get("default_error")))
            historical = complete and "Past release" in statuses
            browser = "" if historical else next((entry["browser"] for entry in current if entry["browser"]), "")
            if promote:
                status = "Ready to playtest" if stage == "testing" else "Check itch.io"
            elif complete and not historical and stage == "testing":
                status = "Testing only"
            elif complete:
                status = "Past release" if historical else "Complete"
            elif replaced:
                status = "Testing build changed" if "Testing build changed" in statuses else "Replaced on itch.io"
            else:
                status = next(entry["status"] for entry in current if not entry["complete"])
            review = dict(workspace, workspace=workspace["id"], stage=stage, next=following, tracks=current,
                          promote=promote, changed=changed, complete=complete, replaced=replaced, browser=browser, status=status)
            project["reviews"][workspace["id"]] = review
            project["history"].append(review)
        for track in tracks.values():
            if not track.get("version_branch") or group_id and track["group"] != group_id:
                continue
            app = _find(db, "projects", track["steam"])
            if not app:
                continue
            previous = {name: build for (key, name), build in builds.branches.items() if key == app["target"]}
            project = results.setdefault(track["group"], {"history": [], "recorded": {}})
            project.setdefault("version_lines", {})[track["id"]] = {
                name: previous[name] for name in version_lines(track, previous)}
        for project in results.values():
            for item in project["history"]:
                if item["complete"] and item["browser"]:
                    item["status"] = "Browser setup pending"
            project["history"].sort(key=lambda item: item.get("tested_at", item["created"]), reverse=True)
        for watch in manager.store.records(db, "publishing_watches"):
            if not group_id or group_id == watch["id"]:
                results.setdefault(watch["id"], {})["watch"] = watch
        return results
