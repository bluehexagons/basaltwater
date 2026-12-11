"""Storefront tracks and reviewed, version-matched release rollouts."""

from __future__ import annotations

import json
import re

from lib.publishing import Publishing, project_revision, steam_depots, target, upload_identity
from lib.publishing_preparation import _queue_preparation, queue_rollout_preparation
from lib.publishing_store import digest, identifier, now, safe_text
from lib.release_management import validate_release_tag


MAX_ITCH_CHANNELS = 6
SUCCESS = {"uploaded", "operator-confirmed"}
ACTIVE = {"queued", "running"}
UNCERTAIN = {"unknown", "uploaded-unverified"}
_BUSY_UPLOAD = "Wait for this destination’s other upload to finish."


class RolloutError(ValueError):
    """A fixed, operator-facing rollout diagnostic."""


def _find(db, kind: str, record_id: str) -> dict | None:
    row = db.execute("SELECT document FROM records WHERE kind=? AND id=?", (kind, identifier(record_id))).fetchone()
    return json.loads(row[0]) if row else None


def _require(db, kind: str, record_id: str, label: str) -> dict:
    record = _find(db, kind, record_id)
    if record is None:
        raise RolloutError(f"This {label} is no longer available.")
    return record


def save_group(manager: Publishing, title: str, group_id: str = "") -> dict:
    try:
        title = safe_text(title.strip(), limit=100)
    except ValueError:
        raise RolloutError("Enter a project name of up to 100 characters.") from None
    with manager.store.transaction() as db:
        if group_id:
            _require(db, "publishing_groups", group_id, "project")
        return manager.store.put(db, "publishing_groups", {"id": group_id or manager.store.new_id(), "title": title})


def remove_group(manager: Publishing, group_id: str) -> None:
    with manager.store.transaction() as db:
        _require(db, "publishing_groups", group_id, "project")
        if db.execute("""
            SELECT 1 FROM records WHERE kind='publishing_tracks'
            AND json_extract(document,'$.group')=? LIMIT 1
            """, (group_id,)).fetchone():
            raise RolloutError("Unlink the tracks before removing this project.")
        db.execute("DELETE FROM records WHERE kind='publishing_groups' AND id=?", (group_id,))


def save_track(manager: Publishing, group_id: str, name: str, steam: str, branch: str, itch: list[str],
               *, track_id: str = "", expected: str = "") -> dict:
    try:
        name = safe_text(name.strip(), limit=60)
    except ValueError:
        raise RolloutError("Enter a track name of up to 60 characters.") from None
    branch = branch.strip()
    if bool(steam) != bool(branch) or branch and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", branch):
        raise RolloutError("Select a Steam destination and enter its branch, such as default or testing.")
    if branch.lower() in {"public", "default"}:
        branch = "default"
    if not (steam or itch) or len(itch) > MAX_ITCH_CHANNELS or len(set(itch)) != len(itch):
        raise RolloutError(f"Choose a Steam destination or up to {MAX_ITCH_CHANNELS} distinct itch.io channels.")
    with manager.store.transaction() as db:
        _require(db, "publishing_groups", group_id, "project")
        track = None
        if track_id:
            track = _require(db, "publishing_tracks", track_id, "track")
            if track["group"] != group_id or digest(track) != expected:
                raise RolloutError("This track changed. Reopen its settings and try again.")
        members = ([steam] if steam else []) + sorted(itch)
        destinations = [_require(db, "projects", member, "destination") for member in members]
        if any(item["provider"] != ("steamcmd" if item["id"] == steam else "butler") for item in destinations):
            raise RolloutError("Choose Steam and itch.io destinations in their matching fields.")
        if len({item["target"] for item in destinations}) != len(destinations):
            raise RolloutError("Each storefront target can appear only once in a track.")
        targets = {(item["provider"], item["target"]) for item in destinations}
        for other in manager.store.records(db, "publishing_tracks"):
            if other["id"] == track_id:
                continue
            if other["group"] == group_id and other["name"].casefold() == name.casefold():
                raise RolloutError("Choose a unique track name within this project.")
            if other["group"] != group_id and set(members).intersection(other["destinations"]):
                raise RolloutError("A destination can belong to one project. Unlink it from its current tracks first.")
            if other["group"] == group_id and any(key in other["destinations"] for key in itch):
                raise RolloutError("An itch.io channel can belong to one track. Choose a separate testing or default channel.")
            if steam and other["steam"] == steam and other["branch"].lower() == branch.lower():
                raise RolloutError("That Steam destination and branch already belong to another track.")
            for key in set(other["destinations"]) - set(members):
                item = manager.store.get(db, "projects", key)
                if (item["provider"], item["target"]) in targets:
                    raise RolloutError("This storefront target already has a linked destination. Use that destination in the track.")
        updated = {"id": track_id or manager.store.new_id(), "group": group_id, "name": name,
                   "destinations": members, "steam": steam, "branch": branch}
        if track and {key: value for key, value in track.items() if key != "revision"} == updated:
            return track
        updated["revision"] = manager.store.new_id()
        return manager.store.put(db, "publishing_tracks", updated)


