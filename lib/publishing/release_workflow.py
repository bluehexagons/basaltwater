"""One release across the full game, demo and every audience."""

from __future__ import annotations

from lib.publishing.workflow import PROVIDERS, Publishing, destination_revision, target
from lib.publishing.branches import previous_branch, version_target
from lib.publishing.github import expand_asset_pattern, published_release_archives
from lib.publishing.itch import failed_check, queue_check, status_build_id
from lib.publishing.platforms import itch_browser_channel, suggest_itch_archive
from lib.publishing.playtest import PlaytestBuilds
from lib.publishing.project_import import itch_game
from lib.publishing.rollouts import (
    ACTIVE, BUSY_UPLOAD, EDITIONS, SUCCESS, RolloutError, _find, _require, _source_revisions, _track_sources, approve_rollout, destination_matches_group, github_group,
    confirm_previous, confirm_steam, ready_uploads, replaced_uploads, review_token, rollout_archive_fields, rollout_complete, rollout_details, save_track, start_rollout,
)
from lib.publishing.store import digest, now
from lib.release_management import validate_release_tag

SCOPES = {"all": "Full game + demo", **EDITIONS}
# The suggested order. A project uses the steps it has a track for, and each one can run at any time.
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
    """Suggest the stage that usually follows, skipping the ones this release does not use."""
    order = list(STAGES)
    return next((key for key in order[order.index(stage) + 1:] if plan.get(key)), "")


def first_stage(plan: dict) -> str:
    return next((stage for stage in STAGES if plan.get(stage)), "")


def started_stages(workspace: dict) -> list[str]:
    return [stage for stage in STAGES if workspace["rollouts"].get(stage)]


def release_finished(plan: dict, complete: set[str]) -> bool:
    """A release ends on its last public stage. One that only reaches Testing is still a playtest."""
    last = "live" if plan.get("live") else "itch" if plan.get("itch") else ""
    return bool(last) and last in complete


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
    errors = {stage: " ".join(dict.fromkeys(EDITIONS[entry["edition"]] + " · " + row["error"]
                                            for entry in tracks for row in entry["rows"] if row["error"]))
              for stage, tracks in entries.items()}
    if version_issues:
        errors["live"] = " ".join(dict.fromkeys(filter(None, [errors["live"], *version_issues])))
    notes = []
    if prerelease and (entries["itch"] or entries["live"]):
        notes.append("GitHub marks this as a prerelease.")
    if entries["testing"] and entries["live"] and not any(errors.values()):
        missing = audience["live"] - audience["testing"] - audience["itch"]
        if any(item[1] == "butler" for item in missing) and not any(item[1] == "butler" for item in audience["testing"]):
            notes.append("Default publishes to itch.io, but Testing has no itch.io page. Those files go public without a test upload.")
        elif missing:
            notes.append("Default uses a build or Steam depot that Testing does not cover.")
    plan = {stage: [{key: value for key, value in item.items() if key != "rows"} for item in tracks]
            for stage, tracks in entries.items() if tracks or stage != "itch"}
    key = digest([group_id, group.get("github_id") or group["git_source"], tag, scope, plan])[:40]
    configs = {item["track"]["id"]: item for tracks in stages.values() for item in tracks}
    route = {stage: [_route_stop(configs[entry["track"]]["track"], configs[entry["track"]]["projects"], entry.get("version_branch", ""))
                     for entry in tracks] for stage, tracks in entries.items()}
    return {"id": key, "group": group, "tag": tag, "prerelease": prerelease, "scope": scope, "plan": plan, "route": route,
            "tracks": [item["track"] for configs in stages.values() for item in configs],
            "entries": entries, "errors": errors, "notes": notes}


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


def _queue_stage(manager: Publishing, db, workspace: dict, stage: str, tools: frozenset[str], upload_as: str = "") -> None:
    if not workspace["plan"].get(stage):
        raise RolloutError(f"This release has no {STAGES.get(stage, 'such')} step.")
    workspace["rollouts"][stage] = [
        start_rollout(manager, item["track"], item["revision"], workspace["tag"], tools,
                      source_revision=item["sources"], archives=item["archives"], workspace=workspace["id"],
                      version_branch=item.get("version_branch", ""), db=db)["id"]
        for item in workspace["plan"][stage]
    ]
    if upload_as:
        _upload_when_ready(workspace, stage, upload_as)


