"""Read-only discovery of storefront games and publishing repositories."""

from __future__ import annotations

import http.client
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
from urllib.parse import urlsplit

from lib.atomic_io import parse_json
from lib.git_credentials import MANAGED_GIT_CONFIG, MANAGED_GIT_CREDENTIALS, MANAGED_GIT_RELATIVE_DIR
from lib.gogs_repository import normalize_repository_url
from lib.publishing.workflow import Publishing, target
from lib.publishing.auth import butler_api_key, credential_paths, environment
from lib.publishing.store import file_lock, private_directory, private_file, safe_text
from lib.streamed_process import run_captured
from lib.validation import validate_github_runner_repository

MAX_CATALOG_BYTES = 2 * 1024 * 1024


class DiscoveryError(ValueError):
    """A fixed diagnostic that can be rendered in the panel."""


def suggest_destination(manager: Publishing, destination: str) -> tuple[str, str]:
    with manager.store.transaction() as db:
        destinations = dict(db.execute("SELECT id, json_extract(document, '$.target') FROM records WHERE kind='projects'"))
    for project_id, saved_target in destinations.items():
        if saved_target == destination:
            return "", project_id
    if destination.isdigit():
        base = "steam-" + destination
    else:
        slug, channel = destination.split("/", 1)[1].split(":", 1)
        if slug[:80] not in destinations:
            return slug[:80], ""
        channel = channel[:78]
        base = slug[:79 - len(channel)] + "-" + channel
    candidate = base
    number = 2
    while candidate in destinations:
        suffix = f"-{number}"
        candidate = base[:80 - len(suffix)] + suffix
        number += 1
    return candidate, ""


def itch_game(value: str) -> str:
    try:
        if not isinstance(value, str):
            raise ValueError
        value = safe_text(value.strip(), limit=300)
        if "://" in value:
            parsed = urlsplit(value)
            if (parsed.scheme not in {"https", "http"} or parsed.netloc.lower() != parsed.hostname
                    or parsed.hostname is None or not parsed.hostname.endswith(".itch.io")
                    or parsed.query or parsed.fragment):
                raise ValueError
            value = parsed.hostname.removesuffix(".itch.io") + parsed.path.rstrip("/")
        target(value + ":web", "butler")
    except ValueError:
        raise DiscoveryError("Use an itch.io game URL or owner/game.") from None
    return value


def github_repository(value: str) -> str:
    try:
        value = safe_text(value.strip(), limit=300)
        if "://" in value:
            url = normalize_repository_url(value, label="GitHub repository", github=True)
            value = urlsplit(url).path[1:].removesuffix(".git")
        return validate_github_runner_repository(value)
    except ValueError:
        raise DiscoveryError("Use a GitHub repository URL or owner/repo.") from None


def gogs_repository(value: str) -> str:
    try:
        return normalize_repository_url(safe_text(value.strip(), limit=512), label="Gogs repository")
    except ValueError:
        raise DiscoveryError("Use a credential-free Gogs HTTPS repository URL.") from None