def remove_track(manager: Publishing, track_id: str, expected: str) -> str:
    with manager.store.transaction() as db:
        track = _require(db, "publishing_tracks", track_id, "track")
        if digest(track) != expected:
            raise RolloutError("This track changed. Reopen its settings and try again.")
        db.execute("DELETE FROM records WHERE kind='publishing_tracks' AND id=?", (track_id,))
        return track["group"]


def rollout_sources(projects: list[dict]) -> dict[str, str]:
    modes = {item["id"]: "github" if item.get("github_asset") or item.get("github_depot_assets") else "completed"
             for item in projects}
    repositories = {item.get("github_repository", "").lower() for item in projects if modes[item["id"]] == "github"}
    if len(repositories) > 1:
        raise RolloutError("Use the same GitHub repository across this track’s GitHub destinations.")
    if any(modes[item["id"]] == "completed" and (
            item.get("github_attest") or item.get("extra_depots") or
            not (item.get("archive_root") or item.get("build_root") or item["repository"])) for item in projects):
        raise RolloutError("Set a release archive or completed build source for every destination in this track.")
    return modes


def _available(projects: list[dict], tools: frozenset[str]) -> None:
    if any(item["provider"] not in tools for item in projects):
        raise RolloutError("Install the publishing tools for every destination in this track.")


def _queue_member(manager, db, project: dict, revision: str, version: str, mode: str) -> dict:
    try:
        return queue_rollout_preparation(manager, db, project, revision, version if mode == "github" else "")
    except ValueError:
        raise RolloutError("A destination already has a different preparation running. Wait for it to finish and try again.") from None


def start_rollout(manager: Publishing, track_id: str, expected: str, version: str, tools: frozenset[str]) -> dict:
    try:
        version = safe_text(version.strip(), limit=160)
    except ValueError:
        raise RolloutError("Enter the exact release tag or completed build version.") from None
    with manager.store.transaction() as db:
        track = _require(db, "publishing_tracks", track_id, "track")
        if digest(track) != expected:
            raise RolloutError("This track changed. Reopen the project and try again.")
        group = _require(db, "publishing_groups", track["group"], "project")
        projects = [manager.store.get(db, "projects", key) for key in track["destinations"]]
        if any(item["provider"] != ("steamcmd" if item["id"] == track["steam"] else "butler") for item in projects):
            raise RolloutError("A destination changed storefront. Update the track to match.")
        if len({item["target"] for item in projects}) != len(projects):
            raise RolloutError("Each storefront target can appear only once in a track.")
        _available(projects, tools)
        modes = rollout_sources(projects)
        if "github" in modes.values():
            try:
                validate_release_tag(version)
            except ValueError:
                raise RolloutError("Enter the exact GitHub release tag, such as v1.2.3.") from None
        try:
            revisions = {item["id"]: project_revision(item) for item in projects}
        except (OSError, ValueError):
            raise RolloutError("A destination’s build configuration could not be read. Check its saved source and try again.") from None
        # Two submissions of the same track and version reuse its review.
        rollout_id = digest([track, revisions, version])[:40]
        if previous := _find(db, "rollouts", rollout_id):
            return previous
        members = []
        for project in projects:
            key = project["id"]
            request = _queue_member(manager, db, project, revisions[key], version, modes[key])
            members.append({"project": key, "provider": project["provider"], "target": project["target"],
                            "revision": revisions[key], "mode": modes[key], "preparation": request["id"]})
            if project["provider"] == "steamcmd":
                members[-1]["depots"] = steam_depots(project)
        return manager.store.put(db, "rollouts", {"id": rollout_id, "track": track, "group_title": group["title"],
                                                   "version": version, "members": members, "created": now()})