def _upload_when_ready(workspace: dict, stage: str, principal: str, destination: str = "") -> None:
    """Remember to upload this step once its builds are prepared. Naming a destination leaves the others alone."""
    waiting = workspace.setdefault("upload_after", {})
    if not destination:
        waiting[stage] = {"by": principal}
    elif stage not in waiting:
        waiting[stage] = {"by": principal, "only": [destination]}
    elif "only" in waiting[stage] and destination not in waiting[stage]["only"]:
        waiting[stage]["only"].append(destination)


def _stop_waiting(manager: Publishing, db, workspace_id: str, stage: str) -> None:
    workspace = _require(db, "publishing_workspaces", workspace_id, "release")
    waiting = workspace.get("upload_after", {})
    if waiting.pop(stage, None) is not None:
        if not waiting:
            del workspace["upload_after"]
        manager.store.put(db, "publishing_workspaces", workspace)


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
    return {stage for stage in STAGES if plan_changed(db, workspace, tracks, sources, stage=stage)}


def default_issue(workspace: dict, tracks: dict) -> str:
    """Explain why the project's stable version line keeps this version off Default."""
    for entry in workspace["plan"].get("live", []):
        try:
            if track := tracks.get(entry["track"]):
                version_target(track, workspace["tag"])
        except ValueError as exc:
            return str(exc)
    return ""


def open_stage(steps: dict) -> str:
    """Without a choice, show the first started stage that still has something to do."""
    return next((stage for stage in steps if not steps[stage]["complete"]), list(steps)[-1])


def start_release(manager: Publishing, preview: dict, expected: str, tools: frozenset[str], *, stage: str = "", repeat: str = "",
                  upload_as: str = "") -> dict:
    """Start one step of a release. The others can follow in any order, or never.

    `upload_as` names who asked for the upload, which then follows as soon as the builds are prepared.
    """
    stage = stage or first_stage(preview["plan"])
    if preview["id"] != expected or not preview["plan"].get(stage):
        raise RolloutError("This release changed since you opened the page. Check its files and try again.")
    if preview["errors"][stage]:
        raise RolloutError(preview["errors"][stage])
    with manager.store.transaction() as db:
        key = digest([expected, repeat])[:40] if repeat else expected
        record = _find(db, "publishing_workspaces", key)
        if record and record["rollouts"].get(stage):
            return record
        if repeat:
            prior = workspace_details(manager, preview["group"]["id"], repeat, db=db)
            previous = prior["workspace"]
            if (not any(step["complete"] or step["replaced"] for step in prior["steps"].values()) or
                    previous.get("original", previous["id"]) != expected or previous["plan"] != preview["plan"]):
                raise RolloutError("Choose a release that was already published with the same files and settings.")
        group = _require(db, "publishing_groups", preview["group"]["id"], "project")
        current = _track_set(manager, db, group, tools, preview["scope"])
        revisions = {stage: [(digest(item["track"]), digest(item["revisions"])) for item in tracks]
                     for stage, tracks in current.items() if tracks}
        reviewed = {stage: [(item["revision"], item["sources"]) for item in tracks] for stage, tracks in preview["plan"].items() if tracks}
        if group != preview["group"] or revisions != reviewed:
            raise RolloutError("The project’s storefronts changed since you opened the page. Check them and try again.")
        if record:
            _queue_stage(manager, db, record, stage, tools, upload_as)
            return manager.store.put(db, "publishing_workspaces", record)
        record = {key: preview[key] for key in ("id", "tag", "scope", "plan")}
        if repeat:
            record.update(id=key, original=expected, repeat=repeat)
            if group.get("git_source"):
                fingerprints = {item["run"].get("artifact_digest") for rollouts in prior["stages"].values()
                                for details in rollouts for item in details["members"] if _approved(item)}
                if len(fingerprints) != 1 or not all(fingerprints):
                    raise RolloutError("The previous build could not be identified. Use a new version.")
                record["original_digest"] = fingerprints.pop()
        included = {entry["edition"] for entries in record["plan"].values() for entry in entries}
        record["label"] = EDITIONS[next(iter(included))] if len(included) == 1 else SCOPES["all"]
        record.update(group=preview["group"]["id"], rollouts={}, created=now())
        _queue_stage(manager, db, record, stage, tools, upload_as)
        return manager.store.put(db, "publishing_workspaces", record)


