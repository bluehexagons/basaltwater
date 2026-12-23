"""Storefront tracks and reviewed, version-matched release rollouts."""

from __future__ import annotations

from contextlib import nullcontext
import json
import re

from lib.publishing.workflow import Publishing, destination_revision, project_revision, provider, steam_depots, target
from lib.publishing.archive import retained_archives
from lib.publishing.branches import (
    owns_version_branch, previous_branch, previous_policy, valid_branch, version_policy, version_target,
)
from lib.publishing.build_status import BuildSource, project_build_sources
from lib.publishing.github import ReleaseImportError, published_release_archives, release_asset_name
from lib.publishing.itch import allow_retry_from_panel, queue_check, rollout_channel_status, status_build_id
from lib.publishing.platforms import itch_browser_channel
from lib.publishing.playtest import PlaytestBuilds, RecordedBuild
from lib.publishing.preparation import _queue_preparation, queue_archive_restore, queue_rollout_preparation, remember_archive_selection
from lib.publishing.steam import api_key_saved
from lib.publishing.store import PublishingBusy, digest, identifier, now, safe_text
from lib.release_management import validate_release_tag
from lib.validation import validate_github_runner_repository


MAX_ITCH_CHANNELS = 6
EDITIONS = {"full": "Full game", "demo": "Demo"}
SUCCESS = {"uploaded", "operator-confirmed"}
ACTIVE = {"queued", "running"}
UNCERTAIN = {"unknown", "uploaded-unverified"}
BUSY_UPLOAD = "Wait for this destination’s other upload to finish."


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
        group = _require(db, "publishing_groups", group_id, "project") if group_id else {"id": manager.store.new_id()}
        return manager.store.put(db, "publishing_groups", {**group, "title": title})


def import_github_group(manager: Publishing, repository: str, repository_id: int, private: bool, *, group_id: str = "") -> dict:
    repository = validate_github_runner_repository(repository)
    if type(repository_id) is not int or not 0 < repository_id < 2**63 or type(private) is not bool:
        raise ValueError("Invalid GitHub repository metadata")
    slug = repository.split("/", 1)[1]
    title = re.sub(r"[-_]+", " ", slug).strip() or slug
    with manager.store.transaction() as db:
        group = _require(db, "publishing_groups", group_id, "project") if group_id else None
        if group and group.get("git_source"):
            raise RolloutError("This project already uses a Git build source.")
        if group and group.get("github_id") not in (None, repository_id):
            raise RolloutError("This project is already linked to a different GitHub repository.")
        for saved in manager.store.records(db, "publishing_groups"):
            if saved.get("github_id") == repository_id:
                if group and saved["id"] != group_id:
                    raise RolloutError("This GitHub repository already has a publishing project.")
                return saved
            if saved.get("github_repository", "").lower() == repository.lower():
                raise RolloutError("This repository name is already linked to a different GitHub repository.")
        if group:
            for track in manager.store.records(db, "publishing_tracks"):
                if track["group"] == group_id:
                    for destination in track["destinations"]:
                        saved = _require(db, "projects", destination, "destination")
                        if not destination_matches_repository(saved, repository):
                            raise RolloutError("A linked destination uses a different GitHub repository. Check its source first.")
        group = group or {"id": manager.store.new_id(), "title": title}
        return manager.store.put(db, "publishing_groups", {**group, "github_repository": repository,
                                                           "github_id": repository_id, "github_private": private})


def github_group(manager: Publishing, group_id: str) -> dict:
    with manager.store.transaction() as db:
        group = _require(db, "publishing_groups", group_id, "project")
        if not group.get("github_repository"):
            raise RolloutError("Link a GitHub repository to this project first.")
        return group


def destination_matches_repository(destination: dict, repository: str) -> bool:
    source = destination.get("github_repository", "")
    return not (repository and source) or source.lower() == repository.lower()


def git_build_source(group: dict) -> BuildSource:
    if group["archive_root"]:
        return BuildSource("archive", group["archive_root"])
    return BuildSource("local", group["git_source"], record=".basaltwater/publishing-complete.json")


def destination_matches_group(item: dict, group: dict) -> bool:
    if group.get("git_source"):
        return project_build_sources(item) == [git_build_source(group)]
    return destination_matches_repository(item, group.get("github_repository", ""))


def validate_linked_destination_edit(db, previous: dict, updated: dict) -> None:
    """Keep storefront targets and repository ownership consistent with current tracks."""
    changed_target = (updated["provider"], updated["target"]) != (previous["provider"], previous["target"])
    rows = db.execute("""
        SELECT DISTINCT json_extract(records.document, '$.group')
        FROM records, json_each(records.document, '$.destinations') AS member
        WHERE records.kind='publishing_tracks' AND member.value=?
        """, (previous["id"],))
    for (group_id,) in rows:
        if changed_target:
            raise RolloutError("Unlink this destination from its release tracks before changing its storefront target.")
        group = _require(db, "publishing_groups", group_id, "project")
        if group.get("git_source") and not destination_matches_group(updated, group):
            raise RolloutError("Keep this project’s completed build source or unlink the destination before changing it.")
        if not destination_matches_repository(updated, group.get("github_repository", "")):
            raise RolloutError("Use the publishing project’s GitHub repository or a completed build source for this destination.")


def _reviewed_group(db, group_id: str, expected: str) -> dict:
    group = _require(db, "publishing_groups", group_id, "project")
    if digest(group) != expected:
        raise RolloutError("This project changed. Reopen its settings and try again.")
    return group


def archive_group(manager: Publishing, group_id: str, expected: str, *, archived: bool) -> None:
    """Change project list visibility without altering destinations or pending work."""
    with manager.store.transaction() as db:
        group = _reviewed_group(db, group_id, expected)
        if archived:
            group["archived"] = True
        else:
            group.pop("archived", None)
        manager.store.put(db, "publishing_groups", group)


def _destinations_in_use(db, ids: list[str], group_id: str = "") -> bool:
    """Check the full history, including records outside the panel snapshot."""
    return bool(ids and db.execute("""
        WITH targets AS (SELECT value FROM json_each(?))
        SELECT 1 FROM records WHERE
          (kind IN ('artifacts','runs','jobs','drafts','releases','preparations')
           AND json_extract(document,'$.project') IN targets)
          OR (kind='publishing_tracks' AND json_extract(document,'$.group')<>?
              AND EXISTS (SELECT 1 FROM json_each(document,'$.destinations') WHERE value IN targets))
          OR (kind='rollouts' AND EXISTS (
              SELECT 1 FROM json_each(document,'$.members') WHERE json_extract(value,'$.project') IN targets))
        LIMIT 1
        """, (json.dumps(ids), group_id)).fetchone())


