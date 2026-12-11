"""Review and apply a repository's declarative GitHub release mappings."""

from __future__ import annotations

import re

from lib.atomic_io import parse_json
from lib.publishing import MAX_STEAM_DEPOTS, Publishing, steam_depots, target
from lib.publishing_github import release_asset_pattern, repository_publishing_plan
from lib.publishing_release_storage import archive_default
from lib.publishing_rollouts import EDITIONS, MAX_ITCH_CHANNELS, RolloutError, github_group, save_track
from lib.publishing_store import digest, identifier, safe_text
from lib.validators import validate_steam_account_name


PLAN_MAX_BYTES = 16 * 1024
MAX_TRACKS = 8


def _object(value, required: set[str], optional: set[str], label: str) -> dict:
    if not isinstance(value, dict) or not required <= value.keys() <= required | optional:
        raise RolloutError(f"Check the fields in {label} against the publishing plan example.")
    if any(type(value[key]) is not bool for key in {"unwrap", "hidden"} & value.keys()):
        raise RolloutError(f"Use true or false for optional flags in {label}.")
    return value


def _itch(value) -> dict:
    item = _object(value, {"target", "archive"}, {"unwrap", "hidden"}, "an itch.io channel")
    return {**item, "target": target(item["target"], "butler"), "archive": release_asset_pattern(item["archive"])}


