"""One release review across the full game, demo and both audiences."""

from __future__ import annotations

from lib.publishing import Publishing, destination_revision, target
from lib.publishing_branches import previous_branch, version_target
from lib.publishing_github import expand_asset_pattern, published_release_archives
from lib.publishing_itch import failed_check, queue_check, status_build_id
from lib.publishing_platforms import itch_browser_channel, suggest_itch_archive
from lib.publishing_playtest import PlaytestBuilds
from lib.publishing_project_import import itch_game
from lib.publishing_rollouts import (
    EDITIONS, SUCCESS, RolloutError, _find, _require, _source_revisions, _track_sources, approve_rollout, destination_matches_group, github_group,
    confirm_previous, confirm_steam, ready_to_approve, replaced_uploads, review_token, rollout_archive_fields, rollout_complete, rollout_details, save_track, start_rollout,
)
from lib.publishing_store import digest, now, safe_text
from lib.release_management import validate_release_tag

SCOPES = {"all": "Full game + demo", **EDITIONS}
# Stages run in this order. A project uses the ones it has a track for.
STAGES = {"itch": "itch.io", "testing": "Testing", "live": "Default"}
ITCH_TRACKS = {"full": "itch.io", "demo": "Demo itch.io"}
_TRACK_NAMES = {"itch": {"itch", "itch.io", "itch first", "demo itch", "demo itch.io"},
                "testing": {"testing", "demo testing"}, "live": {"default", "live", "demo default", "demo live", "demo"}}


def _stage(track: dict) -> str:
    name = track["name"].casefold()
    if track["steam"]:
        if track["branch"] == "default":
            return "live"
        return "testing" if name in _TRACK_NAMES["testing"] or track["branch"].casefold() in {"test", "testing", "beta"} else ""
    return next((stage for stage, names in _TRACK_NAMES.items() if name in names), "")


def next_stage(plan: dict, stage: str) -> str:
    """Name the stage that follows, skipping the ones this release does not use."""
    order = list(STAGES)
    return next((key for key in order[order.index(stage) + 1:] if plan.get(key)), "")


def first_stage(plan: dict) -> str:
    return next((stage for stage in STAGES if plan.get(stage)), "")


def current_stage(workspace: dict) -> str:
    return next((stage for stage in reversed(STAGES) if workspace["rollouts"].get(stage)), "testing")


def release_finished(plan: dict, stage: str, complete: bool) -> bool:
    """A release ends on a public stage. One that only reaches Testing is still a playtest."""
    return complete and stage != "testing" and not next_stage(plan, stage)


def testing_defaults(tracks: list[dict], scope: str = "all") -> dict[str, dict]:
    """Find unambiguous Default tracks that still need a testing audience."""
    result = {}
    for edition in EDITIONS:
        if scope not in ("all", edition):
            continue
        own = [track for track in tracks if track.get("edition", "full") == edition]
        live = [track for track in own if _stage(track) == "live"]
        if len(live) == 1 and not any(_stage(track) == "testing" for track in own):
            result[edition] = live[0]
    return result


def testing_revision(group: dict, defaults: dict, projects: dict) -> str:
    return digest([group, defaults, {key: destination_revision(projects[key])
                                     for track in defaults.values() for key in track["destinations"]}])


