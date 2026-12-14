"""Share public GitHub release metadata across setups without forwarding credentials."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import time
from urllib.parse import urlsplit

from lib import setup_payloads
from lib.atomic_io import parse_json, read_json_file, write_json_atomic
from lib.concurrency import ResourceLockSafetyError, resource_lock
from lib.config import SetupConfig
from lib.github_runner_config import PROFILE
from lib.guacamole_config import BUILD_REPOSITORY
from lib.release_management import GitHubRateLimit, RELEASE_PAGE_SIZE, check_github_rate_limit, validate_release_download_url
from lib.runtime_source import ensure_source_directory
from lib.streamed_process import run_captured
from lib.validation import validate_filesystem_path, validate_github_runner_repository


_TTL = 20 * 60
_PAGE_BYTES = 2 * 1024 * 1024
_ETAG = re.compile(r'(?:W/)?"[A-Za-z0-9._+-]{1,128}"')


def _repositories(config: SetupConfig) -> list[str]:
    # These are fixed upstreams. Never send a user's repository selection or
    # a target-supplied endpoint through the controller's authenticated CLI.
    repos = []
    if (config.system_type == PROFILE or config.enable_github_runner) and not config.disable_github_runner:
        repos.append("actions/runner")
    if "butler" in (config.publishing_tools or []) or "publishing" in (config.godot_bundles or []):
        repos.append("itchio/butler")
    if config.install_godot:
        repos.append("godotengine/godot")
    if config.gogs:
        repos.append("gogs/gogs")
    if config.guacamole:
        repos.append(BUILD_REPOSITORY)
    if config.antistatic_server:
        repos.append("bluehexagons/antistatic-server")
    if config.antistatic_db:
        repos.append("bluehexagons/antistatic-db")
    return repos


def _public_page(repo: str, data: object) -> list[dict]:
    """Discard drafts and all fields outside the target's release selection contract."""
    if not isinstance(data, list) or not 0 < len(data) <= RELEASE_PAGE_SIZE:
        raise ValueError("Invalid release page")
    page = []
    for entry in data:
        if not isinstance(entry, dict) or type(entry.get("draft")) is not bool or type(entry.get("prerelease")) is not bool:
            raise ValueError("Invalid release visibility")
        if entry["draft"] or entry["prerelease"]:
            continue
        if (not isinstance(entry.get("tag_name"), str) or not isinstance(entry.get("assets"), list)
                or not isinstance(entry.get("published_at"), str)):
            raise ValueError("Invalid release fields")
        assets = []
        for asset in entry["assets"]:
            if not isinstance(asset, dict) or not isinstance(asset.get("name"), str):
                raise ValueError("Invalid release asset")
            url = validate_release_download_url(asset.get("browser_download_url"))
            if (not url.startswith(f"https://github.com/{repo}/releases/download/")
                    or urlsplit(url).query or urlsplit(url).fragment):
                raise ValueError("Unexpected release asset origin")
            digest = asset.get("digest")
            if digest is not None and not isinstance(digest, str):
                raise ValueError("Invalid release digest")
            assets.append(dict(name=asset["name"], browser_download_url=url, digest=digest))
        page.append(dict(tag_name=entry["tag_name"], published_at=entry["published_at"],
                         draft=False, prerelease=False, assets=assets))
    if not page:
        raise ValueError("No stable releases")
    return page


def _fetch(gh: str, repo: str, etag: str, cached: list[dict] | None) -> tuple[str, list[dict]]:
    command = [gh, "api", "--hostname", "github.com", "--include",
               f"repos/{repo}/releases?per_page={RELEASE_PAGE_SIZE}"]
    if etag:
        command.extend(["--header", f"If-None-Match: {etag}"])
    result = run_captured(command, timeout=20, max_bytes=8 * 1024 * 1024, capture_stderr=False,
                          env={**os.environ, "GH_PROMPT_DISABLED": "1", "GH_DEBUG": "", "NO_COLOR": "1"})
    headers, _, body = result.stdout.replace("\r\n", "\n").partition("\n\n")
    status = re.match(r"HTTP/\S+ (\d{3})\b", headers)
    # gh api exits nonzero for 304. Only a conditional request may reuse bytes.
    if status and status[1] == "304" and etag and cached:
        return etag, cached
    if status and status[1] in {"403", "429"}:
        fields = {}
        for line in headers.splitlines()[1:]:
            key, _, value = line.partition(":")
            fields[key.lower()] = value.strip()
        check_github_rate_limit(repo, status[1], fields.get("x-ratelimit-remaining", ""),
                                fields.get("x-ratelimit-reset", ""), fields.get("retry-after", ""), body)
    if result.returncode or not status or status[1] != "200":
        raise ValueError("Controller GitHub lookup unavailable")
    tag = re.search(r"^etag: (.+)$", headers, re.IGNORECASE | re.MULTILINE)
    return (tag[1] if tag and _ETAG.fullmatch(tag[1]) else ""), _public_page(repo, parse_json(body))