def destination_removable(manager: Publishing, key: str) -> bool:
    with manager.store.transaction() as db:
        return not _destinations_in_use(db, [key])


def manage_destination(manager: Publishing, key: str, expected: str, action: str) -> None:
    """Change visibility or forget an unused, unlinked storefront configuration."""
    with manager.store.transaction() as db:
        item = _require(db, "projects", key, "destination")
        if destination_revision(item) != expected:
            raise RolloutError("This destination changed. Review its settings and try again.")
        if db.execute("""
            SELECT 1 FROM records, json_each(document, '$.destinations') AS member
            WHERE kind='publishing_tracks' AND member.value=? LIMIT 1
            """, (key,)).fetchone():
            raise RolloutError("Unlink this destination from its release tracks first.")
        if action == "destination-remove":
            if _destinations_in_use(db, [key]):
                raise RolloutError("This destination has activity. Archive it to preserve its history.")
            db.execute("DELETE FROM records WHERE kind='projects' AND id=?", (key,))
            return
        if action == "destination-archive":
            item["archived"] = True
        elif action == "destination-restore":
            item.pop("archived", None)
        else:
            raise ValueError("Invalid destination action")
        manager.store.put(db, "projects", item)


def _unused_setup(db, group: dict) -> dict | None:
    """Return the exact removable configuration, checking even off-screen history."""
    pool = _find(db, "runner_pools", group["id"])
    if pool and (pool["routes"] or pool["jobs"]):
        return None
    if db.execute("""
        SELECT 1 FROM records WHERE
            (kind='publishing_workspaces' AND json_extract(document,'$.group')=?) OR
            (kind='rollouts' AND json_extract(document,'$.track.group')=?) LIMIT 1
        """, (group["id"], group["id"])).fetchone():
        return None
    tracks = [json.loads(row[0]) for row in db.execute("""
        SELECT document FROM records WHERE kind='publishing_tracks'
        AND json_extract(document,'$.group')=? ORDER BY id
        """, (group["id"],))]
    ids = sorted({key for track in tracks for key in track["destinations"]})
    if _destinations_in_use(db, ids, group["id"]):
        return None
    destinations = [_require(db, "projects", key, "destination") for key in ids]
    return {"revision": digest([group, tracks, destinations]) if tracks else digest(group),
            "targets": [item["target"] for item in destinations], "tracks": [item["id"] for item in tracks],
            "destinations": ids}


def removal_review(manager: Publishing, group_id: str) -> dict | None:
    with manager.store.transaction() as db:
        group = _find(db, "publishing_groups", group_id)
        return _unused_setup(db, group) if group else None


def remove_group(manager: Publishing, group_id: str, expected: str) -> None:
    with manager.store.transaction() as db:
        group = _require(db, "publishing_groups", group_id, "project")
        setup = _unused_setup(db, group)
        if not setup:
            raise RolloutError("This project has activity or linked records. Archive it to keep its history available.")
        if setup["revision"] != expected:
            raise RolloutError("This project changed. Reopen its settings and try again.")
        db.executemany("DELETE FROM records WHERE kind='publishing_tracks' AND id=?", [(key,) for key in setup["tracks"]])
        db.executemany("DELETE FROM records WHERE kind='projects' AND id=?", [(key,) for key in setup["destinations"]])
        db.execute("DELETE FROM records WHERE kind IN ('publishing_groups','publishing_watches','runner_pools') AND id=?", (group_id,))


def save_track(manager: Publishing, group_id: str, name: str, steam: str, branch: str, itch: list[str],
               *, track_id: str = "", expected: str = "", edition: str = "", version_branch: str = "",
               stable_line: str = "", previous: str | None = None, db=None) -> dict:
    """Save a release track. `previous` names the branch that keeps the last Default release, empty turns it off."""
    try:
        name = safe_text(name.strip(), limit=60)
    except ValueError:
        raise RolloutError("Enter a track name of up to 60 characters.") from None
    branch = branch.strip()
    if bool(steam) != bool(branch) or branch and not valid_branch(branch):
        raise RolloutError("Select a Steam destination and enter its branch, such as default or testing.")
    if branch.lower() in {"public", "default"}:
        branch = "default"
    policy = {}
    if version_branch or stable_line:
        if branch != "default":
            raise RolloutError("Configure version branches on the Default Steam track only.")
        try:
            policy = version_policy(version_branch, stable_line)
        except ValueError as exc:
            raise RolloutError(str(exc)) from None
    if not (steam or itch) or len(itch) > MAX_ITCH_CHANNELS or len(set(itch)) != len(itch):
        raise RolloutError(f"Choose a Steam destination or up to {MAX_ITCH_CHANNELS} distinct itch.io channels.")
    with (manager.store.transaction() if db is None else nullcontext(db)) as db:
        group = _require(db, "publishing_groups", group_id, "project")
        track = None
        if track_id:
            track = _require(db, "publishing_tracks", track_id, "track")
            if track["group"] != group_id or digest(track) != expected:
                raise RolloutError("This track changed. Reopen its settings and try again.")
        edition = edition or (track or {}).get("edition", "full")
        if edition not in EDITIONS:
            raise RolloutError("Choose Full game or Demo for this track.")
        if branch == "default":
            chosen = previous_branch(track or {"branch": branch}) if previous is None else previous.strip()
            try:
                policy.update(previous_policy(chosen))
            except ValueError as exc:
                raise RolloutError(str(exc)) from None
            if owns_version_branch(policy, chosen):
                raise RolloutError("Use separate Steam branches for the previous release and version lines.")
        elif previous:
            raise RolloutError("Keep the previous release on the Default Steam track only.")
        kept = previous_branch({"branch": branch, **policy}).lower()
        members = ([steam] if steam else []) + sorted(itch)
        destinations = [_require(db, "projects", member, "destination") for member in members]
        if any(item.get("archived") for item in destinations):
            raise RolloutError("Restore the archived destination in Projects before linking it to a track.")
        if group.get("git_source") and not all(destination_matches_group(item, group) for item in destinations):
            raise RolloutError("Choose destinations with this Git project’s completed build source.")
        if any(not destination_matches_repository(item, group.get("github_repository", "")) for item in destinations):
            raise RolloutError("Choose destinations that use this project’s GitHub repository or a completed build source.")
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
            if steam and other["steam"] == steam and (owns_version_branch(policy, other["branch"])
                                                      or owns_version_branch(other, branch)):
                raise RolloutError("Use a separate Steam branch for Testing and version branches.")
            if steam and other["steam"] == steam and (kept and other["branch"].lower() == kept
                                                      or previous_branch(other).lower() == branch.lower()):
                raise RolloutError("That Steam branch keeps the previous release. Choose another branch for this track.")
            if steam and other["steam"] == steam and other.get("edition", "full") != edition:
                raise RolloutError("Use a separate Steam AppID for the demo.")
            for key in set(other["destinations"]) - set(members):
                item = manager.store.get(db, "projects", key)
                if (item["provider"], item["target"]) in targets:
                    raise RolloutError("This storefront target already has a linked destination. Use that destination in the track.")
        updated = {"id": track_id or manager.store.new_id(), "group": group_id, "name": name,
                   "destinations": members, "steam": steam, "branch": branch, **policy}
        if edition != "full":
            updated["edition"] = edition
        if track and {key: value for key, value in track.items() if key != "revision"} == updated:
            return track
        updated["revision"] = manager.store.new_id()
        return manager.store.put(db, "publishing_tracks", updated)


