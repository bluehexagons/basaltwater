"""Set a release live on its Steam branches with the saved publisher API key.

Default is never switched here. Steam can ask for approval on a phone before it changes.
"""

from __future__ import annotations

import time

from lib.publishing.workflow import Publishing
from lib.publishing.release_workflow import check_switch, confirm_stage_previous, confirm_stage_steam
from lib.publishing.rollouts import (
    ACTIVE, RolloutError, _find, _require, confirm_previous, confirm_steam, rollout_details, settle_switch, steam_member,
    steam_ready, switchable_branches, wait_for_switches,
)
from lib.publishing.steam import (
    STEAM_ERRORS, SteamRefused, _unresolved_beta, api_key_saved, app_branches, beta_branch, request, verify_live_build,
)
from lib.publishing.store import PublishingBusy, file_lock

# Steam can take a moment to report a branch it just changed.
READBACK_DELAYS = (0, 2, 5)


def _current(manager: Publishing, db, rollout_id: str) -> dict:
    rollout = _require(db, "rollouts", rollout_id, "rollout")
    if workspace := rollout.get("workspace"):
        check_switch(manager, db, _require(db, "publishing_workspaces", workspace, "release")["group"], workspace, rollout_id)
    return rollout_details(manager, rollout_id, db=db)


def request_switch(manager: Publishing, rollout_id: str, branch: str, principal: str, *, workspace: str = "") -> None:
    """Ask the worker to set one non-default branch live with this release."""
    if not api_key_saved(manager):
        raise RolloutError("Save the Steamworks API key under Accounts so the panel can switch this branch.")
    with manager.store.transaction() as db:
        details = _current(manager, db, rollout_id)
        rollout = details["rollout"]
        if rollout.get("workspace", "") != workspace:
            raise RolloutError("Switch this branch from the project’s release page.")
        if branch not in switchable_branches(details) or not steam_ready(details):
            raise RolloutError("This branch cannot be switched with this build. Reload the page to see its current state.")
        if branch in rollout.get("switches", {}):
            return
        wait_for_switches(rollout, [branch], principal)
        manager.store.put(db, "rollouts", rollout)


def switch_waiting(manager: Publishing) -> None:
    """Switch every branch whose upload has finished. Each request is sent once and read back."""
    with manager.store.transaction() as db:
        waiting = db.execute("""
            SELECT json_extract(intent.value, '$.at'), rollout.id, intent.key
            FROM records AS rollout, json_each(rollout.document, '$.switches') AS intent
            WHERE rollout.kind='rollouts' ORDER BY 1, 2, 3
            """).fetchall()
    for _, rollout_id, branch in waiting:
        try:
            with file_lock(manager.store.root / "steamcmd.lock"):
                _switch(manager, rollout_id, branch)
        except PublishingBusy:
            return


def _switch(manager: Publishing, rollout_id: str, branch: str) -> None:
    with manager.store.transaction() as db:
        rollout = _find(db, "rollouts", rollout_id)
        entry = (rollout or {}).get("switches", {}).get(branch)
        if not entry:
            return
        try:
            details = _current(manager, db, rollout_id)
            offered = branch in switchable_branches(details)
        except ValueError:
            # The page explains what changed. Leave the branch to the operator.
            offered = False
        if offered and (steam_member(details)["run"] or {}).get("state") in ACTIVE:
            return
        if not offered or not steam_ready(details):
            settle_switch(rollout, branch)
            manager.store.put(db, "rollouts", rollout)
            return
    try:
        _apply(manager, details, branch, entry)
    except (RolloutError, SteamRefused) as exc:
        error = str(exc)
    except STEAM_ERRORS:
        error = "Steam’s branches could not be read. Check the API key and its app permissions under Accounts, then try again."
    else:
        return
    with manager.store.transaction() as db:
        rollout = _find(db, "rollouts", rollout_id)
        if rollout and branch in rollout.get("switches", {}):
            settle_switch(rollout, branch, error)
            manager.store.put(db, "rollouts", rollout)


def _apply(manager: Publishing, details: dict, branch: str, entry: dict) -> None:
    rollout = details["rollout"]
    steam = steam_member(details)
    app, build_id = steam["member"]["target"], steam["run"]["receipt"]
    workspace = rollout.get("workspace", "")
    place = (rollout["track"]["group"], workspace) if workspace else ()
    principal = entry["by"]
    observed = app_branches(manager, app)
    previous = branch == rollout.get("previous_branch")
    attempted = entry.get("build_id")
    wanted = attempted or (_outgoing_build(details, observed, branch, build_id) if previous else build_id)
    if wanted:
        _set_live(manager, rollout["id"], steam["run"]["id"], app, branch, wanted, observed, attempted=bool(attempted))
    if previous:
        record = confirm_stage_previous if place else confirm_previous
        record(manager, *place, rollout["id"], wanted, principal, checked=True)
        return
    record = confirm_stage_steam if place else confirm_steam
    record(manager, *place, rollout["id"], build_id, principal, checked=True,
           version_branch=branch if branch == rollout.get("version_branch") else "")


def _outgoing_build(details: dict, observed: dict, branch: str, build_id: str) -> str:
    """Find the build this release replaces on Default, or nothing when Default has never had one."""
    live = observed["public"]["build_id"]
    if details["release"] and live != build_id:
        raise RolloutError("Default moved to another build. Check the release currently live in Steamworks.")
    if live == "0":
        return ""
    if live != build_id and not details["release"]:
        return live
    # Default was switched first, so use the build recorded there before this release.
    known = details.get("on_default")
    if known and known.receipt != build_id:
        return known.receipt
    raise RolloutError(f"Default already has this build and there is no record of the one before it. Set {branch} in Steamworks.")


def _set_live(manager: Publishing, rollout_id: str, run_id: str, app: str, branch: str, build_id: str,
              observed: dict, *, attempted: bool) -> None:
    selected = observed.get(beta_branch(branch))
    if not selected:
        raise RolloutError(f"This app has no {branch} branch. Create it in Steamworks, then try again.")
    if selected["default"]:
        raise RolloutError(f"Steam lists {branch} as the default branch. Switch it in Steamworks.")
    if selected["build_id"] == build_id:
        return
    if not attempted:
        # Bind the write to the current release again after the branch lookup.
        with manager.store.transaction() as db:
            details = _current(manager, db, rollout_id)
            rollout = details["rollout"]
            intent = rollout.get("switches", {}).get(branch)
            if (intent is None or not steam_ready(details) or branch not in switchable_branches(details)
                    or steam_member(details)["run"]["id"] != run_id):
                raise RolloutError("The release or branch changed. Reload the release before setting it live.")
            if _unresolved_beta(db, app, branch):
                raise RolloutError("Reconcile the earlier promotion on this branch in Steam releases, then try again.")
            # After an interruption the worker will only read back this BuildID.
            intent["build_id"] = build_id
            manager.store.put(db, "rollouts", rollout)
        try:
            request(manager, "SetAppBuildLive", {"appid": app, "buildid": build_id, "betakey": branch}, mutate=True)
        except SteamRefused:
            raise
        except STEAM_ERRORS:
            # Steam may have accepted a request whose response was lost.
            pass
    for delay in READBACK_DELAYS:
        time.sleep(delay)
        try:
            if verify_live_build(manager, app, branch, build_id):
                return
        except STEAM_ERRORS:
            continue
    raise RolloutError(f"Steam does not show BuildID {build_id} on {branch} yet. Try again, or check the branch in Steamworks.")
