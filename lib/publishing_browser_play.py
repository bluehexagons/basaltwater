"""One operator-confirmed browser embed per itch.io game page."""

from __future__ import annotations

from lib.publishing_itch import rollout_channel_status
from lib.publishing_platforms import itch_browser_channel
from lib.publishing_project_import import DiscoveryError, list_itch_games
from lib.publishing_rollouts import SUCCESS, RolloutError, _require
from lib.publishing_store import digest, now, safe_text


def browser_upload(run: dict) -> bool:
    project = run["project_config"]
    return (run["operation"] == "upload" and project["provider"] == "butler"
            and itch_browser_channel(project["target"]) and run["state"] in SUCCESS)


def editor_url(manager, run_id: str) -> str:
    with manager.store.transaction() as db:
        run = manager.store.get(db, "runs", run_id)
        if not browser_upload(run):
            raise ValueError("Choose an uploaded itch.io browser build.")
        game = run["project_config"]["target"].partition(":")[0]
    # Resolve only on an explicit editor visit, outside the state transaction.
    try:
        for item in list_itch_games(manager):
            if item["game"] == game and item.get("id"):
                return f'https://itch.io/game/edit/{item["id"]}'
    except DiscoveryError:
        pass
    return "https://itch.io/dashboard"


def browser_setups(manager, db=None) -> dict:
    """Index the latest successful upload per web channel, including older installations."""
    if db is None:
        with manager.store.transaction() as connection:
            return browser_setups(manager, connection)
    confirmed = {item["target"]: item for item in manager.store.records(db, "browser_play")}
    rows = db.execute("""
        SELECT id, json_extract(document, '$.project_config.target')
        FROM records WHERE kind='runs' AND json_extract(document, '$.operation')='upload'
        AND json_extract(document, '$.project_config.provider')='butler'
        AND json_extract(document, '$.state') IN ('uploaded','operator-confirmed')
        ORDER BY json_extract(document, '$.created') DESC, rowid DESC
        """)
    latest = {}
    for run_id, target in rows:
        if target not in latest and itch_browser_channel(target):
            latest[target] = {"run": run_id, "confirmed": confirmed.get(target)}
    return latest


def setup_for(run: dict | None, setups: dict) -> dict | None:
    if run and browser_upload(run):
        setup = setups.get(run["project_config"]["target"])
        if setup and setup["run"] == run["id"] and rollout_channel_status(run) in {"current", "unverified"}:
            return setup
    return None


def confirm_browser_play(manager, run_id: str, principal: str, *, rollout: str = "") -> dict:
    with manager.store.transaction() as db:
        run = _require(db, "runs", run_id, "upload")
        if not browser_upload(run) or rollout_channel_status(run) not in {"current", "unverified"}:
            raise RolloutError("Check the current itch.io upload before confirming browser play.")
        target = run["project_config"]["target"]
        setup = browser_setups(manager, db)[target]
        if run_id != setup["run"]:
            raise RolloutError("Open the latest upload for this channel and test it on itch.io.")
        result = {"run": run_id}
        if rollout:
            record = _require(db, "rollouts", rollout, "rollout")
            if not any(member.get("run") == run_id for member in record["members"]):
                raise RolloutError("Open the upload from its release review.")
            result = ({"workspace": record["workspace"], "group": record["track"]["group"]}
                      if record.get("workspace") else {"rollout": rollout})
        if (setup["confirmed"] or {}).get("run") != run_id:
            manager.store.put(db, "browser_play", {
                "id": digest(target.partition(":")[0]), "target": target, "run": run_id,
                "version": run.get("build_id", ""), "by": safe_text(principal, limit=80), "at": now(),
            })
        return result