def link_github_destination(manager: Publishing, group_id: str, service: str, track_name: str, branch: str, *,
                            existing: str = "", storefront_target: str = "", depot: str = "", username: str = "",
                            asset: str = "", prerelease: bool = False, extra_depots: str = "",
                            depot_assets: str = "", hidden: bool = False, unwrap: bool = False,
                            github_storage: str | None = None, track_id: str = "", expected: str = "",
                            edition: str = "", db=None) -> dict:
    service = provider(service)
    with (manager.store.transaction() if db is None else nullcontext(db)) as db:
        group = _require(db, "publishing_groups", group_id, "project")
        repository = group.get("github_repository")
        if not repository:
            raise RolloutError("Link a GitHub repository to this project first.")
        if track_id:
            track = _require(db, "publishing_tracks", track_id, "track")
            if track["group"] != group_id or digest(track) != expected:
                raise RolloutError("The release track changed. Review its current name and destinations before saving again.")
            track_name = track["name"]
        else:
            tracks = manager.store.records(db, "publishing_tracks")
            track = next((item for item in tracks if item["group"] == group_id
                          and item["name"].casefold() == track_name.strip().casefold()), {})
        if track and edition and edition != track.get("edition", "full"):
            raise RolloutError("Choose the existing track’s edition or enter a new track name.")
        if existing:
            destination = _require(db, "projects", existing, "destination")
            if destination["provider"] != service or not destination_matches_repository(destination, repository):
                raise RolloutError("Select a saved destination using this project’s GitHub repository or a completed build source.")
        else:
            storefront_target = target(storefront_target, service)
            duplicate = db.execute("""
                SELECT 1 FROM records WHERE kind='projects' AND json_extract(document,'$.provider')=?
                AND json_extract(document,'$.target')=? LIMIT 1
                """, (service, storefront_target)).fetchone()
            if duplicate:
                raise RolloutError("This storefront target already has a saved destination. Link that destination or check its source.")
            label = storefront_target.partition(":")[2] if service == "butler" else "Steam"
            destination = manager.save_project(manager.store.new_id(), "", service, storefront_target, depot=depot,
                                               username=username, github_repository=repository, github_asset=asset,
                                               github_private=group["github_private"], github_prerelease=prerelease,
                                               github_unwrap=unwrap, github_storage=github_storage,
                                               extra_depots=extra_depots, github_depot_assets=depot_assets, hidden=hidden,
                                               title=f"{group['title']} · {label[:55]}", create_only=True, db=db)
        key = destination["id"]
        steam, saved_branch = track.get("steam", ""), track.get("branch", "")
        itch = [item for item in track.get("destinations", ()) if item != steam]
        if service == "steamcmd":
            branch = branch.strip()
            if branch.lower() in {"public", "default"}:
                branch = "default"
            if steam and (steam != key or saved_branch.casefold() != branch.casefold()):
                raise RolloutError("This track already has a Steam app and branch. Use a different track or edit its Steam settings.")
            if steam:
                branch = saved_branch
            steam, saved_branch = key, branch
        elif key not in itch:
            itch.append(key)
        return save_track(manager, group_id, track_name, steam, saved_branch, itch,
                          version_branch=track.get("version_branch", ""), stable_line=track.get("stable_line", ""),
                          track_id=track.get("id", ""), expected=digest(track) if track else "", edition=edition, db=db)


def link_github_itch_channels(manager: Publishing, group_id: str, track_name: str, game: str, channels: list[str], **options) -> dict:
    if not 1 <= len(channels) <= MAX_ITCH_CHANNELS or len(set(channels)) != len(channels):
        raise RolloutError(f"Enter up to {MAX_ITCH_CHANNELS} distinct itch.io channels, separated by commas.")
    if len(channels) > 1 and options.get("asset"):
        raise RolloutError("Clear the archive filename when adding several channels. Choose the archive for each channel from the release picker.")
    with manager.store.transaction() as db:
        for channel in channels:
            try:
                address = target(f"{game}:{channel}", "butler")
            except ValueError:
                raise RolloutError("Use lowercase channel names such as web-testing or windows-testing.") from None
            track = link_github_destination(manager, group_id, "butler", track_name, "", storefront_target=address, db=db, **options)
            options.update(track_id=track["id"], expected=digest(track))
        return track


def remove_track(manager: Publishing, track_id: str, expected: str) -> str:
    with manager.store.transaction() as db:
        track = _require(db, "publishing_tracks", track_id, "track")
        if digest(track) != expected:
            raise RolloutError("This track changed. Reopen its settings and try again.")
        db.execute("DELETE FROM records WHERE kind='publishing_tracks' AND id=?", (track_id,))
        return track["group"]


def rollout_source(destination: dict) -> str:
    """Return the source a track can prepare using the destination's saved settings."""
    archive = "github_depot_assets" if destination.get("extra_depots") else "github_asset"
    if destination.get(archive):
        return "github"
    if not (destination.get("github_attest") or destination.get("extra_depots")) and (
            destination.get("archive_root") or destination.get("build_root") or destination["repository"]):
        return "completed"
    return ""