def _member_state(manager, db, member: dict, version: str) -> dict:
    project = manager.store.get(db, "projects", member["project"])
    request = _find(db, "preparations", member["preparation"])
    artifact_id = request.get("artifact") if request else ""
    # Upload validation only inspects the manifest when Butler has a single zipped entry.
    row = db.execute("""
        SELECT json_set(json_remove(document, '$.entries', '$.bundled_text'), '$.entries',
             json(CASE WHEN json_array_length(document, '$.entries') = 1
                  THEN json_extract(document, '$.entries') ELSE '[]' END))
        FROM records WHERE kind='artifacts' AND id=?
        """, (artifact_id,)).fetchone() if artifact_id else None
    artifact = json.loads(row[0]) if row else None
    try:
        revised = project_revision(project) != member["revision"]
    except (OSError, ValueError):
        revised = True
    same_build = bool(artifact and artifact["build_id"] == version and artifact["project_revision"] == member["revision"])
    run = _find(db, "runs", member["run"]) if member.get("run") else None
    if same_build and not revised and (not run or run["state"] not in ACTIVE | SUCCESS | UNCERTAIN):
        identity = upload_identity(project, artifact["digest"])
        reservation = db.execute("SELECT run FROM dispatches WHERE identity=?", (identity,)).fetchone()
        if reservation:
            candidate = manager.store.get(db, "runs", reservation[0])
            if not (candidate["state"] == "queued" and candidate.get("job")):
                run = candidate
    return {"member": member, "project": project, "request": request, "artifact": artifact, "run": run,
            "revised": revised, "same_build": same_build}


def _details(manager, db, rollout_id: str) -> dict:
    rollout = _require(db, "rollouts", rollout_id, "rollout")
    track = rollout["track"]
    current = _find(db, "publishing_tracks", track["id"])
    members = [_member_state(manager, db, member, rollout["version"]) for member in rollout["members"]]
    commits = {item["artifact"].get("github_provenance", {}).get("commit") for item in members
               if item["same_build"] and item["member"]["mode"] == "github"}
    commits.discard(None)
    for item in members:
        item["block"] = ""
        if not item["same_build"] or item["revised"]:
            continue
        artifact = item["artifact"]
        run = item["run"]
        project = item["project"]
        if run and run["state"] in ACTIVE | SUCCESS:
            if run["build_id"] != rollout["version"] and (project["provider"] != "steamcmd" or run["state"] not in SUCCESS):
                item["block"] = "These files already have an upload under a different version."
            elif project["provider"] == "butler" and run["project_config"].get("hidden", False) != project.get("hidden", False):
                item["block"] = "The existing upload used different channel visibility settings. Check this channel on itch.io."
        elif manager.has_unresolved_upload(db, project):
            item["block"] = "Reconcile the destination’s earlier upload before approving."
        elif db.execute("""
            SELECT 1 FROM records WHERE kind='runs'
            AND json_extract(document,'$.operation')='upload'
            AND json_extract(document,'$.state') IN ('queued','running')
            AND coalesce(json_extract(document,'$.job'),'')=''
            AND json_extract(document,'$.project_config.provider')=?
            AND json_extract(document,'$.project_config.target')=? LIMIT 1
            """, (project["provider"], project["target"])).fetchone():
            item["block"] = _BUSY_UPLOAD
        if item["block"]:
            continue
        if artifact.get("archive_needs_restore"):
            item["block"] = "Restore the retained archive before approving."
            continue
        try:
            manager._valid_artifact(db, artifact)
        except ValueError:
            item["block"] = "Open the prepared build to resolve its reviews or prepare it again."
    active = any((item["request"] or {}).get("state") in ACTIVE or
                 (item["run"] or {}).get("state") in ACTIVE or
                 (item["run"] or {}).get("itch_check", {}).get("state") in ACTIVE or
                 item["block"] == _BUSY_UPLOAD for item in members)
    active = active or any(item["artifact"] and db.execute("""
        SELECT 1 FROM records WHERE kind='preparations'
        AND json_extract(document,'$.restore_archive')=?
        AND json_extract(document,'$.state') IN ('queued','running') LIMIT 1
        """, (item["artifact"]["id"],)).fetchone() for item in members)
    steam_release = _find(db, "releases", rollout["release"]) if rollout.get("release") else None
    return {"rollout": rollout, "members": members, "changed": current != track or any(item["revised"] for item in members),
            "commit_mismatch": len(commits) > 1, "active": active, "release": steam_release}


def rollout_details(manager: Publishing, rollout_id: str) -> dict:
    with manager.store.transaction() as db:
        return _details(manager, db, rollout_id)


def review_token(details: dict) -> str:
    return digest([(item["artifact"]["id"], item["artifact"]["digest"], (item["run"] or {}).get("id")) if item["same_build"] else None
                   for item in details["members"]])


def ready_to_approve(details: dict) -> bool:
    return (not (details["changed"] or details["commit_mismatch"])
            and all(item["same_build"] and not item["block"] and (item["run"] or {}).get("state") not in UNCERTAIN
                    for item in details["members"])
            and (not details["rollout"].get("approved_by") or any(not item["run"] or
                 item["run"]["state"] not in ACTIVE | SUCCESS for item in details["members"])))