def _read_cache(path: Path, repo: str) -> tuple[int, str, list[dict] | None]:
    try:
        info = path.lstat()
        if (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and not info.st_mode & 0o077 and info.st_nlink == 1):
            saved = read_json_file(str(path), max_bytes=_PAGE_BYTES)
            if (isinstance(saved, dict) and saved.get("repo") == repo
                    and type(saved.get("checked")) is int and 0 < saved["checked"] <= time.time()):
                tag = saved.get("etag")
                etag = tag if isinstance(tag, str) and _ETAG.fullmatch(tag) else ""
                return saved["checked"], etag, _public_page(repo, saved.get("page"))
    except (OSError, ValueError):
        pass
    return 0, "", None


def _release_page(gh: str | None, repo: str, *, refresh: bool) -> list[dict] | None:
    validate_github_runner_repository(repo)
    root = Path.home() / ".cache/basaltwater/github-releases"
    path = root / f"{repo.replace('/', '@')}-{RELEASE_PAGE_SIZE}.json"
    if not gh and (refresh or not path.exists()):
        return None
    with resource_lock("github-releases", str(path), wait=True):
        try:
            ensure_source_directory(root, mode=0o700)
        except (OSError, ValueError):
            return _fetch(gh, repo, "", None)[1] if gh else None
        checked, etag, cached = _read_cache(path, repo)
        if cached and not refresh and time.time() - checked < _TTL:
            return cached
        if not gh:
            return None
        etag, page = _fetch(gh, repo, etag, cached)
        try:
            write_json_atomic(str(path), dict(repo=repo, checked=int(time.time()), etag=etag, page=page),
                              mode=0o600, indent=None, max_bytes=_PAGE_BYTES)
        except OSError:
            # A read-only cache must not turn one successful lookup into two.
            pass
        return page


def stage_release_pages(config: SetupConfig, build: Path) -> None:
    """Best effort only. A missing page leaves the normal target lookup in place."""
    if config.dry_run or not (repos := _repositories(config)):
        return
    gh = shutil.which("gh")
    pages = {}
    for repo in repos:
        try:
            if page := _release_page(gh, repo, refresh=config.deploy_latest):
                pages[repo] = page
        except GitHubRateLimit as exc:
            # Other repositories share this quota. Still use fresh cached pages.
            print(f"  {exc}. Using target lookups for uncached releases.")
            gh = None
        except (OSError, ValueError, ResourceLockSafetyError, subprocess.SubprocessError):
            # gh errors may include credentials or provider response bodies.
            print(f"  Controller release data unavailable for {repo}. Using the target lookup.")
    if pages:
        write_json_atomic(str(build / setup_payloads.RELEASE_PAGES), pages, mode=0o600, indent=None,
                          max_bytes=8 * _PAGE_BYTES)


def load_release_pages(args_file: str) -> dict[str, list[dict]]:
    """Accept metadata only alongside arguments in the current private lease."""
    args = Path(args_file)
    if (args.name != ".remote_setup_args.json" or args.parent.parent != Path(setup_payloads.PAYLOAD_ROOT)
            or not args.parent.name.startswith("payload-")):
        return {}
    path = str(args.with_name(setup_payloads.RELEASE_PAGES))
    validate_filesystem_path(path)
    try:
        pages = read_json_file(path, max_bytes=8 * _PAGE_BYTES)
    except FileNotFoundError:
        return {}
    if not isinstance(pages, dict):
        raise ValueError("Invalid setup release pages")
    return {validate_github_runner_repository(repo): _public_page(repo, data) for repo, data in pages.items()}