def _public_destinations(db, workspace, tracks, builds, stage):
    """Use one snapshot for the comparison on screen and the upload revision."""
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


def _approved(item: dict) -> bool:
    return bool(item["run"] and item["member"].get("run") == item["run"]["id"])


def _step(stage: str, stages: dict, *, changed: bool, git: bool, original: str, builds: PlaytestBuilds) -> dict:
    """Read one stage on its own, so a problem in another one never holds it up."""
    current = stages[stage]
    others = [item for key, rollouts in stages.items() if key != stage
              for details in rollouts for item in details["members"] if _approved(item)]
    compared = [item for details in current for item in details["members"]] + others
    commits = {item["artifact"].get("github_provenance", {}).get("commit") for item in compared if item["same_build"]}
    commits.discard(None)
    mismatch = False
    if git:
        # A producer may replace a completed export without changing its version.
        # Compare the actual snapshots with the ones already published.
        fingerprints = {item["artifact"]["digest"] for item in compared if item["same_build"]}
        if original:
            fingerprints.add(original)
        mismatch = None in fingerprints or len(fingerprints) > 1
    blocked = changed or mismatch or len(commits) > 1 or any(details["changed"] or details["commit_mismatch"] for details in current)
    for details in current:
        for item in details["members"]:
            if _approved(item) and item["run"]["state"] in SUCCESS and any(
                    builds.changed(item["member"], item["run"], details[switch]) for switch in ("release", "version_release")):
                item["superseded"] = True
    return {"stage": stage, "current": current, "blocked": blocked, "mismatch": mismatch, "changed": changed,
            "ready": [] if blocked else [details for details in current if ready_uploads(details)],
            "complete": bool(current) and not blocked and all(rollout_complete(details) for details in current),
            "replaced": replaced_uploads(current)}


def workspace_details(manager: Publishing, group_id: str, workspace_id: str, stage: str = "", *, db=None) -> dict:
    """Describe a release and the chosen stage. Without one, open the first stage that still has something to do."""
    if db is None:
        with manager.store.transaction() as connection:
            return workspace_details(manager, group_id, workspace_id, stage, db=connection)
    workspace = _require(db, "publishing_workspaces", workspace_id, "release")
    if workspace["group"] != group_id:
        raise RolloutError("Open this release from its publishing project.")
    group = _require(db, "publishing_groups", group_id, "project")
    stages = {key: [rollout_details(manager, rollout, db=db) for rollout in workspace["rollouts"].get(key, [])]
              for key in STAGES}
    tracks = {track["id"]: track for track in manager.store.records(db, "publishing_tracks")}
    changed = changed_stages(db, workspace, tracks, {})
    builds = PlaytestBuilds(db)
    steps = {key: _step(key, stages, changed=key in changed, git=bool(group.get("git_source")),
                        original=workspace.get("original_digest", ""), builds=builds)
             for key in started_stages(workspace)}
    for key, item in steps.items():
        item["waiting"] = key in workspace.get("upload_after", {})
    if stage not in steps:
        stage = open_stage(steps)
    step = steps[stage]
    ready = step["ready"]
    destinations = _public_destinations(db, workspace, tracks, builds, stage) if ready and stage != "testing" else []
    token = digest([[(item["rollout"]["id"], review_token(item)) for item in ready], destinations]) if ready else ""
    following = next_stage(workspace["plan"], stage)
    return {**step, "workspace": workspace, "group": group, "stages": stages, "steps": steps, "review": token,
            "web_missing": [item["member"]["target"] for details in step["current"] for item in details["members"] if item["web_entry"] == 0],
            # A stage that was added or edited since then needs the current settings.
            "outdated": changed, "next": "" if following in steps else following,
            "route": _workspace_route(db, workspace, stages, tracks),
            "finished": release_finished(workspace["plan"], {key for key, item in steps.items() if item["complete"]}),
            "default_error": default_issue(workspace, tracks), "destinations": destinations}


def stage_itch_uploads(view: dict) -> tuple[list[dict], str]:
    """Bind a status refresh to the exact uploads shown, across editions."""
    uploads = [run for details in view["current"] for item in details["members"]
               if item["member"]["provider"] == "butler" and (run := item["run"])
               and item["member"].get("run") == run["id"] and run["state"] in SUCCESS
               and status_build_id(run) and not failed_check(run)]
    return uploads, digest([view["stage"], [(run["id"], run["receipt"]) for run in uploads]])