def create_testing_tracks(manager: Publishing, group_id: str, expected: str, choices: dict[str, str],
                          tools: frozenset[str], *, scope: str = "all") -> list[dict]:
    """Mirror Default's saved build settings without changing the live destinations."""
    with manager.store.transaction() as db:
        group = _require(db, "publishing_groups", group_id, "project")
        tracks = manager.store.records(db, "publishing_tracks")
        defaults = testing_defaults([track for track in tracks if track["group"] == group_id], scope)
        projects = {item["id"]: item for item in manager.store.records(db, "projects")}
        if group.get("archived") or not defaults or testing_revision(group, defaults, projects) != expected:
            raise RolloutError("The project changed. Review the current tracks before adding Testing.")
        public_pages = {projects[key]["target"].partition(":")[0] for track in tracks if _stage(track) == "live"
                        for key in track["destinations"] if key != track["steam"] and key in projects}
        taken = {item["target"] for item in projects.values()}
        browser_pages = {address.partition(":")[0] for address in taken if itch_browser_channel(address)}
        created = []
        for edition, track in defaults.items():
            name = "Demo Testing" if edition == "demo" else "Testing"
            steam = track["steam"]
            branch = choices.get("beta_" + edition, "").strip()
            if steam and (not branch or branch.casefold() in {"public", "default"}):
                raise RolloutError("Enter a separate Steam beta branch for Testing.")
            _track_sources(db, track, tools, choose_archives=True)
            channels = []
            for key in track["destinations"]:
                if key == steam:
                    continue
                source = projects[key]
                channel = source["target"].partition(":")[2]
                try:
                    page = itch_game(choices.get("itch_" + edition, ""))
                    address = target(page + ":" + channel, "butler")
                except ValueError:
                    raise RolloutError("Enter the restricted itch.io page as a game URL or owner/game.") from None
                if page in public_pages:
                    raise RolloutError("Use a separate restricted itch.io page. This page is used for Default.")
                if address in taken:
                    raise RolloutError(f"{address} is already configured. Choose another page or link the saved destination in Project settings.")
                if itch_browser_channel(address):
                    if page in browser_pages:
                        raise RolloutError("Each itch.io page can play one browser build. Use a different testing page.")
                    browser_pages.add(page)
                taken.add(address)
                # Only the identity and storefront address change. The stored
                # source includes archive selection, storage and attestation policy.
                destination = {**source, "id": manager.store.new_id(), "target": address,
                               "title": name + " · " + channel[:140]}
                manager.store.put(db, "projects", destination)
                channels.append(destination["id"])
            created.append(save_track(manager, group_id, name, steam, branch, channels, edition=edition, db=db))
        return created


def _track_set(manager: Publishing, db, group: dict, tools: frozenset[str], scope: str) -> dict:
    output = {stage: [] for stage in STAGES}
    used: set[tuple[str, str]] = set()
    for track in manager.store.records(db, "publishing_tracks"):
        edition = track.get("edition", "full")
        stage = _stage(track)
        if track["group"] != group["id"] or not stage or scope not in ("all", edition):
            continue
        if (stage, edition) in used:
            raise RolloutError("More than one route is configured for this edition and audience. Review its advanced settings.")
        _, projects, modes = _track_sources(db, track, tools, choose_archives=True)
        if group.get("git_source"):
            if any(mode != "completed" for mode in modes.values()) or any(
                    not destination_matches_group(item, group) for item in projects):
                raise RolloutError("Use the same completed build source for all destinations in this Git project.")
        elif any(mode != "github" for mode in modes.values()):
            raise RolloutError("The release workflow needs GitHub archives for all selected storefronts. Check the project’s build sources.")
        used.add((stage, edition))
        output[stage].append({"track": track, "projects": projects, "revisions": _source_revisions(projects), "edition": edition})
    for tracks in output.values():
        tracks.sort(key=lambda item: item["edition"] != "full")
    if not used:
        raise RolloutError("Connect a storefront for this edition before preparing a release.")
    return output


def release_group(manager: Publishing, group_id: str) -> dict:
    with manager.store.transaction() as db:
        group = _require(db, "publishing_groups", group_id, "project")
        if not (group.get("github_repository") or group.get("git_source")):
            raise RolloutError("Link a build source before selecting a release.")
        return group


def release_catalog(manager: Publishing, group_id: str, tag: str = "") -> list:
    group = github_group(manager, group_id)
    return list(published_release_archives(manager.home, group["github_repository"], private=group["github_private"], tag=tag))


def workspace_route_available(tracks: list[dict]) -> bool:
    return any(_stage(track) for track in tracks)


def release_scopes(manager: Publishing, group_id: str) -> dict[str, str]:
    with manager.store.transaction() as db:
        editions = {track.get("edition", "full") for track in manager.store.records(db, "publishing_tracks")
                    if track["group"] == group_id and _stage(track)}
    return SCOPES if len(editions) > 1 else {"all": next((label for key, label in EDITIONS.items() if key in editions), "All builds")}


