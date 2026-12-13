"""Check repository publishing mappings offline with the panel's plan parser."""

from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import stat
import zipfile

from lib.atomic_io import read_regular_file
from lib.publishing_branches import version_target
from lib.publishing_github import MAX_ARCHIVE_BYTES, expand_asset_pattern, release_asset_name, release_zip_entries
from lib.publishing_plan import PLAN_MAX_BYTES, parse_plan
from lib.publishing_platforms import itch_browser_channel
from lib.publishing_project_import import itch_game
from lib.publishing_release_workflow import STAGES, _stage
from lib.release_management import validate_release_tag
from lib.setup_directories import check_directory_path, directory_fd
from lib.validation import validate_filesystem_path


def initialize_publishing(repository: str, *, itch: str, testing_itch: str | None,
                          channels: list[str], dry_run: bool) -> dict:
    """Create a reviewed v2 plan independently of the deployment manifest."""
    validate_filesystem_path(repository, must_exist=True)
    root = Path(repository).resolve()
    if not root.is_dir():
        raise ValueError("Manifest repository must be a directory.")
    destination = root / ".basaltwater" / "publishing.json"
    check_directory_path(str(destination.parent))
    if os.path.lexists(destination):
        raise ValueError("Existing .basaltwater/publishing.json preserved. Run basaltw manifest check to inspect it.")
    page = {"game": itch_game(itch), "channels": {}}
    if testing_itch is not None:
        page["testing_game"] = itch_game(testing_itch)
    builds = {}
    for entry in channels:
        name, _, pattern = entry.partition("=")
        if not name or not pattern or name in builds:
            raise ValueError("Provide each --channel once as CHANNEL=ARCHIVE, for example web=game-{tag}.zip.")
        builds[name] = {"archive": pattern}
        page["channels"][name] = name
    plan = {"version": 2, "builds": builds, "itch": page}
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
    if testing_itch is None:
        guidance.insert(0, "Default only. Supply --testing-itch with a separate page to add Testing.")
    return {"status": "preview" if dry_run else "created", "path": str(destination),
            "publishing_plan": plan, "guidance": guidance}


def _file_status(parent: int, name: str, *, browser: bool, unwrap: bool) -> str:
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return "missing"
    if not stat.S_ISREG(info.st_mode):
        return "not a regular file"
    if not info.st_size:
        return "empty"
    if info.st_size > MAX_ARCHIVE_BYTES:
        return "exceeds the GitHub import size limit"
    if not name.lower().endswith(".zip"):
        return "present"
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        if not os.path.samestat(info, os.fstat(fd)):
            return "file changed during inspection"
        try:
            with release_zip_entries(stream) as (_, entries, count, _):
                if not count:
                    return "ZIP contains no files"
                roots = {path.partition("/")[0] for _, path in entries}
                files = {path for item, path in entries if not item.is_dir()}
                wrapper = len(roots) == 1 and not roots.intersection(files)
                if unwrap and not wrapper:
                    return "unwrap requires a single outer directory"
                if browser:
                    index = next(iter(roots)) + "/index.html" if unwrap else "index.html"
                    if index not in files:
                        if wrapper and next(iter(roots)) + "/index.html" in files:
                            return 'index.html is nested. Set "unwrap": true or package the folder contents'
                        return "browser build needs lowercase index.html at the prepared root"
        except (zipfile.BadZipFile, NotImplementedError, ValueError) as exc:
            return f"invalid ZIP: {exc}"
    return "present"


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
                     guidance: list[str], issues: list[str]) -> list[dict]:
    """Expand mappings, checking both audiences against one set of archive names."""
    if tag is not None:
        validate_release_tag(tag)
    if assets_dir is not None:
        if tag is None:
            raise ValueError("--assets-dir requires --tag.")
        validate_filesystem_path(assets_dir)
        if Path(assets_dir).is_absolute() or ".." in Path(assets_dir).parts:
            raise ValueError("--assets-dir must be a repository-relative directory without '..'.")
    try:
        with directory_fd(str(root / ".basaltwater")) as parent:
            raw = read_regular_file("publishing.json", dir_fd=parent, max_bytes=PLAN_MAX_BYTES)
    except FileNotFoundError:
        if tag is not None:
            raise ValueError("Add .basaltwater/publishing.json to check GitHub release assets.") from None
        return []

    rows = []
    audiences = {stage: set() for stage in STAGES}
    routes = set()
    for track in parse_plan(raw):
        steam = track["steam"] or {}
        rollback = steam.get("version_branch", "")
        if rollback:
            try:
                rollback = version_target(steam, tag) if tag else rollback
                guidance.append(f"Steam App {steam['app']} · Record the same BuildID on {rollback} before Default.")
            except ValueError as exc:
                issues.append(str(exc))
                rollback = ""
        stage = _stage({**track, "branch": (track["steam"] or {}).get("branch", "")})
        edition = track["edition"]
        if stage:
            if (stage, edition) in routes:
                issues.append(f"More than one {STAGES[stage]} track for the {edition} edition.")
            routes.add((stage, edition))
        else:
            guidance.append(f"{track['name']} is an advanced track outside the Testing and Default workflow.")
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
    elif audiences["live"]:
        guidance.append("Default only. Add a testing_game or testing_branch to rehearse releases on Testing.")

    if assets_dir is not None:
        files = {}
        with directory_fd(str(root / assets_dir)) as parent:
            for row in rows:
                name = row["archive"]
                key = name, row["browser"], bool(row["unwrap"])
                if key not in files:
                    state = _file_status(parent, name, browser=key[1], unwrap=key[2])
                    files[key] = state
                    if state != "present":
                        issues.append(f"{assets_dir}/{name}: {state}")
                row["status"] = files[key]
        guidance.append("Checked file names, sizes and ZIP layouts. Verify contents and storefront settings before upload.")
    else:
        guidance.append("Use --tag and --assets-dir with the built archives to verify filenames locally.")
    return rows