def check_stage_channels(manager: Publishing, group_id: str, workspace_id: str, stage: str, expected: str, tools: frozenset[str]) -> None:
    with manager.store.transaction() as db:
        view = workspace_details(manager, group_id, workspace_id, stage, db=db)
        uploads, revision = stage_itch_uploads(view)
        if not uploads or expected != revision:
            raise RolloutError("The uploads changed since you opened the page. Check this step and try again.")
        if "butler" not in tools:
            raise RolloutError("Install Butler to check itch.io channels.")
        for run in uploads:
            queue_check(manager, run["id"], db=db)


def stage_of(workspace: dict, rollout_id: str) -> str:
    """Find the stage a rollout belongs to, so its actions never depend on which one is open."""
    return next((stage for stage, rollouts in workspace["rollouts"].items() if rollout_id in rollouts), "")


def check_switch(manager: Publishing, db, group_id: str, workspace_id: str, rollout_id: str) -> None:
    stage = stage_of(_require(db, "publishing_workspaces", workspace_id, "release"), rollout_id)
    if not stage or workspace_details(manager, group_id, workspace_id, stage, db=db)["blocked"]:
        raise RolloutError("This step’s settings or files changed. Check it before switching a branch.")


def confirm_stage_steam(manager: Publishing, group_id: str, workspace_id: str, rollout_id: str,
                        build_id: str, principal: str, *, checked: bool = False, version_branch: str = "") -> None:
    with manager.store.transaction() as db:
        check_switch(manager, db, group_id, workspace_id, rollout_id)
        confirm_steam(manager, rollout_id, build_id, principal, checked=checked, workspace=workspace_id,
                      version_branch=version_branch, db=db)


def confirm_stage_previous(manager: Publishing, group_id: str, workspace_id: str, rollout_id: str,
                           build_id: str, principal: str, *, checked: bool = False) -> None:
    with manager.store.transaction() as db:
        check_switch(manager, db, group_id, workspace_id, rollout_id)
        confirm_previous(manager, rollout_id, build_id, principal, checked=checked, workspace=workspace_id, db=db)


def upload_stage(manager: Publishing, group_id: str, workspace_id: str, stage: str, expected: str,
                 principal: str, tools: frozenset[str], *, only: set[str] | None = None) -> None:
    """Queue every ready upload in one stage, or only the named destinations."""
    with manager.store.transaction() as db:
        view = workspace_details(manager, group_id, workspace_id, stage, db=db)
        if view["stage"] != stage or not expected or expected != view["review"]:
            raise RolloutError("The files or destinations changed since you opened this page. Check them and upload again.")
        _upload(manager, db, view, principal, tools, only)
        _stop_waiting(manager, db, workspace_id, stage)


def _upload(manager: Publishing, db, view: dict, principal: str, tools: frozenset[str], only: set[str] | None) -> None:
    chosen = {details["rollout"]["id"]: {item["member"]["project"] for item in ready_uploads(details)} for details in view["ready"]}
    if only is not None:
        if not only or only - set().union(*chosen.values()):
            raise RolloutError("Choose at least one destination that is ready to upload.")
        chosen = {key: ready & only for key, ready in chosen.items()}
    for details in view["ready"]:
        key = details["rollout"]["id"]
        if chosen[key]:
            approve_rollout(manager, key, review_token(details), principal, tools, only=chosen[key],
                            workspace=view["workspace"]["id"], db=db)


def hold_stage(manager: Publishing, group_id: str, workspace_id: str, stage: str) -> None:
    """Keep the prepared builds, but wait for the operator before uploading them."""
    with manager.store.transaction() as db:
        if _require(db, "publishing_workspaces", workspace_id, "release")["group"] != group_id:
            raise RolloutError("Open this release from its publishing project.")
        _stop_waiting(manager, db, workspace_id, stage)


def resume_upload(manager: Publishing, workspace_id: str, stage: str, principal: str, destination: str) -> None:
    """Carry on with the upload after the operator fixed a destination."""
    with manager.store.transaction() as db:
        workspace = _require(db, "publishing_workspaces", workspace_id, "release")
        uploaded = any(_require(db, "rollouts", key, "rollout").get("approved_by") for key in workspace["rollouts"].get(stage, []))
        _upload_when_ready(workspace, stage, principal, destination if uploaded else "")
        manager.store.put(db, "publishing_workspaces", workspace)


