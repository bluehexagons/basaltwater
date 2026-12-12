"""Optional release notices. Only metadata is read, independently of preparation."""

from __future__ import annotations

from lib.publishing_release_workflow import release_catalog
from lib.publishing_rollouts import RolloutError, _find, _reviewed_group
from lib.publishing_store import file_lock, now

INTERVAL = 3600
LEASE = "release-discovery.lock"


def configure(manager, group_id: str, revision: str, mode: str):
    with manager.store.transaction() as db:
        group = _reviewed_group(db, group_id, revision)
        if not group.get("github_repository") or group.get("archived") or mode not in {"enable", "disable", "check"}:
            raise RolloutError("Open an active GitHub project to change release checks.")
        if mode == "disable":
            db.execute("DELETE FROM records WHERE kind='publishing_watches' AND id=?", (group_id,))
            return
        watch = _find(db, "publishing_watches", group_id) or {"id": group_id}
        watch.update(enabled=mode == "enable" or watch.get("enabled", False), next_at=0, generation=manager.store.new_id())
        manager.store.put(db, "publishing_watches", watch)
    manager._wake_idle_worker(LEASE, queue="discovery")


def due(db, instant):
    rows = db.execute("""
        SELECT watch.id FROM records AS watch JOIN records AS project ON project.id=watch.id
        WHERE watch.kind='publishing_watches' AND project.kind='publishing_groups'
        AND NOT coalesce(json_extract(project.document, '$.archived'), 0)
        AND json_extract(watch.document, '$.next_at') <= ?
        ORDER BY json_extract(watch.document, '$.next_at'), watch.rowid LIMIT 5
        """, (instant,))
    return [row[0] for row in rows]


def discover(manager):
    with file_lock(manager.store.root / LEASE):
        with manager.store.transaction() as db:
            pending = due(db, now())
        for key in pending:
            with manager.store.transaction() as db:
                watch = _find(db, "publishing_watches", key)
                group = _find(db, "publishing_groups", key)
                if not watch or not group or group.get("archived") or watch.get("next_at") is None or watch["next_at"] > now():
                    continue
            try:
                releases = release_catalog(manager, key)
                latest = next((tag for tag, prerelease, assets in releases if not prerelease and assets), "")
                first = next((tag for tag, _, assets in releases if assets), "")
                preview = first if first != latest else ""
                result = {"tag": latest, "prerelease": preview, "failed": False}
            except (OSError, RuntimeError, ValueError):
                result = {"failed": True}
            with manager.store.transaction() as db:
                current = _find(db, "publishing_groups", key)
                if (not current or current.get("archived") or current.get("github_id") != group["github_id"]
                        or _find(db, "publishing_watches", key) != watch):
                    continue
                instant = now()
                watch.update(**result, checked=instant, next_at=instant + INTERVAL if watch["enabled"] else None)
                manager.store.put(db, "publishing_watches", watch)
