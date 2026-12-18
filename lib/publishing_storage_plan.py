"""Plan removal of prepared builds against the full publishing ledger."""

from __future__ import annotations

from collections import defaultdict
import json

from lib.publishing_store import digest, identifier


class StoragePlanError(ValueError):
    """A safe explanation for the operator."""


def _holds(db):
    holds = defaultdict(set)
    for key, state, branch in db.execute("""
            SELECT json_extract(r.document,'$.artifact'), json_extract(r.document,'$.state'),
                   json_extract(s.document,'$.branch')
            FROM records r LEFT JOIN records s ON s.kind='releases' AND json_extract(s.document,'$.run')=r.id
            WHERE r.kind='runs' AND json_extract(r.document,'$.artifact') IS NOT NULL"""):
        if branch:
            holds[key].add("Release history · " + branch)
        if state in {"queued", "running", "unknown", "uploaded-unverified"}:
            holds[key].add("Active or unresolved upload")
    for key, rollback, state, steam, switch in db.execute("""
            SELECT json_extract(p.document,'$.artifact'), json_extract(t.document,'$.version_branch'),
                   json_extract(r.document,'$.state'), json_extract(t.document,'$.track.steam'),
                   json_extract(t.document,'$.release')
            FROM records t, json_each(t.document,'$.members') m
            JOIN records p ON p.kind='preparations' AND p.id=json_extract(m.value,'$.preparation')
            LEFT JOIN records r ON r.kind='runs' AND r.id=json_extract(m.value,'$.run')
            WHERE t.kind='rollouts'"""):
        if rollback:
            holds[key].add("Version branch · " + rollback)
        if state not in {"uploaded", "operator-confirmed"} or (steam and not switch):
            holds[key].add("Release review")
    for (key,) in db.execute("""SELECT json_extract(document,'$.restore_archive') FROM records
            WHERE kind='preparations' AND json_extract(document,'$.state') IN ('queued','running')"""):
        holds[key].add("Archive restore")
    return holds


def inventory(db):
    """Use recorded file sizes so unavailable mounts cannot block the planner."""
    holds = _holds(db)
    reviews = {row[0] for row in db.execute("""SELECT d.id FROM records d JOIN reviews r ON r.revision=d.id
        WHERE d.kind='drafts' AND r.hash=json_extract(d.document,'$.hash')""")}
    builds = []
    for raw, size, target in db.execute("""
            SELECT json_remove(a.document,'$.entries','$.bundled_text'),
                   (SELECT sum(json_extract(value,'$.size')) FROM json_each(a.document,'$.entries')),
                   json_extract(p.document,'$.target')
            FROM records a JOIN records p ON p.kind='projects' AND p.id=json_extract(a.document,'$.project')
            WHERE a.kind='artifacts' ORDER BY json_extract(a.document,'$.created'), a.id"""):
        item = json.loads(raw)
        key = item["id"]
        if any(item.get(field, {}).get("state") in {"queued", "running"} for field in ("itch_preview", "steam_preview")):
            holds[key].add("Build comparison")
        if any(item.get("text_reviews", {}).get(path) not in reviews for path in item.get("public_text", [])):
            holds[key].add("Pending text review")
        source = item.get("source") or {}
        files = {}
        if storage := item.get("archive_storage"):
            files[storage["id"]] = (storage["mount"], source.get("size"))
        for depot, storage in item.get("depot_archives", {}).items():
            files[storage["id"]] = (storage["mount"], source["depots"][depot].get("size"))
        if item.get("snapshot"):
            files["local-" + key] = ("Publisher", size)
        if item.get("archive_needs_restore") or item.get("invalid_snapshot"):
            files = {name: (mount, None) for name, (mount, _) in files.items()}
        builds.append({"id": key, "version": item["build_id"], "target": target, "project": item["project"],
                       "created": item["created"], "digest": item["digest"], "holds": sorted(holds[key]), "files": files})
    return builds


def estimate(builds, selected):
    files = {name: info for item in builds if item["id"] in selected for name, info in item["files"].items()}
    shared = {name for item in builds if item["id"] not in selected for name in item["files"] if name in files}
    locations = defaultdict(int)
    unknown = 0
    for name, (mount, size) in files.items():
        if name in shared:
            continue
        if size is None:
            unknown += 1
        else:
            locations[mount] += size
    return {"locations": dict(locations), "unknown": unknown, "shared": len(shared)}


def plan(db, keys):
    selected = {identifier(key) for key in keys}
    if not selected or len(selected) != len(keys) or len(selected) > 15:
        raise StoragePlanError("Select between 1 and 15 distinct builds per cleanup.")
    builds = inventory(db)
    chosen = [item for item in builds if item["id"] in selected]
    if len(chosen) != len(selected) or any(item["holds"] for item in chosen):
        raise StoragePlanError("A selected build is protected or unavailable. Review the current list.")
    savings = estimate(builds, selected)
    return chosen, savings, digest([chosen, savings])


def remove_selected(manager, keys, revision):
    with manager.store.transaction() as db:
        chosen, _, expected = plan(db, keys)
        if revision != expected:
            raise StoragePlanError("The selection or estimated savings changed. Preview the cleanup again.")
        for item in chosen:
            manager.remove_artifact(item["id"], db=db)