def _bindings(config: dict, tag: str, assets: dict) -> tuple[dict, list[dict]]:
    bindings = {}
    rows = []
    for project in config["projects"]:
        seen = set()
        for field, (depot, pattern) in rollout_archive_fields(project).items():
            label = project["target"]
            if project["provider"] == "steamcmd":
                label = f'Steam App {project["target"]} · {config["track"]["branch"]} · Depot {depot or project["depot"]}'
            name = expand_asset_pattern(pattern, tag)
            if not pattern and project["provider"] == "butler":
                name = suggest_itch_archive(project["target"], list(assets), edition=config["edition"])
            archive = assets.get(name)
            error = ""
            if archive is None:
                error = f"Missing {name}" if name else "Choose an archive in project setup"
            elif archive["asset_id"] in seen:
                error = "Choose distinct archives for the Steam depots"
            else:
                seen.add(archive["asset_id"])
                bindings[field] = digest({**archive, "repository": project["github_repository"]}) + "|" + name
            rows.append({"label": label, "project": project, "depot": depot, "name": name, "error": error,
                         "size": archive.get("size", 0) if archive else 0, "asset_id": archive["asset_id"] if archive else None})
    return bindings, rows


def _version_branch_with_testing(entries: dict, stages: dict) -> None:
    """Testers and players who stay on a version line get the build together, ahead of Default."""
    apps = {config["track"]["id"]: next((item["target"] for item in config["projects"] if item["provider"] == "steamcmd"), "")
            for tracks in stages.values() for config in tracks}
    for live in entries["live"]:
        testing = next((item for item in entries["testing"] if apps[item["track"]] and apps[item["track"]] == apps[live["track"]]), None)
        if testing and live.get("version_branch"):
            testing["version_branch"] = live.pop("version_branch")


def release_preview(manager: Publishing, group_id: str, tools: frozenset[str], scope: str, release: tuple) -> dict:
    if scope not in SCOPES:
        raise RolloutError("Choose which editions to include.")
    tag, prerelease, assets = release
    with manager.store.transaction() as db:
        group = _require(db, "publishing_groups", group_id, "project")
        stages = _track_set(manager, db, group, tools, scope)
    entries = {stage: [] for stage in STAGES}
    version_issues = []
    audience = {stage: set() for stage in STAGES}
    for stage, tracks in stages.items():
        for config in tracks:
            if group.get("git_source"):
                bindings, rows = {}, []
                for item in config["projects"]:
                    label = item["target"]
                    if item["provider"] == "steamcmd":
                        label = f'Steam App {label} · {config["track"]["branch"]} · Depot {item["depot"]}'
                    rows.append({"label": label, "project": item, "depot": "", "name": validate_release_tag(tag),
                                 "error": "", "asset_id": None})
            else:
                bindings, rows = _bindings(config, tag, assets)
            track = config["track"]
            try:
                rollback = version_target(track, tag)
            except ValueError as exc:
                rollback = ""
                version_issues.append(str(exc))
            entries[stage].append({"track": track["id"], "revision": digest(track), "sources": digest(config["revisions"]),
                                   **({"version_branch": rollback} if rollback else {}),
                                   "edition": config["edition"], "archives": bindings, "rows": rows})
            for row in rows:
                project = row["project"]
                steam_target = (project["target"], row["depot"] or project["depot"]) if project["provider"] == "steamcmd" else ()
                audience[stage].add((config["edition"], project["provider"], steam_target, row["asset_id"],
                                     bool(project.get("github_unwrap"))))
    _version_branch_with_testing(entries, stages)
    errors = [EDITIONS[entry["edition"]] + " · " + row["error"] for tracks in entries.values()
              for entry in tracks for row in entry["rows"] if row["error"]]
    if entries["testing"] and entries["live"] and not errors:
        missing = audience["live"] - audience["testing"] - audience["itch"]
        if any(item[1] == "butler" for item in missing) and not any(item[1] == "butler" for item in audience["testing"]):
            errors.append("Default publishes to itch.io, but Testing has no itch.io page. Publish itch.io first or add a restricted testing page.")
        elif missing:
            errors.append("Default uses a build or Steam depot that Testing does not cover. Review the project’s archive and storefront settings.")
    plan = {stage: [{key: value for key, value in item.items() if key != "rows"} for item in tracks]
            for stage, tracks in entries.items() if tracks or stage != "itch"}
    if version_issues and not entries["testing"]:
        errors.extend(version_issues)
    key = digest([group_id, group.get("github_id") or group["git_source"], tag, scope, plan])[:40]
    configs = {item["track"]["id"]: item for tracks in stages.values() for item in tracks}
    route = {stage: [_route_stop(configs[entry["track"]]["track"], configs[entry["track"]]["projects"], entry.get("version_branch", ""))
                     for entry in tracks] for stage, tracks in entries.items()}
    return {"id": key, "group": group, "tag": tag, "prerelease": prerelease, "scope": scope, "plan": plan, "route": route,
            "tracks": [item["track"] for configs in stages.values() for item in configs],
            "entries": entries, "blocked": bool(errors), "plan_error": errors[-1] if errors else "",
            "default_error": " ".join(dict.fromkeys(version_issues))}


