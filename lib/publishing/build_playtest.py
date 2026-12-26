"""One expiring, owner-managed gateway playtest, independent of storefront uploads."""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
import secrets
import shutil
import time
from urllib.parse import urlsplit

from lib.atomic_io import parse_json, read_json_file, write_json_atomic
from lib.publishing.archive import archive_backed, stage_archive
from lib.publishing.artifacts import checked_directory, scan
from lib.publishing.html5 import size_issues
from lib.publishing.platforms import itch_browser_channel
from lib.publishing.store import digest, file_lock, identifier, private_directory
from lib.publishing.workflow import project_revision
from lib.streamed_process import run_captured
from lib.validation import validate_network_ip, validate_network_port
from lib.validators import validate_host


_GATEWAY = "/usr/local/bin/basaltwater-web"


def _gateway(*args):
    result = run_captured([_GATEWAY, *args], timeout=50)
    if result.returncode:
        raise ValueError("Gateway operation failed")
    return parse_json(result.stdout.encode())


def current_playtest(manager):
    try:
        return read_json_file(str(manager.store.root / "playtest.json"))
    except FileNotFoundError:
        return None


def _artifact(manager, key):
    with manager.store.transaction(readonly=True) as db:
        artifact = manager.store.get(db, "artifacts", identifier(key))
        project = manager.store.get(db, "projects", artifact["project"])
    if (project["provider"] != "butler" or not itch_browser_channel(project["target"])
            or project.get("archived") or artifact["project_revision"] != project_revision(project)
            or artifact.get("invalid_snapshot") or artifact.get("archive_needs_restore")
            or not any(item["path"] == "index.html" for item in artifact["entries"])
            or size_issues({item["path"]: item["size"] for item in artifact["entries"]})):
        raise ValueError("Choose a current browser build within itch.io limits.")
    return artifact


def _stage(manager, artifact, directory):
    # Freeze the bytes before starting the server. Serve only allowlisted files by digest.
    with ExitStack() as stack:
        if archive_backed(artifact):
            source = stack.enter_context(stage_archive(artifact, directory / "archive"))
        else:
            expected = manager.store.root / "artifacts" / artifact["id"]
            if artifact["snapshot"] != str(expected):
                raise ValueError("Invalid snapshot")
            source = checked_directory(str(expected))
        copy = private_directory(directory / "copy")
        entries = scan(source, copy)
        if digest(entries) != artifact["digest"]:
            raise ValueError("Prepared files changed")
        payload = private_directory(directory / "payload")
        for item in entries:
            (copy / item["path"]).replace(payload / item["sha256"])
        shutil.rmtree(copy)
    session = {
        "entries": entries, "key": secrets.token_urlsafe(32), "expires": time.time() + 3600,
    }
    write_json_atomic(str(directory / "session.json"), session)
    return session


def _route(directory):
    routes = _gateway("routes", "--project", str(directory), "--json")["routes"]
    return next((item for item in routes if item["kind"] == "preview" and item["name"] == directory.name
                 and item["project"] == str(directory)), None)


def _client_url(route):
    url = route and route.get("client_url")
    parsed = urlsplit(url or "")
    if not validate_host(parsed.hostname):
        validate_network_ip(parsed.hostname or "")
    if (parsed.scheme != "https" or parsed.username is not None
            or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
        raise ValueError("No client-accessible gateway URL")
    if parsed.port is not None:
        validate_network_port(parsed.port)
    return url.rstrip("/")


def start_playtest(manager, key):
    root = private_directory(manager.store.root)
    with file_lock(root / "playtest.lock"):
        if current_playtest(manager):
            raise ValueError("Stop the current playtest first")
        artifact = _artifact(manager, key)
        directory = root / ("play-" + secrets.token_hex(12))
        directory.mkdir(mode=0o700)
        record = {"name": directory.name, "artifact": key, "build": artifact["build_id"], "expires": 0}
        try:
            session = _stage(manager, artifact, directory)
            _route(directory)  # Check access before recording a pending start.
            if _artifact(manager, key)["digest"] != artifact["digest"]:
                raise ValueError("Build changed during playtest preparation")
            write_json_atomic(str(root / "playtest.json"), record)
            _gateway("preview", "start", directory.name, "--project", str(directory), "--json", "--",
                     "/usr/bin/python3", "-I", str(Path(__file__).with_name("play_server.py")), "{port}")
            url = _client_url(_route(directory))
            record.update(url=f'{url}/{session["key"]}/', expires=session["expires"])
            write_json_atomic(str(root / "playtest.json"), record)
        except BaseException:
            # Keep the receipt for recovery if gateway cleanup also fails.
            if current_playtest(manager):
                _stop(root, directory)
            else:
                shutil.rmtree(directory)
            raise


def _stop(root, directory):
    if _route(directory):
        _gateway("preview", "stop", directory.name, "--json")
    if directory.exists():
        shutil.rmtree(directory)
    (root / "playtest.json").unlink()


def stop_playtest(manager, name):
    root = private_directory(manager.store.root)
    with file_lock(root / "playtest.lock"):
        record = current_playtest(manager)
        if not record or identifier(name) != record["name"] or not name.startswith("play-"):
            raise ValueError("Playtest changed")
        _stop(root, root / name)