def _steam(value) -> dict:
    item = _object(value, {"app", "branch", "depots"}, {"unwrap"}, "a Steam destination")
    branch = item["branch"]
    if not isinstance(branch, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", branch):
        raise RolloutError("Enter the default branch or an exact Steam beta name.")
    depots = item["depots"]
    if not isinstance(depots, dict) or not 1 <= len(depots) <= MAX_STEAM_DEPOTS:
        raise RolloutError(f"Map between one and {MAX_STEAM_DEPOTS} Steam depots to release archives.")
    depots = {target(key, "steamcmd"): release_asset_pattern(pattern) for key, pattern in depots.items()}
    if len(set(depots.values())) != len(depots):
        raise RolloutError("Use a different archive pattern for each Steam depot.")
    return {**item, "app": target(item["app"], "steamcmd"), "depots": depots,
            "branch": "default" if branch.lower() in {"public", "default"} else branch}


def parse_plan(raw: bytes) -> list[dict]:
    """Validate a small, versioned document containing only publication data."""
    if len(raw) > PLAN_MAX_BYTES:
        raise RolloutError("The repository publishing plan exceeds the size limit.")
    try:
        plan = _object(parse_json(raw), {"version", "tracks"}, set(), "the publishing plan")
        if type(plan["version"]) is not int or plan["version"] != 1:
            raise RolloutError("Use publishing plan version 1.")
        if not isinstance(plan["tracks"], list) or not 1 <= len(plan["tracks"]) <= MAX_TRACKS:
            raise RolloutError(f"Provide between one and {MAX_TRACKS} release tracks.")
        tracks = []
        names = set()
        itch_targets = set()
        steam_apps = {}
        steam_branches = set()
        for value in plan["tracks"]:
            item = _object(value, {"name"}, {"edition", "itch", "steam"}, "a release track")
            name = safe_text(item["name"], limit=60).strip()
            name.encode("utf-8")
            edition = item.get("edition", "full")
            channels = item.get("itch", [])
            if not name or name.casefold() in names:
                raise RolloutError("Give every release track a unique, nonempty name.")
            if not isinstance(edition, str) or edition not in EDITIONS:
                raise RolloutError("A track edition must be full or demo.")
            if not isinstance(channels, list) or len(channels) > MAX_ITCH_CHANNELS:
                raise RolloutError(f"Provide up to {MAX_ITCH_CHANNELS} itch.io channels per track.")
            itch = [_itch(channel) for channel in channels]
            steam = _steam(item["steam"]) if "steam" in item else None
            if not itch and not steam:
                raise RolloutError("Give each release track at least one storefront destination.")
            for channel in itch:
                if channel["target"] in itch_targets:
                    raise RolloutError("Give each track its own itch.io channels. Demo channels must be separate from full game channels.")
                itch_targets.add(channel["target"])
            if steam:
                app = steam["app"]
                config = (edition, {key: value for key, value in steam.items() if key != "branch"})
                if steam_apps.setdefault(app, config) != config:
                    raise RolloutError("Keep a Steam app’s depot settings consistent across tracks and use a separate AppID for the demo.")
                branch = (app, steam["branch"].lower())
                if branch in steam_branches:
                    raise RolloutError("A Steam app and branch can appear in only one track.")
                steam_branches.add(branch)
            names.add(name.casefold())
            tracks.append({"name": name, "edition": edition, "itch": itch, "steam": steam})
        return tracks
    except RolloutError:
        raise
    except (TypeError, ValueError):
        raise RolloutError("Check the JSON, storefront IDs and .zip or .tar.gz archive patterns in the publishing plan.") from None


def read_plan(manager: Publishing, group_id: str) -> tuple[dict, list[dict]]:
    group = github_group(manager, group_id)
    raw = repository_publishing_plan(manager.home, group["github_repository"], private=group["github_private"], limit=PLAN_MAX_BYTES)
    return group, parse_plan(raw)


def _destinations(track: dict):
    for channel in track["itch"]:
        yield "butler", channel["target"], channel
    if steam := track["steam"]:
        yield "steamcmd", steam["app"], steam


def _steam_account(manager: Publishing, db, supplied: str) -> str:
    username = supplied.strip()
    if not username:
        account = next((item for item in manager.store.records(db, "accounts") if item["id"] == "steamcmd"), {})
        username = account.get("username", "")
    if username and not validate_steam_account_name(username):
        raise RolloutError("Enter the Steam build account’s sign-in name.")
    return username


def _save_destination(manager: Publishing, db, group: dict, service: str, address: str, config: dict,
                      existing: dict | None, steam_username: str, *, shared_outside_plan: bool) -> str:
    repository = group["github_repository"]
    if existing and repository.lower() != existing.get("github_repository", "").lower():
        raise RolloutError(f"{address} already uses a different build source. Check its destination settings first.")
    steam = service == "steamcmd"
    key = existing["id"] if existing else manager.store.new_id()
    options = {"github_private": group["github_private"] or bool((existing or {}).get("github_private")),
               "github_repository": repository}
    for flag, field in (("unwrap", "github_unwrap"), ("hidden", "hidden")):
        if flag in config:
            options[field] = config[flag]
    if steam:
        mappings = config["depots"]
        if existing and set(mappings) != set(steam_depots(existing)):
            raise RolloutError(f"Steam app {address} already has different depot IDs. Check its destination settings first.")
        ids = steam_depots(existing) if existing else sorted(mappings, key=int)
        if len(ids) == 1:
            options["github_asset"] = mappings[ids[0]]
        else:
            options["github_depot_assets"] = mappings
    else:
        options["github_asset"] = config["archive"]
    if existing:
        # These fields were validated when the plan was read. Keep VM-specific
        # storage, credentials and attestation policy on a saved destination.
        updated = dict(existing)
        for field, value in options.items():
            if value:
                updated[field] = value
            else:
                updated.pop(field, None)
        if steam and len(ids) > 1:
            updated.pop("github_asset", None)
        if updated != existing:
            if shared_outside_plan:
                raise RolloutError(f"Include all tracks using Steam app {address} before changing its shared archive settings.")
            manager.store.put(db, "projects", updated)
        return key
    if steam:
        if not steam_username:
            raise RolloutError("Sign in to Steam under Accounts or enter the Steam build account name before reviewing this plan.")
        options.update(depot=ids[0], username=steam_username, extra_depots=",".join(ids[1:]))
        if len(ids) > 1:
            options["github_depot_assets"] = "\n".join(depot + "=" + mappings[depot] for depot in ids)
    label = "Steam App " + address if steam else address.partition(":")[2]
    manager.save_project(key, "", service, address, title=f"{group['title']} · {label[:55]}", create_only=True, db=db, **options)
    return key


def review_plan(manager: Publishing, group: dict, tracks: list[dict], tools: frozenset[str], *,
                steam_username: str = "", expected: str = "") -> str:
    """Validate without writes, or atomically save only the exact reviewed plan."""
    with manager.store.transaction() as db:
        if manager.store.get(db, "publishing_groups", group["id"]) != group:
            raise RolloutError("The publishing project changed. Reopen the repository plan.")
        saved_tracks = manager.store.records(db, "publishing_tracks")
        own_tracks = {item["name"].casefold(): item for item in saved_tracks if item["group"] == group["id"]}
        targets = {(service, address) for track in tracks for service, address, _ in _destinations(track)}
        if {service for service, _ in targets} - tools:
            raise RolloutError("Install Butler and/or SteamCMD for the storefronts used by this plan.")
        existing = {}
        for item in manager.store.records(db, "projects"):
            key = (item["provider"], item["target"])
            if key in targets:
                if key in existing:
                    raise RolloutError(f"{item['target']} has multiple saved destinations. Resolve them before importing this plan.")
                existing[key] = item
        participating = {item["id"] for item in existing.values()}
        current = [item for item in saved_tracks if item["group"] == group["id"] or participating.intersection(item["destinations"])]
        track_names = {track["name"].casefold() for track in tracks}
        omitted_steam_tracks = {track["steam"] for name, track in own_tracks.items()
                                if name not in track_names and track["steam"]}
        username = _steam_account(manager, db, steam_username) if any(track["steam"] for track in tracks) else ""
        review = digest([group, tracks, current, list(existing.values()), archive_default(db), username])
        if expected and expected != review:
            raise RolloutError("The repository plan or VM settings changed. Review the current plan before applying it.")

        if not expected:
            db.execute("SAVEPOINT publishing_plan")
        try:
            ids = {}
            for track in tracks:
                itch_ids = []
                steam_id = ""
                for service, address, config in _destinations(track):
                    key = (service, address)
                    if key not in ids:
                        previous = existing.get(key)
                        ids[key] = _save_destination(manager, db, group, service, address, config, previous, username,
                                                     shared_outside_plan=bool(previous and previous["id"] in omitted_steam_tracks))
                    if service == "butler":
                        itch_ids.append(ids[key])
                    else:
                        steam_id = ids[key]
                saved = own_tracks.get(track["name"].casefold(), {})
                branch = track["steam"]["branch"] if steam_id else ""
                if saved and (set(saved["destinations"]) - {*itch_ids, steam_id}
                              or saved.get("edition", "full") != track["edition"]
                              or saved["steam"] and saved["branch"].lower() != branch.lower()):
                    raise RolloutError(f"{saved['name']} has a different edition, Steam branch or additional destinations. Review it in Track settings first.")
                save_track(manager, group["id"], track["name"], steam_id, branch, itch_ids, edition=track["edition"],
                           track_id=saved.get("id", ""), expected=digest(saved) if saved else "", db=db)
        finally:
            if not expected:
                db.execute("ROLLBACK TO publishing_plan")
                db.execute("RELEASE publishing_plan")
    return review