def _route_stop(track: dict, projects: list[dict], version_branch: str) -> dict:
    """Name every public effect of one track, so a screen can say what its stage will do."""
    steam = next((item for item in projects if item["id"] == track["steam"]), None)
    return {"edition": track.get("edition", "full"), "steam": track["steam"], "app": steam["target"] if steam else "",
            "branch": track["branch"], "version_branch": version_branch, "previous": previous_branch(track) if steam else "",
            "channels": sorted(item["target"] for item in projects if item["provider"] == "butler")}


def _workspace_route(db, workspace: dict, stages: dict, tracks: dict) -> dict[str, list[dict]]:
    """Describe started stages from their own records and later ones from the saved plan."""
    route = {}
    for stage in STAGES:
        if stages[stage]:
            route[stage] = [_route_stop(details["rollout"]["track"], [item["project"] for item in details["members"] if item["project"]],
                                        details["rollout"].get("version_branch", "")) for details in stages[stage]]
            continue
        route[stage] = []
        for entry in workspace["plan"].get(stage, []):
            if track := tracks.get(entry["track"]):
                projects = [project for key in track["destinations"] if (project := _find(db, "projects", key))]
                route[stage].append(_route_stop(track, projects, entry.get("version_branch", "")))
    return route


def _queue_stage(manager: Publishing, db, workspace: dict, stage: str, tools: frozenset[str]) -> None:
    workspace["rollouts"][stage] = [
        start_rollout(manager, item["track"], item["revision"], workspace["tag"], tools,
                      source_revision=item["sources"], archives=item["archives"], workspace=workspace["id"],
                      version_branch=item.get("version_branch", ""), db=db)["id"]
        for item in workspace["plan"][stage]
    ]


def plan_changed(db, workspace: dict, tracks: dict, sources: dict, *, stage: str) -> bool:
    """Compare the selected audience and build settings, caching each track once per request."""
    planned = {entry["track"]: entry for entry in workspace["plan"].get(stage, [])}
    current = {key for key, track in tracks.items() if track["group"] == workspace["group"]
               and workspace["scope"] in ("all", track.get("edition", "full")) and _stage(track) == stage}
    if current != planned.keys():
        return True
    for key, entry in planned.items():
        track = tracks[key]
        if digest(track) != entry["revision"]:
            return True
        if key not in sources:
            try:
                projects = [_require(db, "projects", destination, "destination") for destination in track["destinations"]]
                sources[key] = digest(_source_revisions(projects))
            except RolloutError:
                sources[key] = None
        if sources[key] != entry["sources"]:
            return True
    return False


def changed_stages(db, workspace: dict, tracks: dict, sources: dict) -> set[str]:
    """An itch.io stage only matters until the release leaves it, so adding one never stops a release in progress."""
    return {stage for stage in STAGES if (stage != "itch" or current_stage(workspace) == "itch")
            and plan_changed(db, workspace, tracks, sources, stage=stage)}