def rollout_sources(projects: list[dict], repository: str = "", *, choose_archives: bool = False) -> dict[str, str]:
    if any(not destination_matches_repository(item, repository) for item in projects):
        raise RolloutError("A destination uses a different GitHub repository. Check its saved source or edit the track.")
    modes = {item["id"]: rollout_source(item) for item in projects}
    if choose_archives:
        modes.update((item["id"], "github") for item in projects if not modes[item["id"]] and item.get("github_repository"))
    if "" in modes.values():
        raise RolloutError("Set a release archive or completed build source for every destination in this track.")
    repositories = {item.get("github_repository", "").lower() for item in projects if modes[item["id"]] == "github"}
    if len(repositories) > 1:
        raise RolloutError("Use the same GitHub repository across this track’s GitHub destinations.")
    return modes


def _available(projects: list[dict], tools: frozenset[str]) -> None:
    if any(item["provider"] not in tools for item in projects):
        raise RolloutError("Install the publishing tools for every destination in this track.")


def _track_sources(db, track: dict, tools: frozenset[str], *, choose_archives: bool = False) -> tuple[dict, list[dict], dict]:
    group = _require(db, "publishing_groups", track["group"], "project")
    projects = [_require(db, "projects", key, "destination") for key in track["destinations"]]
    if any(item["provider"] != ("steamcmd" if item["id"] == track["steam"] else "butler") for item in projects):
        raise RolloutError("A destination changed storefront. Update the track to match.")
    if len({item["target"] for item in projects}) != len(projects):
        raise RolloutError("Each storefront target can appear only once in a track.")
    _available(projects, tools)
    return group, projects, rollout_sources(projects, group.get("github_repository", ""), choose_archives=choose_archives)


def _source_revisions(projects: list[dict]) -> dict:
    try:
        return {item["id"]: project_revision(item) for item in projects}
    except (OSError, ValueError):
        raise RolloutError("A destination’s build configuration could not be read. Check its saved source and try again.") from None


def track_release_context(manager: Publishing, track_id: str, tools: frozenset[str]) -> dict:
    """Snapshot the active destinations before fetching release metadata."""
    with manager.store.transaction() as db:
        track = _require(db, "publishing_tracks", track_id, "release track")
        group, projects, modes = _track_sources(db, track, tools, choose_archives=True)
        github = [item for item in projects if modes[item["id"]] == "github"]
        revisions = _source_revisions(projects)
        return {"track": track, "group": group, "github": github, "completed": len(projects) - len(github),
                "revisions": revisions, "source_revision": digest(revisions)}


def _rollout_id(track: dict, revisions: dict, version: str, selected: dict | None = None) -> str:
    key = [track, revisions, version]
    if selected:
        key.append(selected)
    return digest(key)[:40]


def find_track_rollouts(manager: Publishing, context: dict, tags: list[str]) -> dict[str, str]:
    """Find the latest rollout for each listed tag with the current settings."""
    if not tags:
        return {}
    with manager.store.transaction() as db:
        return _find_track_rollouts(db, context["track"], context["revisions"], tags)


def _find_track_rollouts(db, track: dict, revisions: dict, tags: list[str]) -> dict[str, str]:
    ids = {_rollout_id(track, revisions, tag): tag for tag in tags}
    placeholders = ",".join("?" for _ in ids)
    rows = db.execute(f"""
        SELECT id, json_extract(document, '$.version') FROM records
        WHERE kind='rollouts' AND (id IN ({placeholders}) OR (
            json_extract(document, '$.picker_revision')=? AND json_extract(document, '$.version') IN ({placeholders})))
        ORDER BY rowid DESC
        """, (*ids, digest([track, revisions]), *ids.values()))
    matches = {}
    for key, tag in rows:
        matches.setdefault(tag, key)
    return matches


def rollout_archive_fields(project: dict) -> dict[str, tuple[str, str]]:
    """Map release picker field names to depot IDs and saved patterns."""
    field = "archive." + project["id"]
    if project.get("extra_depots"):
        patterns = project.get("github_depot_assets", {})
        return {field + "." + depot: (depot, patterns.get(depot, "")) for depot in steam_depots(project)}
    return {field: ("", project.get("github_asset", ""))}


def _rollout_archive_choices(projects: list[dict], modes: dict, version: str, selected: dict[str, str]) -> dict:
    sources = {}
    if not selected and all(rollout_source(item) for item in projects):
        return sources
    unmatched = set(selected)
    for project in projects:
        if modes[project["id"]] != "github":
            continue
        fields = rollout_archive_fields(project)
        if rollout_source(project) and not unmatched.intersection(fields):
            continue
        archives = {}
        for field, (depot, _) in fields.items():
            pin, separator, name = selected.get(field, "").partition("|")
            try:
                if not separator or not re.fullmatch(r"[0-9a-f]{64}", pin):
                    raise ValueError("Missing archive pin")
                archives[depot] = {"asset": release_asset_name(name), "archive_pin": pin}
            except ValueError:
                raise RolloutError("Choose a GitHub archive for every unmapped channel or depot.") from None
        unmatched.difference_update(fields)
        source = {"repository": project["github_repository"], "tag": version}
        if project.get("extra_depots"):
            if len({item["asset"] for item in archives.values()}) != len(archives):
                raise RolloutError("Choose a different GitHub archive for each Steam depot.")
            source.update(kind="github-depots", depots=archives)
        else:
            source.update(archives[""], kind="github")
        sources[project["id"]] = source
    if unmatched:
        raise RolloutError("A build source changed. Browse the GitHub release again.")
    return sources


def _queue_member(manager, db, project: dict, revision: str, version: str, mode: str, source: dict | None = None) -> dict:
    try:
        if source:
            return _queue_preparation(manager, db, project["id"], revision, source)
        return queue_rollout_preparation(manager, db, project, revision, version if mode == "github" else "")
    except ValueError:
        raise RolloutError("A destination already has a different preparation running. Wait for it to finish and try again.") from None


def _verify_remembered_archives(manager: Publishing, context: dict, version: str, archives: dict[str, str]) -> None:
    """Recheck provider metadata before changing reusable destination settings."""
    github = context["github"]
    if not github or not archives:
        raise RolloutError("Choose archives from the release picker before saving mappings.")
    try:
        private = bool(context["group"].get("github_private") or any(item.get("github_private") for item in github))
        repository = github[0]["github_repository"]
        release = next(published_release_archives(manager.home, repository, private=private, tag=validate_release_tag(version)), None)
    except (ReleaseImportError, ValueError) as exc:
        message = str(exc) if isinstance(exc, ReleaseImportError) else "Enter the exact GitHub release tag."
        raise RolloutError(message) from None
    if not release:
        raise RolloutError("This GitHub release is unavailable. Browse releases again before saving mappings.")
    for project in github:
        for field in rollout_archive_fields(project):
            if field not in archives:
                continue
            pin, _, filename = archives[field].partition("|")
            source = release[2].get(filename)
            if not source or pin != digest({**source, "repository": project["github_repository"]}):
                raise RolloutError("A selected archive changed on GitHub. Review the current archives before saving mappings.")


