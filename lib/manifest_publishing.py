"""Check repository publishing mappings with the panel's plan parser."""

from __future__ import annotations

import json
import os
from pathlib import Path
import secrets

from lib.atomic_io import read_regular_file
from lib.manifest_assets import inspect_assets, inspect_release
from lib.publishing.branches import previous_branch, version_target
from lib.publishing.github import expand_asset_pattern, release_asset_name
from lib.publishing.plan import PLAN_MAX_BYTES, parse_plan
from lib.publishing.platforms import itch_browser_channel
from lib.publishing.project_import import itch_game
from lib.publishing.release_workflow import STAGES, _stage
from lib.release_management import validate_release_tag
from lib.setup_directories import check_directory_path, directory_fd
from lib.validation import validate_filesystem_path


def _assignments(entries: list[str], option: str) -> dict[str, str]:
    result = {}
    for entry in entries:
        name, _, pattern = entry.partition("=")
        if not name or not pattern or name in result:
            raise ValueError(f"Provide each --{option} once as {option.upper()}=ARCHIVE.")
        result[name] = pattern
    return result


def initialize_publishing(repository: str, *, itch: str | None, testing_itch: str | None,
                          channels: list[str], steam_app: str | None, depots: list[str],
                          testing_branch: str | None, version_branch: str | None,
                          stable_line: str | None, unwrap: bool, dry_run: bool) -> dict:
    """Create a reviewed v2 plan independently of the deployment manifest."""
    validate_filesystem_path(repository, must_exist=True)
    root = Path(repository).resolve()
    if not root.is_dir():
        raise ValueError("Manifest repository must be a directory.")
    destination = root / ".basaltwater" / "publishing.json"
    check_directory_path(str(destination.parent))
    if os.path.lexists(destination):
        raise ValueError("Existing .basaltwater/publishing.json preserved. Run basaltw manifest check to inspect it.")
    if itch is None and steam_app is None:
        raise ValueError("Supply --itch with --channel, --steam-app with --depot, or both.")
    if itch is None and (channels or testing_itch is not None) or itch is not None and not channels:
        raise ValueError("Use --itch with at least one --channel.")
    if steam_app is None and (depots or any(v is not None for v in (testing_branch, version_branch, stable_line))):
        raise ValueError("Steam options require --steam-app.")
    if steam_app is not None and not depots:
        raise ValueError("Use --steam-app with at least one --depot.")
    if stable_line is not None and (not version_branch or not stable_line):
        raise ValueError("Use --stable-line MAJOR.MINOR with --version-branch.")
    if steam_app is not None and testing_itch is not None and testing_branch is None:
        raise ValueError("Supply --testing-branch with --testing-itch to cover both storefronts in Testing.")

    builds = {}
    plan = {"version": 2, "builds": builds}
    if itch is not None:
        page = {"game": itch_game(itch), "channels": {}}
        if testing_itch is not None:
            page["testing_game"] = itch_game(testing_itch)
        for name, pattern in _assignments(channels, "channel").items():
            builds[name] = {"archive": pattern}
            page["channels"][name] = name
        plan["itch"] = page
    if steam_app is not None:
        steam = {"app": steam_app, "depots": {}}
        for key, value in (("testing_branch", testing_branch), ("version_branch", version_branch),
                           ("stable_line", stable_line)):
            if value is not None:
                steam[key] = value
        for depot, pattern in _assignments(depots, "depot").items():
            role = next((name for name, build in builds.items() if build["archive"] == pattern), None)
            if role is None:
                role = f"depot-{depot}"
                if role in builds:
                    raise ValueError(f"Channel {role} already names a different archive.")
                builds[role] = {"archive": pattern}
            steam["depots"][depot] = role
        plan["steam"] = {"full": steam}
    if unwrap:
        for build in builds.values():
            build["unwrap"] = True
    content = (json.dumps(plan, indent=2) + "\n").encode()
    parse_plan(content)
    if not dry_run:
        # Publish exclusively inside the opened directory even if another
        # process replaces the path or creates a plan during initialization.
        with directory_fd(str(destination.parent), create=True) as parent:
            temporary = ".publishing-" + secrets.token_hex(16)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=parent)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.link(temporary, destination.name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
            finally:
                os.unlink(temporary, dir_fd=parent)
            os.fsync(parent)
    guidance = ["Check the saved plan with basaltw manifest check --tag TAG --assets-dir DIR.",
                "Verify Git includes .basaltwater/publishing.json and ignores private state.",
                "Review and commit the plan on the default branch, then import it in Publishing → Project settings."]
    if testing_itch is None and testing_branch is None:
        options = " and ".join(flag for flag, enabled in (("--testing-itch", itch), ("--testing-branch", steam_app)) if enabled)
        guidance.insert(0, f"Default only. Supply {options} to add Testing.")
    elif itch is not None and testing_itch is None:
        guidance.insert(0, "Releases have separate itch.io, Steam Testing and Default steps, which you can run in any order. Supply --testing-itch to test on a restricted page instead.")
    return {"status": "preview" if dry_run else "created", "path": str(destination),
            "publishing_plan": plan, "guidance": guidance}


def _read_plan(root: Path) -> list[dict]:
    with directory_fd(str(root / ".basaltwater")) as parent:
        raw = read_regular_file("publishing.json", dir_fd=parent, max_bytes=PLAN_MAX_BYTES)
    return parse_plan(raw)


def _plan_stage(track: dict) -> str:
    return _stage({**track, "branch": (track["steam"] or {}).get("branch", "")})


def discover_plan(root: Path) -> dict:
    """Describe local configuration without exposing targets or implying host readiness."""
    check = ["basaltw", "manifest", "check", str(root), "--json"]
    try:
        tracks = _read_plan(root)
    except FileNotFoundError:
        return {"status": "absent"}
    except (ValueError, OSError):
        return {"status": "invalid", "check_argv": check}
    routes = []
    for track in tracks:
        steam = track["steam"] or {}
        providers = [key for key in ("itch", "steam") if track[key]]
        routes.append({"stage": _plan_stage(track) or "advanced", "edition": track["edition"],
                       "providers": providers, "depot_count": len(steam.get("depots", {})),
                       "channel_count": len(track["itch"]),
                       **{key: steam[key] for key in ("version_branch", "stable_line", "previous_branch") if key in steam}})
    return {"status": "configured", "tracks": routes, "check_argv": check}


def _destinations(track: dict):
    for item in track["itch"]:
        address = item["target"]
        yield address, item["archive"], item.get("unwrap"), itch_browser_channel(address), ()
    steam = track["steam"]
    if steam:
        for depot, pattern in steam["depots"].items():
            label = f"Steam App {steam['app']} · {steam['branch']} · Depot {depot}"
            yield label, pattern, steam.get("unwrap"), False, (steam["app"], depot)


def check_publishing(root: Path, tag: str | None, assets_dir: str | None,
                     guidance: list[str], issues: list[str], *, checksums: str | None, testing_only: bool,
                     release: str | None = None) -> list[dict]:
    """Expand mappings, checking both audiences against one set of archive names."""
    if release is not None:
        if any(value is not None for value in (tag, assets_dir, checksums)):
            raise ValueError("Use --release without --tag, --assets-dir or --checksums.")
        tag = release
    if testing_only and tag is None:
        raise ValueError("--testing-only requires --tag or --release.")
    if checksums is not None and assets_dir is None:
        raise ValueError("--checksums requires --assets-dir.")
    if tag is not None:
        validate_release_tag(tag)
    if assets_dir is not None:
        if tag is None:
            raise ValueError("--assets-dir requires --tag.")
        validate_filesystem_path(assets_dir)
        if Path(assets_dir).is_absolute() or ".." in Path(assets_dir).parts:
            raise ValueError("--assets-dir must be a repository-relative directory without '..'.")
    try:
        tracks = _read_plan(root)
    except FileNotFoundError:
        if tag is not None:
            raise ValueError("Add .basaltwater/publishing.json to check GitHub release assets.") from None
        return []

    rows = []
    audiences = {stage: set() for stage in STAGES}
    routes = set()
    if testing_only:
        tracks = [track for track in tracks if _plan_stage(track) == "testing"]
        if not tracks:
            raise ValueError("No Testing tracks configured.")
        guidance.append("Testing only. Run again without --testing-only before promoting to Default.")
    tested_apps = {track["steam"]["app"] for track in tracks if track["steam"] and _plan_stage(track) == "testing"}
    for track in tracks:
        steam = track["steam"] or {}
        rollback = steam.get("version_branch", "")
        if rollback:
            try:
                rollback = version_target(steam, tag) if tag else rollback
                guidance.append(f"Steam App {steam['app']} · Record the same BuildID on {rollback} " +
                                ("beside Testing." if steam["app"] in tested_apps else "beside Default."))
            except ValueError as exc:
                issues.append(str(exc))
                rollback = ""
        if kept := previous_branch(steam):
            guidance.append(f"Steam App {steam['app']} · The build that Default has now can stay on {kept}.")
        stage = _plan_stage(track)
        edition = track["edition"]
        if stage:
            if (stage, edition) in routes:
                issues.append(f"More than one {STAGES[stage]} track for the {edition} edition.")
            routes.add((stage, edition))
        else:
            guidance.append(f"{track['name']} is an advanced track outside the itch.io, Testing and Default workflow.")
        depots = set()
        for address, pattern, unwrap, browser, depot in _destinations(track):
            name = release_asset_name(expand_asset_pattern(pattern, tag)) if tag else pattern
            if depot:
                if name in depots:
                    issues.append(f"{track['name']} maps multiple Steam depots to {name}.")
                depots.add(name)
            if stage:
                audiences[stage].add((edition, depot, name, unwrap))
            rows.append({"track": track["name"], "edition": edition, "destination": address,
                         "stage": stage or "advanced", "provider": "steam" if depot else "itch",
                         **({"app": depot[0], "depot": depot[1], "branch": steam["branch"]} if depot else {}),
                         **({"version_branch": rollback} if rollback and depot else {}),
                         "browser": browser, "unwrap": unwrap, "archive": name, "status": "resolved" if tag else "pattern"})

    if audiences["testing"] and audiences["live"]:
        for edition, depot, name, unwrap in sorted(audiences["live"] - audiences["testing"], key=str):
            scope = f"Steam depot {depot[1]}" if depot else "itch.io"
            label = f"{edition} · {scope} · {name}"
            matches = [item for item in audiences["testing"] if item[:3] == (edition, depot, name)]
            if matches and (unwrap is None or any(item[3] is None for item in matches)):
                guidance.append(f"Confirm matching archive unwrapping in the panel for {label}.")
            elif not tag and not matches and any(item[:2] == (edition, depot) for item in audiences["testing"]):
                guidance.append(f"Testing and Default use different archive patterns for {label}. Check with --tag.")
            else:
                issues.append(f"Testing does not cover the Default build for {label}. Check archives and unwrapping.")
    elif audiences["live"] and not audiences["itch"]:
        guidance.append("Default only. Add a testing_game or testing_branch to rehearse releases on Testing.")

    if release is not None:
        repository = inspect_release(root, release, rows, issues)
        guidance.append(f"Checked GitHub release {repository}@{release} against the local plan.")
    elif assets_dir is not None:
        inspect_assets(root, assets_dir, checksums, rows, issues)
        guidance.append("Checked file names, sizes and archive layouts. Verify contents and storefront settings before upload.")
    else:
        guidance.append("Use --tag and --assets-dir with the built archives to verify filenames locally, or --release TAG for GitHub.")
    if any(row.get("index_truncated") for row in rows):
        guidance.append("Only the first 2 MiB of large index.html files were checked. Verify remaining references in a browser.")
    return rows