def start_release(manager: Publishing, preview: dict, expected: str, tools: frozenset[str], *, repeat: str = "") -> dict:
    if preview["id"] != expected or preview["blocked"]:
        raise RolloutError("The proposed release changed or needs attention. Review the current files again.")
    with manager.store.transaction() as db:
        key = digest([expected, repeat])[:40] if repeat else expected
        if record := _find(db, "publishing_workspaces", key):
            return record
        if repeat:
            prior = workspace_details(manager, preview["group"]["id"], repeat, db=db)
            previous = prior["workspace"]
            if (not (prior["replaced"] or prior["finished"]) or
                    previous.get("original", previous["id"]) != expected or previous["plan"] != preview["plan"]):
                raise RolloutError("Choose a completed release or a replaced build with the same files and settings.")
        group = _require(db, "publishing_groups", preview["group"]["id"], "project")
        current = _track_set(manager, db, group, tools, preview["scope"])
        revisions = {stage: [(digest(item["track"]), digest(item["revisions"])) for item in tracks]
                     for stage, tracks in current.items() if tracks}
        reviewed = {stage: [(item["revision"], item["sources"]) for item in tracks] for stage, tracks in preview["plan"].items() if tracks}
        if group != preview["group"] or revisions != reviewed:
            raise RolloutError("The project’s storefronts changed. Review the current release before preparing it.")
        initial = first_stage(preview["plan"])
        if initial == "itch" and preview["prerelease"]:
            raise RolloutError("GitHub marks this as a prerelease, and this project starts on its public itch.io page. Mark it as a full release first.")
        if initial == "live" and preview["prerelease"]:
            raise RolloutError("GitHub marks this as a prerelease. Set up Testing or choose a published release.")
        record = {key: preview[key] for key in ("id", "tag", "scope", "plan")}
        if preview.get("default_error"):
            record["default_error"] = preview["default_error"]
        if repeat:
            record.update(id=key, original=expected, repeat=repeat)
            if group.get("git_source"):
                fingerprints = {item["run"].get("artifact_digest") for details in prior["current"] for item in details["members"]}
                if len(fingerprints) != 1 or not all(fingerprints):
                    raise RolloutError("The previous build could not be identified. Use a new version.")
                record["original_digest"] = fingerprints.pop()
        included = {entry["edition"] for entries in record["plan"].values() for entry in entries}
        record["label"] = EDITIONS[next(iter(included))] if len(included) == 1 else SCOPES["all"]
        record.update(group=preview["group"]["id"], rollouts={}, created=now())
        _queue_stage(manager, db, record, initial, tools)
        return manager.store.put(db, "publishing_workspaces", record)


def _public_destinations(db, workspace, tracks, builds, stage):
    """Use one snapshot for the comparison on screen and the approval revision."""
    destinations = []
    for entry in workspace["plan"][stage]:
        track = tracks[entry["track"]]
        branch = track["branch"]
        for key in track["destinations"]:
            project = _require(db, "projects", key, "destination")
            provider, target_name = project["provider"], project["target"]
            before = (builds.branches.get((target_name, branch.casefold())) if provider == "steamcmd"
                      else builds.channels.get(target_name))
            destinations.append(dict(edition=entry["edition"], provider=provider, target=target_name, branch=branch, before=before))
            if provider == "steamcmd" and (rollback := entry.get("version_branch")):
                destinations.append(dict(edition=entry["edition"], provider=provider, target=target_name, branch=rollback,
                                         before=builds.branches.get((target_name, rollback.casefold()))))
    return destinations