def start_rollout(manager: Publishing, track_id: str, expected: str, version: str, tools: frozenset[str], *,
                  source_revision: str | None = None, archives: dict[str, str] | None = None,
                  remember: bool = False, workspace: str = "", version_branch: str | None = None, db=None) -> dict:
    """Queue one track. A shared release decides which of its stages carries the version branch."""
    try:
        version = safe_text(version.strip(), limit=160)
    except ValueError:
        raise RolloutError("Enter the exact release tag or completed build version.") from None
    if remember:
        if db is not None:
            raise RolloutError("Review remembered archive mappings before starting a release transaction.")
        context = track_release_context(manager, track_id, tools)
        if digest(context["track"]) != expected or context["source_revision"] != source_revision:
            raise RolloutError("A build source changed. Check the release archives again before saving mappings.")
        _verify_remembered_archives(manager, context, version, archives or {})
    with (manager.store.transaction() if db is None else nullcontext(db)) as db:
        track = _require(db, "publishing_tracks", track_id, "track")
        if digest(track) != expected:
            raise RolloutError("This track changed. Reopen the project and try again.")
        try:
            rollback = version_target(track, version) if version_branch is None else version_branch
        except ValueError as exc:
            raise RolloutError(str(exc)) from None
        group, projects, modes = _track_sources(db, track, tools, choose_archives=source_revision is not None)
        if "github" in modes.values():
            try:
                validate_release_tag(version)
            except ValueError:
                raise RolloutError("Enter the exact GitHub release tag, such as v1.2.3.") from None
        revisions = _source_revisions(projects)
        if source_revision is not None and source_revision != digest(revisions):
            raise RolloutError("A build source changed. Check the release archives again before preparing this rollout.")
        selected = _rollout_archive_choices(projects, modes, version, archives or {})
        if remember:
            if not selected:
                raise RolloutError("Choose archives from the release picker before saving mappings.")
            for index, project in enumerate(projects):
                if source := selected.get(project["id"]):
                    try:
                        updated = remember_archive_selection(project, source, "versioned", keep_matching=True)
                    except ReleaseImportError as exc:
                        raise RolloutError(str(exc)) from None
                    if updated != project:
                        if project["provider"] == "steamcmd" and db.execute("""
                            SELECT 1 FROM records WHERE kind='publishing_tracks' AND id!=?
                            AND json_extract(document, '$.steam')=? LIMIT 1
                            """, (track_id, project["id"])).fetchone():
                            raise RolloutError("This Steam app is shared across tracks. Save its new depot mappings in Destination settings or the repository publishing plan.")
                        projects[index] = manager.store.put(db, "projects", updated)
            revisions = _source_revisions(projects)
        # Two submissions of the same track and version reuse its review.
        rollout_id = _rollout_id(track, revisions, version, selected)
        if workspace:
            rollout_id = digest([rollout_id, workspace])[:40]
        if previous := _find(db, "rollouts", rollout_id):
            return previous
        members = []
        for project in projects:
            key = project["id"]
            request = _queue_member(manager, db, project, revisions[key], version, modes[key], selected.get(key))
            members.append({"project": key, "provider": project["provider"], "target": project["target"],
                            "revision": revisions[key], "mode": modes[key], "preparation": request["id"]})
            if project["provider"] == "steamcmd":
                members[-1]["depots"] = steam_depots(project)
            if key in selected:
                members[-1]["selected_source"] = selected[key]
        rollout = {"id": rollout_id, "track": track, "group_title": group["title"],
                   "version": version, "members": members, "created": now()}
        if rollback:
            rollout["version_branch"] = rollback
        if track["steam"] and (kept := previous_branch(track)):
            rollout["previous_branch"] = kept
        if selected:
            if not workspace:
                rollout["picker_revision"] = digest([track, revisions])
        if workspace:
            rollout["workspace"] = workspace
        return manager.store.put(db, "rollouts", rollout)


def _member_state(manager, db, member: dict, version: str) -> dict:
    project = manager.store.get(db, "projects", member["project"])
    request = _find(db, "preparations", member["preparation"])
    artifact_id = request.get("artifact") if request else ""
    # Upload validation only inspects the manifest when Butler has a single zipped entry.
    web = member["provider"] == "butler" and itch_browser_channel(member["target"])
    row = db.execute("""
        SELECT json_set(json_remove(document, '$.entries', '$.bundled_text'), '$.entries',
             json(CASE WHEN json_array_length(document, '$.entries') = 1
                  THEN json_extract(document, '$.entries') ELSE '[]' END)),
             CASE WHEN ? THEN EXISTS (SELECT 1 FROM json_each(document, '$.entries')
                  WHERE json_extract(value, '$.path')='index.html') END
        FROM records WHERE kind='artifacts' AND id=?
        """, (web, artifact_id)).fetchone() if artifact_id else None
    artifact = json.loads(row[0]) if row else None
    try:
        revised = project_revision(project) != member["revision"]
    except (OSError, ValueError):
        revised = True
    same_build = bool(artifact and artifact["build_id"] == version and artifact["project_revision"] == member["revision"])
    run = _find(db, "runs", member["run"]) if member.get("run") else None
    if same_build and not revised and (not run or run["state"] not in ACTIVE | SUCCESS | UNCERTAIN):
        reservation = manager.store.upload_reservations(db, [artifact], {project["id"]: project}).get(artifact_id)
        if reservation:
            run = {**manager.store.get(db, "runs", reservation["id"]), "build_id": reservation["build_id"] or ""}
    return {"member": member, "project": project, "request": request, "artifact": artifact, "run": run,
            "revised": revised, "same_build": same_build, "web_entry": row[1] if row else None}


