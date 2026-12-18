"""Review and apply a repository's declarative GitHub release mappings."""

from __future__ import annotations

from lib.atomic_io import parse_json
from lib.publishing import MAX_STEAM_DEPOTS, Publishing, steam_depots, target
from lib.publishing_branches import owns_version_branch, previous_branch, previous_policy, valid_branch, version_policy
from lib.publishing_github import release_asset_pattern, repository_publishing_plan
from lib.publishing_platforms import itch_browser_channel
from lib.publishing_project_import import itch_game
from lib.publishing_release_storage import archive_default
from lib.publishing_rollouts import EDITIONS, MAX_ITCH_CHANNELS, RolloutError, github_group, save_track
from lib.publishing_store import digest, identifier, safe_text
from lib.validators import validate_steam_account_name


PLAN_MAX_BYTES = 16 * 1024
MAX_TRACKS = 8
_DEFAULT_POLICY = ("version_branch", "stable_line", "previous_branch")


def _object(value, required: set[str], optional: set[str], label: str) -> dict:
    if not isinstance(value, dict) or not required <= value.keys() <= required | optional:
        raise RolloutError(f"Check the fields in {label} against the publishing plan example.")
    if any(type(value[key]) is not bool for key in {"unwrap", "hidden"} & value.keys()):
        raise RolloutError(f"Use true or false for optional flags in {label}.")
    return value


def _itch(value) -> dict:
    item = _object(value, {"target", "archive"}, {"unwrap", "hidden"}, "an itch.io channel")
    return {**item, "target": target(item["target"], "butler"), "archive": release_asset_pattern(item["archive"])}


def _previous(steam: dict) -> str:
    default = steam["branch"].lower() in {"public", "default"}
    return previous_branch({**steam, "branch": "default"}).lower() if default else ""


def _steam(value) -> dict:
    item = _object(value, {"app", "branch", "depots"}, {"unwrap", *_DEFAULT_POLICY}, "a Steam destination")
    branch = item["branch"]
    if not valid_branch(branch):
        raise RolloutError("Enter the default branch or an exact Steam beta name.")
    if "version_branch" in item or "stable_line" in item:
        if branch.lower() not in {"public", "default"}:
            raise RolloutError("Configure version branches on the Default Steam track.")
        try:
            version_policy(item.get("version_branch"), item.get("stable_line", ""))
        except ValueError as exc:
            raise RolloutError(str(exc)) from None
    if "previous_branch" in item:
        if branch.lower() not in {"public", "default"}:
            raise RolloutError("Configure the previous-release branch on the Default Steam track.")
        if not isinstance(item["previous_branch"], str):
            raise RolloutError("Enter the previous-release branch name, or an empty string to turn it off.")
        try:
            previous_policy(item["previous_branch"])
        except ValueError as exc:
            raise RolloutError(str(exc)) from None
    depots = item["depots"]
    if not isinstance(depots, dict) or not 1 <= len(depots) <= MAX_STEAM_DEPOTS:
        raise RolloutError(f"Map between one and {MAX_STEAM_DEPOTS} Steam depots to release archives.")
    depots = {target(key, "steamcmd"): release_asset_pattern(pattern) for key, pattern in depots.items()}
    if len(set(depots.values())) != len(depots):
        raise RolloutError("Use a different archive pattern for each Steam depot.")
    return {**item, "app": target(item["app"], "steamcmd"), "depots": depots,
            "branch": "default" if branch.lower() in {"public", "default"} else branch}