def workspace_details(manager: Publishing, group_id: str, workspace_id: str, *, db=None) -> dict:
    if db is None:
        with manager.store.transaction() as connection:
            return workspace_details(manager, group_id, workspace_id, db=connection)
    workspace = _require(db, "publishing_workspaces", workspace_id, "release")
    if workspace["group"] != group_id:
        raise RolloutError("Open this release from its publishing project.")
    group = _require(db, "publishing_groups", group_id, "project")
    stages = {stage: [rollout_details(manager, key, db=db) for key in workspace["rollouts"].get(stage, [])]
              for stage in STAGES}
    stage = current_stage(workspace)
    current = stages[stage]
    commits = {item["artifact"].get("github_provenance", {}).get("commit")
               for rollouts in stages.values() for details in rollouts for item in details["members"] if item["same_build"]}
    commits.discard(None)
    web_missing = [item["member"]["target"] for details in current for item in details["members"] if item["web_entry"] == 0]
    # An audience can be added without changing any of the existing rollouts.
    tracks = {track["id"]: track for track in manager.store.records(db, "publishing_tracks")}
    sources = {}
    changed = changed_stages(db, workspace, tracks, sources)
    default_changed = "live" in changed
    default_error = ""
    if not default_changed:
        for entry in workspace["plan"]["live"]:
            try:
                version_target(tracks[entry["track"]], workspace["tag"])
            except ValueError as exc:
                default_error = str(exc)
                break
    blocked = (bool(changed) or len(commits) > 1
               or any(details["changed"] or details["commit_mismatch"] for details in current))
    mismatch = False
    if group.get("git_source"):
        # A producer may replace a completed export without changing its version.
        # Compare the actual snapshots, including the digest approved for the stage before.
        fingerprints = {item["artifact"]["digest"] for details in current for item in details["members"] if item["same_build"]}
        if workspace.get("original_digest"):
            fingerprints.add(workspace["original_digest"])
        if stage != first_stage(workspace["plan"]):
            fingerprints.add(workspace.get("tested_digest"))
        mismatch = None in fingerprints or len(fingerprints) > 1
        blocked = blocked or mismatch
    # The first approval includes the entire selected stage. Subsequent approvals
    # can retry only the destinations that are ready.
    eligible = [details for details in current if ready_to_approve(details)]
    initial = not any(details["rollout"].get("approved_by") for details in current)
    ready = eligible if not (blocked or web_missing or initial and len(eligible) != len(current)) else []
    historical = []
    following = next_stage(workspace["plan"], stage)
    builds = PlaytestBuilds(db) if not blocked and (not initial or ready and stage != "testing") else None
    if builds and not initial:
        for details in current:
            for item in details["members"]:
                member, run = item["member"], item["run"]
                if (run and member.get("run") == run["id"] and run["state"] in SUCCESS
                        and any(builds.changed(member, run, details[switch]) for switch in ("release", "version_release"))):
                    if stage == "testing" or following:
                        item["superseded"] = True
                    else:
                        # A finished Default review remains a receipt for that release.
                        historical.append(member["target"])
    complete = bool(current) and not blocked and all(rollout_complete(details) for details in current)
    replaced = not blocked and not complete and replaced_uploads(current)
    destinations = []
    public = stage if ready and stage != "testing" else following if complete and following == "live" else ""
    if builds and public:
        destinations = _public_destinations(db, workspace, tracks, builds, public)
    token = digest([[(item["rollout"]["id"], review_token(item)) for item in ready], destinations]) if ready else ""
    return {"workspace": workspace, "group": group, "stage": stage, "stages": stages, "current": current, "ready": ready,
            "review": token, "blocked": blocked, "mismatch": mismatch, "web_missing": web_missing,
            "complete": complete, "replaced": replaced, "changed": changed, "next": following,
            "route": _workspace_route(db, workspace, stages, tracks),
            "finished": release_finished(workspace["plan"], stage, complete),
            "default_changed": default_changed, "default_error": default_error,
            "historical": historical, "destinations": destinations}


def stage_itch_uploads(view: dict) -> tuple[list[dict], str]:
    """Bind a status refresh to the exact uploads shown, across editions."""
    uploads = [run for details in view["current"] for item in details["members"]
               if item["member"]["provider"] == "butler" and (run := item["run"])
               and item["member"].get("run") == run["id"] and run["state"] in SUCCESS
               and status_build_id(run) and not failed_check(run)]
    return uploads, digest([view["stage"], [(run["id"], run["receipt"]) for run in uploads]])


def check_stage_channels(manager: Publishing, group_id: str, workspace_id: str, expected: str, tools: frozenset[str]) -> None:
    with manager.store.transaction() as db:
        view = workspace_details(manager, group_id, workspace_id, db=db)
        uploads, revision = stage_itch_uploads(view)
        if not uploads or expected != revision:
            raise RolloutError("The uploads changed. Review this stage before checking itch.io again.")
        if "butler" not in tools:
            raise RolloutError("Install Butler to check itch.io channels.")
        for run in uploads:
            queue_check(manager, run["id"], db=db)


def _switch_view(manager: Publishing, db, group_id: str, workspace_id: str, rollout_id: str) -> None:
    view = workspace_details(manager, group_id, workspace_id, db=db)
    if view["blocked"] or view["replaced"] or not any(item["rollout"]["id"] == rollout_id for item in view["current"]):
        raise RolloutError("Resolve the shared release review before recording a switch.")