def _details(manager, db, rollout_id: str) -> dict:
    rollout = _require(db, "rollouts", rollout_id, "rollout")
    track = rollout["track"]
    current = _find(db, "publishing_tracks", track["id"])
    members = [_member_state(manager, db, member, rollout["version"]) for member in rollout["members"]]
    workspace = _find(db, "publishing_workspaces", rollout["workspace"]) if rollout.get("workspace") else None
    if workspace and workspace.get("repeat"):
        # Reuse Steam's immutable BuildID. Butler must push the reviewed version
        # again to move the channel back, even if its previous upload succeeded.
        for item in members:
            run = item["run"]
            if (item["project"]["provider"] == "butler" and run and run["state"] in SUCCESS
                    and not item["member"].get("run") and run["created"] < workspace["created"]):
                item["replace_run"] = run["id"]
                item["run"] = None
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
        if retained_archives(artifact):
            restore = db.execute("""
                SELECT json_extract(document,'$.state'), json_extract(document,'$.message')
                FROM records WHERE kind='preparations' AND json_extract(document,'$.restore_archive')=?
                ORDER BY rowid DESC LIMIT 1
                """, (artifact["id"],)).fetchone()
            if restore:
                item["restore"] = {"state": restore[0], "message": restore[1]}
        if run and run["state"] in ACTIVE | SUCCESS:
            if project["provider"] == "steamcmd" and run["state"] in ACTIVE and run.get("build_id") != rollout["version"]:
                item["block"] = BUSY_UPLOAD
            elif project["provider"] == "butler" and run["project_config"].get("hidden", False) != project.get("hidden", False):
                item["block"] = "The existing upload used different channel visibility settings. Check this channel on itch.io."
        elif unresolved := manager.unresolved_upload_id(db, project):
            item["block"] = "Check how the earlier upload to this destination ended first."
            item["unresolved_upload"] = unresolved
        elif db.execute("""
            SELECT 1 FROM records WHERE kind='runs'
            AND json_extract(document,'$.operation')='upload'
            AND json_extract(document,'$.state') IN ('queued','running')
            AND coalesce(json_extract(document,'$.job'),'')=''
            AND json_extract(document,'$.project_config.provider')=?
            AND json_extract(document,'$.project_config.target')=? LIMIT 1
            """, (project["provider"], project["target"])).fetchone():
            item["block"] = BUSY_UPLOAD
        if item["block"]:
            continue
        if artifact.get("archive_needs_restore"):
            item["block"] = "Restore the stored archive before uploading."
            continue
        try:
            manager._valid_artifact(db, artifact)
        except ValueError as exc:
            # These messages are fixed text, so the page can name the exact problem.
            item["block"] = str(exc).rstrip(".") + "."
            item["invalid"] = True
    active = any((item["request"] or {}).get("state") in ACTIVE or
                 (item["run"] or {}).get("state") in ACTIVE or
                 (item["run"] or {}).get("itch_check", {}).get("state") in ACTIVE or
                 item.get("restore", {}).get("state") in ACTIVE or
                 item["block"] == BUSY_UPLOAD for item in members)
    version_release = _find(db, "releases", rollout["version_release"]) if rollout.get("version_release") else None
    steam_release = _find(db, "releases", rollout["release"]) if rollout.get("release") else None
    details = {"rollout": rollout, "members": members, "changed": current != track or any(item["revised"] for item in members),
               "commit_mismatch": len(commits) > 1, "active": active, "release": steam_release, "version_release": version_release}
    if rollout.get("previous_branch") and not rollout.get("previous"):
        app = next(item["target"] for item in rollout["members"] if item["project"] == track["steam"])
        current = PlaytestBuilds(db).branches.get((app, "default"))
        if steam_release:
            # The branch follows the latest Default release, so an older one no longer sets it.
            details["default_moved"] = bool(current and current.receipt != steam_release["build_id"])
            replaced = rollout.get("replaced_build")
            current = RecordedBuild(replaced["run"], replaced["build_id"], replaced["version"]) if replaced else None
        details["on_default"] = current
    # A branch switch follows the upload, so the page keeps watching until Steam has answered.
    details["switching"] = bool(rollout.get("switches")) and steam_ready(details)
    details["active"] = active or details["switching"]
    return details


def rollout_details(manager: Publishing, rollout_id: str, *, db=None) -> dict:
    with (manager.store.transaction() if db is None else nullcontext(db)) as db:
        return _details(manager, db, rollout_id)


def next_release_tracks(manager: Publishing, details: dict, tools: frozenset[str]) -> list[dict]:
    """Find sibling tracks that can check or resume the same GitHub tag."""
    rollout = details["rollout"]
    track = rollout["track"]
    if details["changed"] or details["commit_mismatch"]:
        return []
    repositories = {item["project"]["github_repository"].lower() for item in details["members"]
                    if item["member"]["mode"] == "github"}
    if not repositories:
        return []
    matches = []
    with manager.store.transaction() as db:
        for candidate in manager.store.records(db, "publishing_tracks"):
            if candidate["group"] != track["group"] or candidate["id"] == track["id"]:
                continue
            edition = candidate.get("edition", "full")
            other_edition = edition != track.get("edition", "full")
            try:
                _, projects, modes = _track_sources(db, candidate, tools, choose_archives=True)
                sources = {item["github_repository"].lower() for item in projects if modes[item["id"]] == "github"}
                if sources != repositories:
                    continue
                existing = _find_track_rollouts(db, candidate, _source_revisions(projects), [rollout["version"]])
            except RolloutError:
                continue
            matches.append({"id": candidate["id"], "name": candidate["name"], "edition": edition, "other_edition": other_edition,
                            "rollout": existing.get(rollout["version"], "")})
    return sorted(matches, key=lambda item: (item["other_edition"], item["name"].casefold() != "default", item["name"].casefold()))


def review_token(details: dict) -> str:
    # A destination that stops being ready needs another look, even if the others are unchanged.
    reviewed = [[item["member"]["project"] for item in ready_uploads(details)]]
    for item in details["members"]:
        artifact, run = item["artifact"], item["run"] or {}
        reviewed.append((artifact["id"], artifact["digest"], run.get("id"), run.get("state") in ACTIVE | SUCCESS, item.get("replace_run"))
                        if item["same_build"] else None)
    return digest(reviewed)


def ready_uploads(details: dict) -> list[dict]:
    """List the destinations that can be uploaded now. Each one stands on its own."""
    if details["changed"] or details["commit_mismatch"]:
        return []
    shared = bool(details["rollout"].get("workspace"))
    ready = []
    for item in details["members"]:
        run = item["run"]
        approved = run and item["member"].get("run") == run["id"] and run["state"] in ACTIVE | SUCCESS
        if (item["same_build"] and not item["block"] and not approved and not (shared and item["web_entry"] == 0)
                and (run or {}).get("state") not in UNCERTAIN):
            ready.append(item)
    return ready