def list_itch_games(publishing: Publishing) -> list[dict]:
    try:
        with file_lock(private_directory(publishing.store.root) / "butler.lock"):
            path = credential_paths("butler", publishing.home)
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o077:
                    raise ValueError
                data = stream.read(1025)
                if len(data) > 1024:
                    raise ValueError
                token = butler_api_key(data.decode("ascii"))
    except (OSError, RuntimeError, ValueError):
        raise DiscoveryError("Save an itch.io account API key in Accounts, or enter a game URL below.") from None

    connection = http.client.HTTPSConnection("api.itch.io", timeout=8)
    denied = "This itch.io login could not list projects. Use an account API key, or enter a game URL below."
    try:
        connection.request("GET", "/profile/games", headers={
            "Authorization": "Bearer " + token, "Accept": "application/json", "User-Agent": "Basaltwater-Publishing",
        })
        response = connection.getresponse()
        if response.status != 200:
            raise DiscoveryError(denied if response.status in {400, 401, 403}
                                 else "Could not load the itch.io catalog. Try again or enter a game URL.")
        data = response.read(MAX_CATALOG_BYTES + 1)
        if len(data) > MAX_CATALOG_BYTES:
            raise DiscoveryError("The itch.io catalog is too large. Enter a game URL below.")
        catalog = parse_json(data)
    except DiscoveryError:
        raise
    except (OSError, ValueError, http.client.HTTPException):
        raise DiscoveryError("Could not load the itch.io catalog. Try again or enter a game URL.") from None
    finally:
        connection.close()
    if not isinstance(catalog, dict) or not isinstance(catalog.get("games"), list):
        raise DiscoveryError(denied)

    games = {}
    for record in catalog["games"]:
        if not isinstance(record, dict) or not isinstance(record.get("url"), str):
            continue
        try:
            game = itch_game(record["url"])
        except ValueError:
            continue
        try:
            title = safe_text(record.get("title"), limit=160)
            title.encode("utf-8")
        except ValueError:
            title = game
        games[game] = {"game": game, "title": title, "unpublished": record.get("published") is False}
        game_id = record.get("id")
        if type(game_id) is int and 0 < game_id < 2**63:
            games[game]["id"] = game_id
    return sorted(games.values(), key=lambda item: (item["title"].casefold(), item["game"]))


def gogs_default_branch(home: Path, url: str) -> str:
    """Check a setup-configured Gogs origin without changing saved credentials."""
    url = gogs_repository(url)
    origin = "https://" + urlsplit(url).netloc
    directory = home / MANAGED_GIT_RELATIVE_DIR
    config = directory / MANAGED_GIT_CONFIG
    credentials = directory / MANAGED_GIT_CREDENTIALS
    env = {**environment(home), "PATH": "/usr/bin:/bin", "GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/false", "GIT_CEILING_DIRECTORIES": str(home),
           "GIT_ALLOW_PROTOCOL": "https"}
    try:
        if any(path.is_symlink() for path in (directory, *directory.parents)):
            raise ValueError("Linked Git credential directory")
        private_file(config)
        private_file(credentials)
        # An explicit origin in the setup-managed file allows a server-side check.
        # A link can still be saved without any Gogs access on the publisher.
        setting = r"^(credential\." + re.escape(origin) + r"\.username|http\." + re.escape(origin) + r"\.sslcainfo)$"
        configured = run_captured(["/usr/bin/git", "config", "--file", str(config), "--name-only", "--get-regexp", setting],
                                  timeout=2, max_bytes=4096, cwd="/", env=env, capture_stderr=False)
        if configured.returncode != 0:
            raise DiscoveryError("Configure HTTPS trust or Git access for this Gogs server on the VM to check it here.")
        # Git normally calls store/erase after authentication. Serve only get so
        # a failed check cannot alter the managed credential store.
        helper = "!f() { if test \"$1\" = get; then git credential-store --file=" + shlex.quote(str(credentials)) + " get; fi; }; f"
        result = run_captured(["/usr/bin/git", "-c", "credential.helper=", "-c", "credential.helper=" + helper,
                               "-c", "http.sslVerify=true", "-c", "http.followRedirects=false",
                               "ls-remote", "--symref", url, "HEAD"],
                              timeout=12, max_bytes=8192, cwd="/", env=env, capture_stderr=False)
        result.check_returncode()
        branch = re.search(r"^ref: refs/heads/([^\t\n]+)\tHEAD$", result.stdout, re.MULTILINE)
        return safe_text(branch[1], limit=160) if branch else ""
    except DiscoveryError:
        raise
    except (OSError, ValueError, subprocess.SubprocessError):
        raise DiscoveryError("Could not read the Gogs repository. Check its URL, HTTPS trust, and saved Git access.") from None
