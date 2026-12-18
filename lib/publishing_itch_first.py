"""Add an itch.io stage ahead of Steam to a project that already publishes there."""

from __future__ import annotations

from lib.publishing import Publishing, destination_revision
from lib.publishing_release_workflow import ITCH_TRACKS, STAGES, _stage
from lib.publishing_rollouts import EDITIONS, MAX_ITCH_CHANNELS, RolloutError, _require, destination_matches_group, save_track
from lib.publishing_store import digest


def _has_channels(track: dict) -> bool:
    return len(track["destinations"]) > bool(track["steam"])


def itch_first_options(group: dict, tracks: list[dict], projects: dict[str, dict], scope: str = "all") -> dict[str, dict]:
    """Find, for each edition, the itch.io channels that could be published and checked before Steam.

    `track` is the saved track that holds the channels now. Without one, the
    channels are destinations that no release uses yet and the operator picks them.
    """
    own = [track for track in tracks if track["group"] == group["id"]]
    if group.get("archived") or not any(track["steam"] and _stage(track) for track in own):
        return {}
    linked = {key for track in tracks for key in track["destinations"]}
    spare = [item for item in projects.values() if item["provider"] == "butler" and item["id"] not in linked
             and not item.get("archived") and destination_matches_group(item, group)
             and (item.get("github_repository") or group.get("git_source"))]
    options = {}
    for edition in EDITIONS:
        if scope not in ("all", edition):
            continue
        mine = [track for track in own if track.get("edition", "full") == edition]
        stages = {stage: [track for track in mine if _stage(track) == stage] for stage in STAGES}
        if stages["itch"] or any(_has_channels(track) for track in stages["testing"]):
            continue
        steam = any(track["steam"] for track in stages["live"] + stages["testing"])
        holders = [track for track in mine if _has_channels(track) and (
            _stage(track) == "live" if track["steam"] else steam)]
        if len(holders) > 1:
            continue
        if holders:
            track, channels = holders[0], [key for key in holders[0]["destinations"] if key != holders[0]["steam"]]
        else:
            track = None
            channels = [item["id"] for item in spare
                        if ("demo" in item["target"].partition(":")[2].casefold().split("-")) == (edition == "demo")]
        channels = [projects[key] for key in channels if key in projects]
        if channels:
            options[edition] = {"track": track, "channels": sorted(channels, key=lambda item: item["target"])}
    return options


def itch_first_revision(group: dict, options: dict) -> str:
    return digest([group, {edition: [item["track"], [destination_revision(project) for project in item["channels"]]]
                           for edition, item in options.items()}])


def create_itch_tracks(manager: Publishing, group_id: str, expected: str, selected: set[str], *, scope: str = "all") -> list[dict]:
    """Give the reviewed channels their own track. Existing Steam settings stay as they are."""
    with manager.store.transaction() as db:
        group = _require(db, "publishing_groups", group_id, "project")
        projects = {item["id"]: item for item in manager.store.records(db, "projects")}
        options = itch_first_options(group, manager.store.records(db, "publishing_tracks"), projects, scope)
        if not options or itch_first_revision(group, options) != expected:
            raise RolloutError("The project changed. Review its current itch.io channels before continuing.")
        created = []
        for edition, item in options.items():
            track = item["track"]
            channels = [project["id"] for project in item["channels"] if track or project["id"] in selected]
            if not channels:
                continue
            if len(channels) > MAX_ITCH_CHANNELS:
                raise RolloutError(f"Choose up to {MAX_ITCH_CHANNELS} itch.io channels for each edition.")
            existing = {}
            if track and track["steam"]:
                # A channel belongs to one track, so Default lets go of it first.
                save_track(manager, group_id, track["name"], track["steam"], track["branch"], [], track_id=track["id"],
                           expected=digest(track), version_branch=track.get("version_branch", ""),
                           stable_line=track.get("stable_line", ""), db=db)
            elif track:
                existing = {"track_id": track["id"], "expected": digest(track)}
            created.append(save_track(manager, group_id, ITCH_TRACKS[edition], "", "", channels, edition=edition, db=db, **existing))
        if not created:
            raise RolloutError("Select at least one itch.io channel.")
        return created