def approve_rollout(manager: Publishing, rollout_id: str, expected: str, principal: str,
                    tools: frozenset[str], *, only: set[str] | None = None, workspace: str = "", db=None) -> dict:
    """Queue the ready uploads, or only the named destinations."""
    with (manager.store.transaction() if db is None else nullcontext(db)) as db:
        details = _details(manager, db, rollout_id)
        rollout = details["rollout"]
        if rollout.get("workspace", "") != workspace:
            raise RolloutError("Start these uploads from the project’s release page.")
        ready = ready_uploads(details)
        chosen = [item for item in ready if only is None or item["member"]["project"] in only]
        if review_token(details) != expected or not chosen or only is not None and len(chosen) != len(only):
            raise RolloutError("The files or destinations changed since you opened this page. Check them and try again.")
        _available([item["project"] for item in chosen], tools)
        for item in chosen:
            run = item["run"]
            if not run or run["state"] not in ACTIVE | SUCCESS:
                if previous := item.get("replace_run"):
                    # Only supersede the exact successful reservation from the
                    # review. The old run and its receipts remain in history.
                    if db.execute("DELETE FROM dispatches WHERE run=?", (previous,)).rowcount != 1:
                        raise RolloutError("The previous upload changed. Check this release and try again.")
                run = manager.queue_upload(db, item["artifact"], item["project"], principal)
            item["member"]["run"] = run["id"]
        rollout.update(approved_by=safe_text(principal, limit=80), approved_at=now())
        if any(item["member"]["project"] == rollout["track"]["steam"] for item in chosen) and api_key_saved(manager):
            wait_for_switches(rollout, switchable_branches(details), principal)
        return manager.store.put(db, "rollouts", rollout)