def approve_rollout(manager: Publishing, rollout_id: str, expected: str, principal: str,
                    tools: frozenset[str]) -> dict:
    with manager.store.transaction() as db:
        details = _details(manager, db, rollout_id)
        rollout = details["rollout"]
        _available([item["project"] for item in details["members"]], tools)
        if review_token(details) != expected or not ready_to_approve(details):
            raise RolloutError("The reviewed rollout changed or has a blocked destination. Review it again before approving.")
        for item in details["members"]:
            run = item["run"]
            if not run or run["state"] not in ACTIVE | SUCCESS:
                run = manager.queue_upload(db, item["artifact"], item["project"], principal)
            item["member"]["run"] = run["id"]
        rollout.update(approved_by=safe_text(principal, limit=80), approved_at=now())
        return manager.store.put(db, "rollouts", rollout)


def can_reprepare(details: dict, item: dict) -> bool:
    return (not details["changed"] and
            (not item["same_build"] or (item["artifact"] or {}).get("invalid_snapshot")) and
            (item["request"] or {}).get("state") not in ACTIVE and
            (item["run"] or {}).get("state") not in ACTIVE | SUCCESS | UNCERTAIN)


def retry_rollout_preparation(manager: Publishing, rollout_id: str, destination: str, tools: frozenset[str]) -> None:
    with manager.store.transaction() as db:
        details = _details(manager, db, rollout_id)
        rollout = details["rollout"]
        item = next((item for item in details["members"] if item["member"]["project"] == destination), None)
        if not item or not can_reprepare(details, item):
            raise RolloutError("Choose a destination that needs preparation for the current track and version.")
        project, member, previous = item["project"], item["member"], item["request"] or {}
        _available([project], tools)
        if source := previous.get("retry_source"):
            try:
                request = _queue_preparation(manager, db, destination, member["revision"], source)
            except ValueError:
                raise RolloutError("Wait for the destination’s current preparation before retrying.") from None
        else:
            request = _queue_member(manager, db, project, member["revision"], rollout["version"], member["mode"])
        member["preparation"] = request["id"]
        manager.store.put(db, "rollouts", rollout)


def steam_ready(details: dict) -> bool:
    if details["changed"] or not details["rollout"].get("approved_by"):
        return False
    for item in details["members"]:
        run = item["run"]
        if not run or run["id"] != item["member"].get("run") or run["state"] not in SUCCESS:
            return False
        if item["member"]["provider"] == "butler" and (
                run.get("itch_check", {}).get("state") in ACTIVE or run.get("itch_observation", {}).get("result") == "failed"):
            return False
        if item["member"]["provider"] == "steamcmd":
            try:
                target(run.get("receipt"), "steamcmd")
            except ValueError:
                return False
    return True


def confirm_steam(manager: Publishing, rollout_id: str, build_id: str, principal: str) -> dict:
    with manager.store.transaction() as db:
        details = _details(manager, db, rollout_id)
        rollout = details["rollout"]
        track = rollout["track"]
        if details["release"]:
            if details["release"]["build_id"] != build_id:
                raise RolloutError("Enter the exact BuildID shown for this rollout.")
            return details["release"]
        steam = next((item for item in details["members"] if item["member"]["project"] == track["steam"]), None)
        run = steam["run"] if steam else None
        if not steam_ready(details) or not run or run.get("receipt") != build_id:
            raise RolloutError("Check the live branch in Steamworks and enter the exact BuildID uploaded for this rollout.")
        release = manager.steamworks_handoff(db, run, track["branch"], project=steam["project"])
        release.update(state="operator-confirmed", confirmed_at=now(), confirmed_by=safe_text(principal, limit=80))
        manager.store.put(db, "releases", release)
        rollout["release"] = release["id"]
        manager.store.put(db, "rollouts", rollout)
        return release


def project_organization(manager: Publishing) -> tuple[list, list, list]:
    with manager.store.transaction() as db:
        groups = manager.store.records(db, "publishing_groups")
        tracks = manager.store.records(db, "publishing_tracks")
        rows = db.execute("""
            SELECT id, json_extract(document, '$.track.id'), json_extract(document, '$.version'),
                   json_extract(document, '$.group_title'), json_extract(document, '$.track.name')
            FROM records WHERE kind='rollouts' ORDER BY rowid DESC LIMIT 30
            """)
        recent = [{"id": key, "track": track, "version": version, "project": title, "name": name}
                  for key, track, version, title, name in rows]
        return groups, tracks, recent
