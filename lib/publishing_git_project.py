"""Connect one Git build output to testing and default storefronts atomically."""

from __future__ import annotations

from pathlib import Path
import re
from urllib.parse import urlsplit

from lib.git_credentials import normalize_git_https_origin
from lib.publishing import Publishing, target
from lib.publishing_archive import archive_directory
from lib.publishing_artifacts import checked_directory
from lib.publishing_plan import steam_build_account
from lib.publishing_project_import import itch_game
from lib.publishing_rollouts import RolloutError, save_track
from lib.publishing_store import digest, safe_text


def _source(location: str, folder: str) -> dict:
    try:
        location = safe_text(location, limit=512)
        if location.startswith("https://"):
            parsed = urlsplit(location)
            origin = normalize_git_https_origin("https://" + parsed.netloc)
            path = parsed.path.rstrip("/").removesuffix(".git")
            parts = path.split("/")[1:]
            if (len(parts) < 2 or "?" in location or "#" in location or any(
                    part in {".", ".."} or not re.fullmatch(r"[A-Za-z0-9_.-]+", part) for part in parts)):
                raise ValueError
            location = origin + path
        else:
            if not Path(location).is_absolute() or ".." in Path(location).parts:
                raise ValueError
            root = checked_directory(location)
            if not (root / ".git").exists():
                raise ValueError
            location = str(root)
    except (OSError, ValueError):
        raise RolloutError("Enter an absolute Git checkout path on this VM or an HTTPS repository URL without credentials.") from None
    if folder:
        try:
            if not Path(folder).is_absolute():
                raise ValueError
            folder = archive_directory(folder)
        except ValueError:
            raise RolloutError("Enter an absolute path to the completed ZIP directory on this VM.") from None
    elif location.startswith("https://"):
        raise RolloutError("Add the directory where your build server delivers completed ZIPs for this repository.")
    return {"git_source": location, "archive_root": folder}


def git_project_stages(targets: list[str], app: str, beta: str) -> list[tuple[str, str, str]]:
    """List each track with its itch.io target and Steam branch.

    Without a restricted page, itch.io goes first and is checked before Steam Testing.
    """
    testing, live = targets
    first = live if beta and not testing else ""
    return [("itch.io", first, ""), ("Testing", testing, beta), ("Default", "" if first else live, "default" if app else "")]


def review_git_project(manager: Publishing, fields: dict[str, str], tools: frozenset[str], *, expected: str = "") -> dict:
    """Review via the same validators and transaction as the final save."""
    data = {key: value.strip() for key, value in fields.items()}
    source = _source(data.get("location", ""), data.get("archive_root", ""))
    name = Path(source["git_source"]).name
    try:
        title = safe_text(data.get("title") or re.sub("[-_]+", " ", name).strip() or name, limit=100)
    except ValueError:
        raise RolloutError("Enter a project name of up to 100 characters.") from None
    app, depot, beta = (data.get(key, "") for key in ("app", "depot", "beta"))
    policy = {key: data[key] for key in ("version_branch", "stable_line") if data.get(key)}
    pages = [data.get("itch_test", ""), data.get("itch_live", "")]
    if not app and not any(pages):
        raise RolloutError("Enter an itch.io project or a Steam AppID.")
    if any(pages) and ("butler" not in tools or not pages[1]):
        raise RolloutError("Add the public itch.io project and make sure Butler is installed.")
    if (app or beta or depot or policy) and ("steamcmd" not in tools or not app or not depot):
        raise RolloutError("Provide a Steam AppID and depot on a VM with SteamCMD.")
    if beta.casefold() in {"public", "default"}:
        raise RolloutError("Use a separate Steam beta branch for Testing.")
    if app and pages[0] and not beta:
        raise RolloutError("Add a Steam beta branch so Testing covers both storefronts.")
    try:
        channel = data.get("channel", "")
        targets = [target(itch_game(page) + ":" + channel, "butler") if page else "" for page in pages]
    except ValueError:
        raise RolloutError("Use itch.io URLs or owner/game and a channel such as windows or web.") from None
    if targets[0] and targets[0] == targets[1]:
        raise RolloutError("Use a different, restricted itch.io page for Testing.")
    if app:
        try:
            target(app, "steamcmd")
            target(depot, "steamcmd")
        except ValueError:
            raise RolloutError("Use numeric Steam AppID and depot IDs.") from None
    with manager.store.transaction() as db:
        if any(item.get("git_source") == source["git_source"] for item in manager.store.records(db, "publishing_groups")):
            raise RolloutError("This Git project is already connected. Check Projects and Archived projects.")
        if any(item["target"] in [*targets, app] for item in manager.store.records(db, "projects")):
            raise RolloutError("A storefront target is already connected. Check the existing destination before importing.")
        username = steam_build_account(manager, db, data.get("username", "")) if app else ""
        if app and not username:
            raise RolloutError("Enter the Steam build account’s sign-in name.")
        plan = {**source, "title": title, "app": app, "depot": depot, "beta": beta, "username": username, "targets": targets, **policy}
        token = digest(plan)
        if expected and token != expected:
            raise RolloutError("The setup changed. Review the current choices again.")
        if not expected:
            db.execute("SAVEPOINT git_review")
        group = manager.store.put(db, "publishing_groups", {"id": manager.store.new_id(), "title": title, **source})

        def destination(provider: str, address: str, **options) -> str:
            key = manager.store.new_id()
            label = "Steam " + address if provider == "steamcmd" else address
            manager.save_project(key, "" if source["archive_root"] else source["git_source"], provider, address,
                                 archive_root=source["archive_root"], title=f"{title} · {label[:55]}", db=db,
                                 create_only=True, **options)
            return key

        steam = destination("steamcmd", app, username=username, depot=depot) if app else ""
        for stage, address, branch in git_project_stages(targets, app, beta):
            if address or branch:
                itch = [destination("butler", address)] if address else []
                save_track(manager, group["id"], stage, steam if branch else "", branch, itch, db=db,
                           **(policy if stage == "Default" else {}))
        if not expected:
            db.execute("ROLLBACK TO git_review")
            db.execute("RELEASE git_review")
        return {**plan, "revision": token, "id": group["id"] if expected else ""}