def can_reprepare(details: dict, item: dict) -> bool:
    return (not details["changed"] and
            (not item["same_build"] or item.get("invalid") or (item["artifact"] or {}).get("invalid_snapshot")) and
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
            request = _queue_member(manager, db, project, member["revision"], rollout["version"], member["mode"],
                                    member.get("selected_source"))
        member["preparation"] = request["id"]
        manager.store.put(db, "rollouts", rollout)


def check_rollout_channel(manager: Publishing, rollout_id: str, destination: str, tools: frozenset[str]) -> None:
    with manager.store.transaction() as db:
        rollout = _require(db, "rollouts", rollout_id, "rollout")
        member = next((item for item in rollout["members"] if item["project"] == destination), None)
        if member is None or member["provider"] != "butler" or not member.get("run"):
            raise RolloutError("Choose an itch.io upload from this rollout.")
        if "butler" not in tools:
            raise RolloutError("Install Butler to check this itch.io channel.")
        run = _require(db, "runs", member["run"], "upload")
        if not status_build_id(run):
            raise RolloutError("This upload needs a recorded itch.io BuildID before it can be checked.")
        queue_check(manager, run["id"], db=db)


def restore_rollout_archive(manager: Publishing, rollout_id: str, artifact_id: str) -> None:
    with manager.store.transaction() as db:
        details = _details(manager, db, rollout_id)
        artifact = next((item["artifact"] for item in details["members"] if item["same_build"]
                         and item["artifact"]["id"] == artifact_id), None)
        if details["changed"] or not artifact or not artifact.get("archive_needs_restore") or not retained_archives(artifact):
            raise RolloutError("Choose a retained archive that needs restoration on the current rollout.")
        queue_archive_restore(manager, artifact_id, db=db)


def allow_rollout_itch_retry(manager: Publishing, rollout_id: str, run_id: str, observed_at: str, principal: str) -> None:
    with manager.store.transaction() as db:
        details = _details(manager, db, rollout_id)
        if details["changed"] or not any(item["member"]["provider"] == "butler"
                and (item["run"] or {}).get("id") == run_id == item["member"].get("run") for item in details["members"]):
            raise RolloutError("Choose a failed itch.io upload on the current rollout.")
        try:
            allow_retry_from_panel(manager, run_id, observed_at, principal, db=db)
        except PublishingBusy:
            raise RolloutError("Wait for the current Butler operation to finish before allowing a retry.") from None
        except ValueError as exc:
            raise RolloutError(str(exc)) from None


def _upload_finished(item: dict) -> bool:
    """A later upload may have replaced this one. That does not undo it."""
    run = item["run"]
    if not run or run["id"] != item["member"].get("run") or run["state"] not in SUCCESS:
        return False
    if item["member"]["provider"] == "butler":
        return rollout_channel_status(run) in {"current", "unverified", "different-build"}
    try:
        target(run.get("receipt"), "steamcmd")
    except ValueError:
        return False
    return True


def steam_member(details: dict) -> dict | None:
    steam = details["rollout"]["track"]["steam"]
    return next((item for item in details["members"] if steam and item["member"]["project"] == steam), None)


def steam_ready(details: dict) -> bool:
    """Steam branches only wait for the Steam upload, whatever the itch.io channels are doing."""
    steam = steam_member(details)
    return bool(steam and not details["changed"] and not details["commit_mismatch"] and _upload_finished(steam))


def rollout_complete(details: dict) -> bool:
    return (not details["active"] and not details["changed"] and not details["commit_mismatch"]
            and all(_upload_finished(item) for item in details["members"])
            and (not details["rollout"]["track"]["steam"] or bool(details["release"]))
            and (not details["rollout"].get("version_branch") or bool(details["version_release"])))


def replaced_uploads(details: list[dict]) -> list[str]:
    """Name the destinations that now have a different build than the one this rollout put there."""
    return [item["member"]["target"] for rollout in details for item in rollout["members"] if _upload_finished(item) and (
        item.get("superseded") or
        item["member"]["provider"] == "butler" and rollout_channel_status(item["run"]) == "different-build")]


def pending_previous_branch(details: dict) -> str:
    """Name the branch that can still keep the build this release replaces on Default."""
    rollout = details["rollout"]
    if not rollout.get("previous_branch") or rollout.get("previous") or details.get("default_moved"):
        return ""
    steam = steam_member(details)
    current = details.get("on_default")
    # Repeating the release that is already on Default replaces nothing.
    if current and steam["run"] and current.receipt == steam["run"].get("receipt"):
        return ""
    return rollout["previous_branch"]


def pending_steam_branches(details: dict) -> list[str]:
    """Branches that can still be set live with this build, in any order."""
    rollout = details["rollout"]
    version = "" if details["version_release"] else rollout.get("version_branch", "")
    branch = "" if details["release"] else rollout["track"]["branch"]
    return [name for name in (version, branch) if name] if branch == "default" else [name for name in (branch, version) if name]


def switchable_branches(details: dict) -> list[str]:
    """Branches the panel can set live with the saved API key. Steam keeps Default for the operator."""
    previous = pending_previous_branch(details)
    return [*([previous] if previous else []), *(name for name in pending_steam_branches(details) if name != "default")]


def wait_for_switches(rollout: dict, branches: list[str], principal: str) -> None:
    for branch in branches:
        settle_switch(rollout, branch)
        rollout.setdefault("switches", {})[branch] = {"by": safe_text(principal, limit=80), "at": now()}


def settle_switch(rollout: dict, branch: str, error: str = "") -> None:
    """Stop waiting for a branch, and keep the reason when Steam did not take it."""
    for field in ("switches", "switch_errors"):
        rollout.get(field, {}).pop(branch, None)
        if not rollout.get(field):
            rollout.pop(field, None)
    if error:
        rollout.setdefault("switch_errors", {})[branch] = error


def confirm_previous(manager: Publishing, rollout_id: str, build_id: str, principal: str, *, checked: bool = False,
                     workspace: str = "", db=None) -> dict:
    """Record which build the previous-release branch keeps. An empty BuildID records that Default had none."""
    with (manager.store.transaction() if db is None else nullcontext(db)) as db:
        details = _details(manager, db, rollout_id)
        rollout = details["rollout"]
        if rollout.get("workspace", "") != workspace:
            raise RolloutError("Record the previous release from the project’s release page.")
        if saved := rollout.get("previous"):
            if saved["build_id"] != build_id:
                raise RolloutError("This release already recorded a different build on its previous-release branch.")
            return saved
        branch = pending_previous_branch(details)
        if not branch:
            raise RolloutError("This release has no previous-release branch left to record.")
        if not steam_ready(details):
            raise RolloutError("Finish the Steam upload before recording the previous release.")
        if build_id:
            try:
                target(build_id, "steamcmd")
            except ValueError:
                raise RolloutError("Enter the numeric BuildID shown in Steamworks.") from None
            steam = steam_member(details)
            if steam["run"]["receipt"] == build_id:
                raise RolloutError(f"{branch} must keep the build from before this release, not the new BuildID {build_id}.")
        known = details.get("on_default")
        rollout["previous"] = {"branch": branch, "build_id": build_id, "at": now(), "by": safe_text(principal, limit=80),
                               **({"version": known.version} if known and known.version and known.receipt == build_id else {}),
                               **({"verified_with": "steamworks-api"} if checked else {})}
        settle_switch(rollout, branch)
        manager.store.put(db, "rollouts", rollout)
        return rollout["previous"]


def confirm_steam(manager: Publishing, rollout_id: str, build_id: str, principal: str, *, checked: bool = False,
                  workspace: str = "", version_branch: str = "", db=None) -> dict:
    with (manager.store.transaction() if db is None else nullcontext(db)) as db:
        details = _details(manager, db, rollout_id)
        rollout = details["rollout"]
        if rollout.get("workspace", "") != workspace:
            raise RolloutError("Record the Steam switch from the project’s shared release review.")
        track = rollout["track"]
        field = "version_release" if version_branch else "release"
        if version_branch and version_branch != rollout.get("version_branch"):
            raise RolloutError("The version branch does not match this release.")
        if details[field]:
            if details[field]["build_id"] != build_id:
                raise RolloutError("Enter the exact BuildID shown for this rollout.")
            return details[field]
        steam = steam_member(details)
        run = steam["run"] if steam else None
        if not steam_ready(details):
            raise RolloutError("Finish the Steam upload before recording the switch.")
        if not run or run.get("receipt") != build_id:
            raise RolloutError("Check the live branch in Steamworks and enter the exact BuildID uploaded for this rollout.")
        if not version_branch and rollout.get("previous_branch") and (before := details.get("on_default")):
            # Keep this for the previous-release branch, which can be set after Default.
            rollout["replaced_build"] = {"run": before.run, "build_id": before.receipt, "version": before.version}
        release = manager.steamworks_handoff(db, run, version_branch or track["branch"], project=steam["project"])
        release.update(state="operator-confirmed", confirmed_at=now(), confirmed_by=safe_text(principal, limit=80))
        if checked:
            release["verified_with"] = "steamworks-api"
        manager.store.put(db, "releases", release)
        rollout[field] = release["id"]
        settle_switch(rollout, version_branch or track["branch"])
        manager.store.put(db, "rollouts", rollout)
        return release


def steam_upload_context(manager: Publishing) -> tuple[dict, dict]:
    """Return the newest rollout that uses each upload and the beta branch configured for each Steam destination."""
    with manager.store.transaction() as db:
        rows = db.execute("""
            SELECT json_extract(member.value, '$.run'), rollout.id, json_extract(rollout.document, '$.track.group'),
                   json_extract(rollout.document, '$.workspace')
            FROM records AS rollout, json_each(rollout.document, '$.members') AS member
            WHERE rollout.kind='rollouts' AND json_extract(member.value, '$.run') IS NOT NULL
            ORDER BY json_extract(rollout.document, '$.created'), rollout.rowid
            """).fetchall()
        branches = {track["steam"]: track["branch"] for track in manager.store.records(db, "publishing_tracks")
                    if track["steam"] and track["branch"] != "default"}
    return {run: {"id": key, "group": group, "workspace": workspace or ""} for run, key, group, workspace in rows}, branches


def project_organization(manager: Publishing) -> tuple[list, list, list, dict]:
    with manager.store.transaction() as db:
        groups = manager.store.records(db, "publishing_groups")
        tracks = manager.store.records(db, "publishing_tracks")
        columns = """
            SELECT id, json_extract(document, '$.track.id'), json_extract(document, '$.version'),
                   json_extract(document, '$.group_title'), json_extract(document, '$.track.name')
            FROM records WHERE kind='rollouts'
        """

        def summaries(rows):
            return [{"id": key, "track": track, "version": version, "project": title, "name": name}
                    for key, track, version, title, name in rows]

        order = " ORDER BY json_extract(document, '$.created') DESC, rowid DESC"
        recent = summaries(db.execute(columns + order + " LIMIT 30"))
        # Keep a link for quieter tracks whose last rollout fell out of the global history.
        latest = summaries(db.execute(columns + """
            AND rowid IN (
                SELECT rowid FROM (
                    SELECT rollout.rowid, row_number() OVER (
                        PARTITION BY track.id ORDER BY json_extract(rollout.document, '$.created') DESC, rollout.rowid DESC
                    ) AS rank FROM records AS rollout
                    JOIN records AS track ON track.kind='publishing_tracks'
                        AND track.id=json_extract(rollout.document, '$.track.id')
                    WHERE rollout.kind='rollouts'
                ) WHERE rank=1
            )
            """))
        return groups, tracks, recent, {item["track"]: item for item in latest}