def confirm_stage_steam(manager: Publishing, group_id: str, workspace_id: str, rollout_id: str,
                        build_id: str, principal: str, *, checked: bool = False, version_branch: str = "") -> None:
    with manager.store.transaction() as db:
        _switch_view(manager, db, group_id, workspace_id, rollout_id)
        confirm_steam(manager, rollout_id, build_id, principal, checked=checked, workspace=workspace_id,
                      version_branch=version_branch, db=db)


def confirm_stage_previous(manager: Publishing, group_id: str, workspace_id: str, rollout_id: str,
                           build_id: str, principal: str, *, checked: bool = False) -> None:
    with manager.store.transaction() as db:
        _switch_view(manager, db, group_id, workspace_id, rollout_id)
        confirm_previous(manager, rollout_id, build_id, principal, checked=checked, workspace=workspace_id, db=db)


def approve_stage(manager: Publishing, group_id: str, workspace_id: str, expected: str,
                  principal: str, tools: frozenset[str]) -> None:
    with manager.store.transaction() as db:
        view = workspace_details(manager, group_id, workspace_id, db=db)
        if not expected or expected != view["review"]:
            raise RolloutError("The review changed. Check the current release before approving the uploads.")
        for details in view["ready"]:
            approve_rollout(manager, details["rollout"]["id"], review_token(details), principal, tools,
                            workspace=workspace_id, db=db)


def _check_advance(view: dict) -> None:
    stage, following = view["stage"], view["next"]
    if following == "live" and view["default_error"]:
        raise RolloutError(view["default_error"])
    if view["replaced"]:
        raise RolloutError("A Testing build changed. Restart Testing and playtest this version again." if stage == "testing" else
                           "The itch.io build changed. Republish this version to itch.io and check it again.")
    if view["default_changed"]:
        raise RolloutError("Default storefronts changed. Review the current release before publishing.")
    if not view["complete"] or not following:
        raise RolloutError("Finish the testing uploads and required storefront switches before preparing the Default release."
                           if stage == "testing" else "Finish the itch.io uploads before moving this release on.")


def advance_release(manager: Publishing, group_id: str, workspace_id: str, stage: str, principal: str,
                    tools: frozenset[str]) -> str:
    """Prepare the stage after the one just checked, using the same pinned files."""
    view = workspace_details(manager, group_id, workspace_id)
    if list(STAGES).index(view["stage"]) > list(STAGES).index(stage):
        return view["stage"]
    _check_advance(view)
    if not view["group"].get("git_source"):
        published = next(iter(release_catalog(manager, group_id, view["workspace"]["tag"])), None)
        if not published or published[1] and view["next"] == "live":
            raise RolloutError("Mark this GitHub release as a full release before preparing it for Default."
                               if published else "This GitHub release is no longer available.")
        assets = published[2]
        for details in view["current"]:
            for item in details["members"]:
                source = item["member"]["selected_source"]
                archives = source.get("depots", {}).values() if source["kind"] == "github-depots" else [source]
                for archive in archives:
                    actual = assets.get(archive["asset"])
                    if not actual or digest({**actual, "repository": source["repository"]}) != archive["archive_pin"]:
                        raise RolloutError("A tested file changed on GitHub. Prepare and test the new release files before publishing.")
    with manager.store.transaction() as db:
        view = workspace_details(manager, group_id, workspace_id, db=db)
        workspace = view["workspace"]
        if view["stage"] != stage:
            return view["stage"]
        _check_advance(view)
        _track_set(manager, db, view["group"], tools, workspace["scope"])
        if view["group"].get("git_source"):
            tested = {item["artifact"]["digest"] for details in view["current"] for item in details["members"]}
            if len(tested) != 1:
                raise RolloutError(f"Use one completed build for every {STAGES[stage]} destination.")
            workspace["tested_digest"] = tested.pop()
        # The tested archive pins travel with the workspace. The preparation
        # worker verifies each pin when it resolves the release again.
        _queue_stage(manager, db, workspace, view["next"], tools)
        confirmed = {"by": safe_text(principal, limit=80), "at": now()}
        if stage == "testing":
            workspace.update(tested_by=confirmed["by"], tested_at=confirmed["at"])
        else:
            workspace["itch_checked"] = confirmed
        manager.store.put(db, "publishing_workspaces", workspace)
        return view["next"]