def _project_tracks(plan: dict) -> list[dict]:
    """Expand build roles and storefront listings into normal release tracks."""
    plan = _object(plan, {"version", "builds"}, {"itch", "steam"}, "the publishing plan")
    raw = plan["builds"]
    if not isinstance(raw, dict) or not 1 <= len(raw) <= 16:
        raise RolloutError("Declare between one and sixteen named builds.")
    builds = {}
    for name, value in raw.items():
        name = identifier(name)
        item = _object(value, {"archive"}, {"edition", "unwrap"}, f"build {name}")
        edition = item.get("edition", "full")
        if not isinstance(edition, str) or edition not in EDITIONS:
            raise RolloutError("Use full or demo as each build's edition.")
        builds[name] = (edition, release_asset_pattern(item["archive"]), item.get("unwrap"))
    result = {(stage, edition): {"name": ("Demo " if edition == "demo" else "") + stage, "edition": edition, "itch": []}
              for edition in EDITIONS for stage in ("Default", "Testing", "itch.io")}

    if "itch" in plan:
        itch = _object(plan["itch"], {"game", "channels"}, {"testing_game", "demo_game", "demo_testing_game"}, "itch.io")
        live = itch_game(itch["game"])
        # Quick setup sends empty strings for optional fields left blank.
        testing = itch_game(itch["testing_game"]) if itch.get("testing_game", "") != "" else ""
        demo_live = itch_game(itch["demo_game"]) if itch.get("demo_game", "") != "" else live
        demo_testing = itch_game(itch["demo_testing_game"]) if itch.get("demo_testing_game", "") != "" else testing
        channels = itch["channels"]
        if not isinstance(channels, dict) or not channels or channels.keys() - builds.keys():
            raise RolloutError("Map named builds to itch.io channels.")
        browser_games = set()
        for role, channel in channels.items():
            if not isinstance(channel, str):
                raise RolloutError("Use a channel name for each itch.io build.")
            edition, archive, unwrap = builds[role]
            pages = (demo_live, demo_testing) if edition == "demo" else (live, testing)
            for stage, page in zip(("Default", "Testing"), pages):
                if not page:
                    continue
                item = _itch({"target": f"{page}:{channel}", "archive": archive,
                              **({"unwrap": unwrap} if unwrap is not None else {})})
                if itch_browser_channel(item["target"]):
                    if page in browser_games:
                        raise RolloutError("Each itch.io page can play one browser build. Use a separate page for the other build.")
                    browser_games.add(page)
                result[stage, edition]["itch"].append(item)

    if "steam" in plan:
        steam = _object(plan["steam"], set(), set(EDITIONS), "Steam")
        for edition, value in steam.items():
            item = _object(value, {"app", "depots"}, {"testing_branch", "unwrap", *_DEFAULT_POLICY},
                           f"Steam {EDITIONS[edition]}")
            depots = item["depots"]
            if not isinstance(depots, dict) or not depots or any(
                    not isinstance(role, str) or role not in builds or builds[role][0] != edition for role in depots.values()):
                raise RolloutError("Map each Steam depot to a build from its own edition.")
            wrap = {builds[role][2] for role in depots.values()} - {None}
            if len(wrap) > 1 or wrap and item.get("unwrap", next(iter(wrap))) not in wrap:
                raise RolloutError("Use consistent archive unwrapping across an app’s Steam depots.")
            steam_config = {"app": item["app"], "depots": {key: builds[role][1] for key, role in depots.items()}}
            if "unwrap" in item or wrap:
                steam_config["unwrap"] = item.get("unwrap", next(iter(wrap), False))
            policy = {key: item[key] for key in _DEFAULT_POLICY if key in item}
            result["Default", edition]["steam"] = {**steam_config, "branch": "default", **policy}
            if "testing_branch" in item:
                branch = item["testing_branch"]
                if not isinstance(branch, str) or branch.casefold() in {"default", "public"}:
                    raise RolloutError("Use a Steam beta branch for Testing.")
                result["Testing", edition]["steam"] = {**steam_config, "branch": item["testing_branch"]}
                if not result["Testing", edition]["itch"]:
                    # Without a restricted page, itch.io goes first and is checked before Steam Testing.
                    result["itch.io", edition]["itch"], result["Default", edition]["itch"] = result["Default", edition]["itch"], []
    return [track for track in result.values() if track["itch"] or track.get("steam")]


def parse_plan(raw: bytes) -> list[dict]:
    """Validate a small, versioned document containing only publication data."""
    if len(raw) > PLAN_MAX_BYTES:
        raise RolloutError("The repository publishing plan exceeds the size limit.")
    try:
        plan = parse_json(raw)
        version = plan.get("version") if isinstance(plan, dict) else None
        if type(version) is not int or version not in (1, 2):
            raise RolloutError("Use publishing plan version 1 or 2.")
        if version == 2:
            plan = {"version": 1, "tracks": _project_tracks(plan)}
        plan = _object(plan, {"version", "tracks"}, set(), "the publishing plan")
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
                config = (edition, {key: value for key, value in steam.items()
                                    if key not in {"branch", *_DEFAULT_POLICY}})
                if steam_apps.setdefault(app, config) != config:
                    raise RolloutError("Keep a Steam app’s depot settings consistent across tracks and use a separate AppID for the demo.")
                branch = (app, steam["branch"].lower())
                if branch in steam_branches:
                    raise RolloutError("A Steam app and branch can appear in only one track.")
                for earlier in tracks:
                    other = earlier["steam"]
                    if other and other["app"] == app and (owns_version_branch(steam, other["branch"])
                                                          or owns_version_branch(other, steam["branch"])):
                        raise RolloutError("Use a separate Steam branch for Testing and version branches.")
                    if other and other["app"] == app and (_previous(steam) == other["branch"].lower()
                                                          or _previous(other) == steam["branch"].lower()):
                        raise RolloutError("Use a separate Steam branch for Testing and the previous release.")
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


def steam_build_account(manager: Publishing, db, supplied: str) -> str:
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
        username = steam_build_account(manager, db, steam_username) if any(track["steam"] for track in tracks) else ""
        review = digest([group, tracks, current, list(existing.values()), archive_default(db), username])
        if expected and expected != review:
            raise RolloutError("The repository plan or VM settings changed. Review the current plan before applying it.")

        # Channels can move from Default to the track that publishes itch.io first.
        itch_first = {existing["butler", channel["target"]]["id"] for track in tracks if not track["steam"]
                      for channel in track["itch"] if ("butler", channel["target"]) in existing}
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
                if saved.get("version_branch") and not (track["steam"] or {}).get("version_branch"):
                    raise RolloutError(f"{saved['name']} has a version branch rule. Include it in the plan or turn it off in Track settings first.")
                if saved and (set(saved["destinations"]) - {*itch_ids, steam_id, *(itch_first if steam_id else ())}
                              or saved.get("edition", "full") != track["edition"]
                              or saved["steam"] and saved["branch"].lower() != branch.lower()):
                    raise RolloutError(f"{saved['name']} has a different edition, Steam branch or additional destinations. Review it in Track settings first.")
                save_track(manager, group["id"], track["name"], steam_id, branch, itch_ids, edition=track["edition"],
                           version_branch=(track["steam"] or {}).get("version_branch", ""),
                           stable_line=(track["steam"] or {}).get("stable_line", ""),
                           previous=(track["steam"] or {}).get("previous_branch"),
                           track_id=saved.get("id", ""), expected=digest(saved) if saved else "", db=db)
        finally:
            if not expected:
                db.execute("ROLLBACK TO publishing_plan")
                db.execute("RELEASE publishing_plan")
    return review