def _upload_settled(manager: Publishing, workspace_id: str, stage: str) -> tuple[bool, bool]:
    """Upload one waiting step if every build is ready. Report whether it stopped waiting and whether it queued anything."""
    with manager.store.transaction() as db:
        workspace = _find(db, "publishing_workspaces", workspace_id)
        waiting = (workspace or {}).get("upload_after", {}).get(stage)
        if not waiting:
            return True, False
        view = workspace_details(manager, workspace["group"], workspace_id, stage, db=db)
        members = [item for details in view["current"] for item in details["members"]
                   if "only" not in waiting or item["member"]["project"] in waiting["only"]]
        if any((item["request"] or {}).get("state") in ACTIVE or item.get("restore", {}).get("state") in ACTIVE
               or item["block"] == BUSY_UPLOAD for item in members):
            return False, False
        ready = {item["member"]["project"] for details in view["ready"] for item in ready_uploads(details)}
        chosen = {item["member"]["project"] for item in members
                  if not (_approved(item) and item["run"]["state"] in ACTIVE | SUCCESS)}
        # One destination with a problem keeps the whole step back, so players never get half a release.
        queued = bool(chosen) and chosen <= ready
        if queued:
            _upload(manager, db, view, waiting["by"], frozenset(PROVIDERS), chosen)
        _stop_waiting(manager, db, workspace_id, stage)
        return True, queued


def upload_prepared(manager: Publishing) -> bool:
    """Upload every step whose operator already asked for it, once its builds have settled."""
    with manager.store.transaction() as db:
        waiting = [(record["id"], stage) for record in manager.store.records(db, "publishing_workspaces")
                   for stage in record.get("upload_after", {})]
    progress = uploads = False
    for workspace, stage in waiting:
        try:
            settled, queued = _upload_settled(manager, workspace, stage)
        except ValueError:
            # The page explains what changed. Leave the upload to the operator.
            with manager.store.transaction() as db:
                _stop_waiting(manager, db, workspace, stage)
            settled, queued = True, False
        progress, uploads = progress or settled, uploads or queued
    if uploads:
        manager.start_worker(queue="dispatch")
    return progress


def prepare_issue(view: dict, stage: str) -> str:
    """Say why this release cannot start a step. The state of the other steps is never a reason."""
    if not view["workspace"]["plan"].get(stage):
        return "This release was started without that step."
    if stage in view["outdated"]:
        return f"The {STAGES[stage]} settings changed after this release was started."
    return view["default_error"] if stage == "live" else ""


def _check_prepare(view: dict, stage: str) -> None:
    if issue := prepare_issue(view, stage):
        raise RolloutError(issue)


def prepare_stage(manager: Publishing, group_id: str, workspace_id: str, stage: str, tools: frozenset[str], *,
                  upload_as: str = "") -> None:
    """Start any step of this release with the files it already pinned. Other steps can be in any state."""
    view = workspace_details(manager, group_id, workspace_id)
    if stage in view["steps"]:
        return
    _check_prepare(view, stage)
    group = view["group"]
    if not group.get("git_source"):
        published = next(iter(release_catalog(manager, group_id, view["workspace"]["tag"])), None)
        if not published:
            raise RolloutError("This GitHub release is no longer available.")
        with manager.store.transaction() as db:
            repositories = {_require(db, "projects", key, "destination")["github_repository"]
                            for entry in view["workspace"]["plan"][stage]
                            for key in _require(db, "publishing_tracks", entry["track"], "track")["destinations"]}
        pins = {digest({**asset, "repository": repository}) + "|" + name
                for name, asset in published[2].items() for repository in repositories}
        if any(set(entry["archives"].values()) - pins for entry in view["workspace"]["plan"][stage]):
            raise RolloutError("A file in this release changed on GitHub. Open this version from the release list to use the current files.")
    with manager.store.transaction() as db:
        view = workspace_details(manager, group_id, workspace_id, db=db)
        if stage in view["steps"]:
            return
        _check_prepare(view, stage)
        # The pins travel with the plan. The preparation worker checks each one again.
        _queue_stage(manager, db, view["workspace"], stage, tools, upload_as)
        manager.store.put(db, "publishing_workspaces", view["workspace"])
