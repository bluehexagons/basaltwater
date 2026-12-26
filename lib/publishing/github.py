"""Import an exact GitHub release archive without running anything from it."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from functools import partial
import gzip
import hashlib
import http.client
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import stat
import struct
import subprocess
import tarfile
import time
from typing import TypeVar
from urllib.parse import quote, urljoin, urlsplit
import zipfile
import zlib

from lib.agent.github import environment, github_cli_failure
from lib.atomic_io import parse_json
from lib.publishing.artifacts import MAX_BYTES, MAX_FILES, relative_path, validate_artifact_name
from lib.publishing.store import digest, safe_text
from lib.release_management import validate_release_sha256_digest, validate_release_tag
from lib.streamed_process import run_captured
from lib.validation import validate_github_runner_repository, validate_github_token
from lib.validators import validate_github_login

MAX_ARCHIVE_BYTES = 2 * 1024 ** 3
MAX_METADATA_BYTES = 8 * 1024 ** 2
API_HOST = "api.github.com"
DOWNLOAD_HOSTS = {"release-assets.githubusercontent.com", "objects.githubusercontent.com"}
_REDIRECTS = {301, 302, 303, 307, 308}
PUBLISHED_RELEASES = "/releases?per_page=30"
WORKFLOW_RUN_LIMIT = 5
BROWSE_RELEASE_LIMIT = 15
BROWSE_ASSETS_PER_RELEASE = 20
PUBLISHING_PLAN_PATH = ".basaltwater/publishing.json"
_Result = TypeVar("_Result")


class ReleaseImportError(ValueError):
    """A fixed diagnostic suitable for the publishing panel."""


class GitHubSignInRequired(ReleaseImportError):
    """The VM has no usable GitHub login."""


class ReleasePending(ReleaseImportError):
    """The requested release track is visible but has no published build yet."""


class RepositoryFileMissing(ReleaseImportError):
    """GitHub could not find the repository file."""


class ArchiveSelectionChanged(ReleaseImportError):
    """The provider no longer offers the exact archive selected for preparation."""


class GitHubRetry(ReleaseImportError):
    """A temporary GitHub failure that should delay a schedule check."""

    def __init__(self, message: str, *, retry_at: float = 0):
        super().__init__(message)
        self.retry_at = retry_at


def asset_name(value: str) -> str:
    safe_text(value, limit=160)
    if "/" in value or "\\" in value or not value.lower().endswith(".zip"):
        raise ReleaseImportError("Choose the exact name of a .zip release asset.")
    return value


def release_asset_name(value: str) -> str:
    safe_text(value, limit=160)
    if any(char in value for char in "/\\:") or not value.lower().endswith((".zip", ".tar.gz")):
        raise ReleaseImportError("Choose a .zip or .tar.gz GitHub release asset.")
    return value


def release_asset_pattern(value: str) -> str:
    value = release_asset_name(value)
    if any(char in value.replace("{tag}", "").replace("{version}", "") for char in "{}*?[]"):
        raise ReleaseImportError("Use a filename with optional {tag} or {version} placeholders.")
    return value


def expand_asset_pattern(pattern: str, tag: str) -> str:
    return pattern.replace("{tag}", tag).replace("{version}", tag.removeprefix("v"))


def suggest_asset_pattern(name: str, tag: str) -> str:
    """Suggest a placeholder for one unambiguous version in an archive name."""
    if not re.fullmatch(r"v?[0-9]+(?:\.[0-9]+)*(?:[-+][A-Za-z0-9][A-Za-z0-9.+-]*)?", tag):
        return ""
    version = tag.removeprefix("v")
    if version == tag and not re.match(r"[0-9]+\.[0-9]", version):
        return ""
    stem = name[:-7] if name.lower().endswith(".tar.gz") else name[:-4]
    tag_match = re.escape(tag)
    candidates = tag_match if version == tag or "." not in version else tag_match + "|" + re.escape(version)
    matches = list(re.finditer(r"(?<![A-Za-z0-9])(?<![0-9]\.)(?:" + candidates + r")(?![A-Za-z0-9]|\.[0-9])", stem))
    if len(matches) != 1:
        return ""
    match, = matches
    placeholder = "{tag}" if match[0] == tag else "{version}"
    pattern = name[:match.start()] + placeholder + name[match.end():]
    try:
        return release_asset_pattern(pattern) if expand_asset_pattern(pattern, tag) == name else ""
    except ValueError:
        return ""


def _github_token(home: Path) -> str:
    env = environment(home)
    gh = shutil.which("gh", path=env["PATH"])
    if not gh:
        raise GitHubSignInRequired("GitHub CLI is unavailable on the publishing VM.")
    try:
        completed = run_captured([gh, "auth", "token", "--hostname", "github.com"], cwd=str(home), env=env,
                                 timeout=10, max_bytes=16 * 1024)
    except (OSError, subprocess.SubprocessError):
        raise GitHubRetry("Could not read the GitHub CLI login. Check the VM’s connection and credential storage, then try again.") from None
    if completed.returncode:
        issue = github_cli_failure(completed.stderr.encode("utf-8"))
        if issue == "tls_failed":
            raise GitHubRetry("GitHub CLI could not establish HTTPS with GitHub. Check the VM’s clock and CA certificates.")
        if issue == "connection_failed":
            raise GitHubRetry("GitHub CLI could not reach GitHub. Check the VM’s DNS and outbound HTTPS access.")
        if issue == "rate_limited":
            raise GitHubRetry("GitHub rate limited the credential check. Try again later.")
    elif completed.stdout.isascii():
        try:
            return validate_github_token(completed.stdout)
        except ValueError:
            pass
    raise GitHubSignInRequired("The VM has no usable GitHub login. Sign in under Git & credentials.")


def _release_token(home: Path, private: bool) -> str:
    try:
        return _github_token(home)
    except ReleaseImportError:
        if private:
            raise
        return ""


def _release_request(home: Path, private: bool, request: Callable[[str], _Result], *,
                     token: str | None = None) -> tuple[_Result, str]:
    """A rejected saved login should only block access to private sources."""
    if token is None:
        token = _release_token(home, private)
    try:
        return request(token), token
    except GitHubSignInRequired:
        if not token:
            raise
        # Another process may have refreshed a short-lived token since it was read.
        current = _release_token(home, private)
        if current and current != token:
            try:
                return request(current), current
            except GitHubSignInRequired:
                if private:
                    raise
        if private:
            raise
        return request(""), ""


@contextmanager
def _network_request():
    try:
        yield
    except socket.gaierror:
        raise GitHubRetry("The publishing VM could not resolve a GitHub hostname. Check the VM’s DNS settings.") from None
    except ssl.SSLError:
        raise GitHubRetry("The publishing VM could not establish HTTPS with GitHub. Check its clock and CA certificates.") from None
    except (OSError, http.client.HTTPException):
        raise GitHubRetry("Could not reach GitHub or finish the download. Try again when the connection is available.") from None


def _retry_time(response) -> float:
    current = time.time()
    retry_after = response.getheader("Retry-After", "") or ""
    reset = response.getheader("X-RateLimit-Reset", "") or ""
    retry_at = current + int(retry_after) if retry_after.isascii() and retry_after.isdecimal() and len(retry_after) <= 8 else 0
    if response.getheader("X-RateLimit-Remaining") == "0" and reset.isascii() and reset.isdecimal() and len(reset) <= 12:
        retry_at = max(retry_at, int(reset))
    return min(retry_at, current + 7 * 86400)


def _rate_limited(response) -> bool:
    if response.status == 429:
        return True
    if response.status != 403:
        return False
    if response.getheader("X-RateLimit-Remaining") == "0" or response.getheader("Retry-After"):
        return True
    with _network_request():
        detail = response.read(8192).lower()
    return b"secondary rate limit" in detail


@contextmanager
def _response(path: str, accept: str, token: str, *, download: bool = False, timeout: int = 30):
    url = "https://" + API_HOST + path
    on_api = True
    for _ in range(3):
        parsed = urlsplit(url)
        host = parsed.hostname
        allowed = {API_HOST} if on_api else DOWNLOAD_HOSTS
        try:
            port = parsed.port
        except ValueError:
            raise ReleaseImportError("GitHub returned an unsupported redirect address.") from None
        if (parsed.scheme != "https" or host not in allowed or port not in (None, 443)
                or parsed.username is not None or parsed.password is not None or parsed.fragment):
            raise ReleaseImportError("GitHub returned an unsupported redirect address.")
        headers = {"User-Agent": "Basaltwater-Publishing", "Accept": accept}
        if on_api and token:
            headers["Authorization"] = "Bearer " + token
        endpoint = (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")
        with _network_request():
            connection = http.client.HTTPSConnection(host, timeout=timeout)
        try:
            with _network_request():
                connection.request("GET", endpoint, headers=headers)
                response = connection.getresponse()
            if response.status in _REDIRECTS:
                location = response.getheader("Location", "")
                if not location or any(not 32 < ord(char) < 127 for char in location):
                    raise ReleaseImportError("GitHub returned an unsupported redirect address.")
                try:
                    url = urljoin(url, location)
                    on_api = on_api and urlsplit(url).hostname == API_HOST
                except ValueError:
                    raise ReleaseImportError("GitHub returned an unsupported redirect address.") from None
                if not download and not on_api:
                    raise ReleaseImportError("GitHub returned an unsupported redirect address.")
                continue
            if response.status == 401 and host == API_HOST and token:
                raise GitHubSignInRequired("GitHub rejected the VM’s login. Reconnect GitHub under Git & credentials.")
            if host == API_HOST and response.status in {403, 404} and token:
                sso = response.getheader("X-GitHub-SSO", "") or ""
                if sso.partition(";")[0].strip().lower() == "required":
                    raise ReleaseImportError("This repository requires organization SSO. Authorize the VM’s GitHub login for the organization, then try again.")
            if _rate_limited(response):
                raise GitHubRetry("GitHub rate limited the request.", retry_at=_retry_time(response))
            if response.status == 408 or 500 <= response.status <= 599:
                raise GitHubRetry("GitHub is temporarily unable to serve the request.", retry_at=_retry_time(response))
            if host == API_HOST and response.status == 404 and path.endswith("/releases/latest"):
                raise ReleasePending("Waiting for a published GitHub release. You can also import a specific tag.")
            if host == API_HOST and response.status == 404 and "/contents/" in path:
                raise RepositoryFileMissing("GitHub could not read the file. Check that it is on the default branch and the VM can read the repository.")
            if host == API_HOST and response.status == 403:
                raise ReleaseImportError("GitHub denied access. Check that this VM’s account can read the repository and its releases.")
            if host == API_HOST and response.status == 404:
                raise ReleaseImportError("GitHub could not find this repository or release. Check its name and tag, and confirm the VM’s account has access.")
            if not on_api and response.status in {401, 403}:
                raise GitHubRetry("GitHub’s download server refused the archive request. Try again and check the VM’s outbound HTTPS access if it persists.")
            if response.status != 200:
                raise ReleaseImportError("GitHub could not serve this release asset. Check the tag, asset and repository access.")
            yield response
            return
        finally:
            connection.close()
    raise ReleaseImportError("GitHub returned too many redirects for this release request.")


def _metadata(path: str, token: str, *, timeout: int | None = None):
    options = {"timeout": timeout} if timeout is not None else {}
    with _response(path, "application/vnd.github+json", token, **options) as response:
        with _network_request():
            data = response.read(MAX_METADATA_BYTES + 1)
    if len(data) > MAX_METADATA_BYTES:
        raise ReleaseImportError("GitHub release metadata exceeds the size limit.")
    try:
        return parse_json(data)
    except ValueError:
        raise GitHubRetry("GitHub returned an unreadable API response. Try again and check the VM’s connection if it persists.") from None


def repository_publishing_plan(home: Path, repository: str, *, private: bool, limit: int) -> bytes:
    """Read only the fixed Basaltwater configuration from GitHub's default branch."""
    repository = validate_github_runner_repository(repository)

    def read(token: str) -> bytes:
        path = f"/repos/{repository}/contents/{PUBLISHING_PLAN_PATH}"
        with _response(path, "application/vnd.github.raw+json", token, timeout=7) as response, _network_request():
            data = response.read(limit + 1)
        if len(data) > limit:
            raise ReleaseImportError("The repository publishing plan exceeds the size limit.")
        return data

    data, _ = _release_request(home, private, read)
    return data


def verified_login(home: Path) -> str:
    """Check the exact saved CLI credential used by publishing requests."""
    account, _ = _release_request(home, True, partial(_metadata, "/user", timeout=6))
    if isinstance(account, dict) and isinstance(login := account.get("login"), str) and validate_github_login(login):
        return login
    raise ReleaseImportError("GitHub did not confirm the account for the VM’s login.")


def workflow_filename(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,118}\.ya?ml", value):
        raise ValueError("Enter the workflow filename from .github/workflows, such as release.yml.")
    return value


def recent_workflow_runs(home: Path, repository: str, *, private: bool, workflow: str = "") -> list[dict]:
    repository = validate_github_runner_repository(repository)
    actions = f"/repos/{repository}/actions"
    if workflow:
        actions += "/workflows/" + workflow_filename(workflow)
    value, _ = _release_request(home, private, partial(_metadata, f"{actions}/runs?per_page={WORKFLOW_RUN_LIMIT}", timeout=8))
    if not isinstance(value, dict) or not isinstance(value.get("workflow_runs"), list):
        raise ReleaseImportError("GitHub returned invalid workflow run metadata.")
    runs = []
    for run in value["workflow_runs"][:WORKFLOW_RUN_LIMIT]:
        if (not isinstance(run, dict) or type(run.get("id")) is not int or not 0 < run["id"] < 2**63
                or type(run.get("run_number")) is not int or not 0 < run["run_number"] < 2**63):
            continue
        try:
            instant = datetime.fromisoformat(run["updated_at"])
            if instant.tzinfo is None or not 0 < (updated := instant.timestamp()) < 253402214400:
                continue
            name = safe_text(run["name"], limit=200)
            ref = safe_text(run["head_branch"], limit=255) if run.get("head_branch") else ""
            (name + ref).encode("utf-8")
        except (KeyError, OSError, OverflowError, TypeError, ValueError):
            continue
        state = run.get("conclusion") if run.get("status") == "completed" else run.get("status")
        runs.append({"name": name, "ref": ref, "number": run["run_number"], "updated": updated,
                     "state": state if isinstance(state, str) else "unknown",
                     "url": f"https://github.com/{repository}/actions/runs/{run['id']}"})
    return runs


def _published_release(repository: str, tag: str, prerelease: bool, metadata: Callable[[str], object]) -> tuple[str, bool, list]:
    base = "/repos/" + repository
    if prerelease and not tag:
        releases = metadata(base + PUBLISHED_RELEASES)
        if not isinstance(releases, list):
            raise ReleaseImportError("GitHub returned invalid release metadata.")
        candidates = []
        for item in releases:
            if isinstance(item, dict) and item.get("draft") is False and item.get("prerelease") is True:
                try:
                    published_at = datetime.fromisoformat(item["published_at"].replace("Z", "+00:00"))
                    if published_at.tzinfo is None:
                        raise ValueError
                except (KeyError, AttributeError, ValueError):
                    raise ReleaseImportError("GitHub returned an invalid release publication time.") from None
                candidates.append((published_at, item))
        if not candidates:
            raise ReleasePending("Waiting for a published GitHub prerelease.")
        release = max(candidates, key=lambda candidate: candidate[0])[1]
    else:
        selector = "/tags/" + quote(tag, safe="") if tag else "/latest"
        try:
            release = metadata(base + "/releases" + selector)
        except ReleasePending:
            # GitHub also returns 404 for private or missing repositories.
            # Only a readable repository should enter the waiting state.
            metadata(base + "/releases?per_page=1")
            raise
    if (not isinstance(release, dict) or release.get("draft") is not False
            or type(release.get("prerelease")) is not bool
            or (release.get("tag_name") != tag if tag else release.get("prerelease") is not prerelease)
            or not isinstance(release.get("assets"), list)):
        raise ReleaseImportError("Choose an asset from a published GitHub release.")
    try:
        published_tag = validate_release_tag(release.get("tag_name"))
    except ValueError:
        raise ReleaseImportError("The GitHub release tag is unsupported. Select another release.") from None
    return published_tag, release["prerelease"], release["assets"]


def _fetch_release(home: Path, repository: str, tag: str, *, private: bool, prerelease: bool,
                   timeout: int | None = None) -> tuple[tuple[str, bool, list], str]:
    def request(token: str) -> tuple[str, bool, list]:
        options = {"timeout": timeout} if timeout is not None else {}
        return _published_release(repository, tag, prerelease, partial(_metadata, token=token, **options))

    return _release_request(home, private, request)


def _asset_metadata(asset: dict) -> tuple[int, int, str]:
    asset_id, size = asset.get("id"), asset.get("size")
    if type(asset_id) is not int or asset_id <= 0 or type(size) is not int or not 0 < size <= MAX_ARCHIVE_BYTES:
        raise ReleaseImportError("The GitHub release archive must be at most 2 GiB.")
    try:
        expected = validate_release_sha256_digest(asset.get("digest"))
    except ValueError:
        raise ReleaseImportError("This GitHub asset needs a published SHA-256 digest.") from None
    return asset_id, size, expected


def _archive_source(repository: str, tag: str, name: str, asset: dict) -> dict:
    asset_id, size, expected = _asset_metadata(asset)
    return {"kind": "github", "repository": repository, "tag": tag, "asset": name,
            "asset_id": asset_id, "sha256": expected, "size": size}


def _unique_uploaded_assets(assets: list) -> Iterator[dict]:
    counts = Counter(asset["name"] for asset in assets
                     if isinstance(asset, dict) and isinstance(asset.get("name"), str))
    return (asset for asset in assets if isinstance(asset, dict) and isinstance(asset.get("name"), str)
            and counts[asset["name"]] == 1 and asset.get("state") == "uploaded")


class ReleaseArchives(dict):
    """Keep display metadata out of the archive pins used for approval."""

    published_at: float | None = None


def published_release_archives(home: Path, repository: str, *, private: bool, tag: str = "") -> Iterator[tuple[str, bool, dict]]:
    """Read eligible archives for recent releases or one exact published tag."""
    repository = validate_github_runner_repository(repository)
    if tag:
        try:
            tag = validate_release_tag(tag)
        except ValueError:
            raise ReleaseImportError("Enter the GitHub release tag, for example v1.2.3.") from None
    if tag:
        (_, prerelease, assets), _ = _fetch_release(home, repository, tag, private=private, prerelease=False, timeout=7)
        releases = [{"tag_name": tag, "draft": False, "prerelease": prerelease, "assets": assets}]
    else:
        releases, _ = _release_request(home, private,
                                       partial(_metadata, f"/repos/{repository}/releases?per_page={BROWSE_RELEASE_LIMIT}", timeout=7))
    if not isinstance(releases, list):
        raise ReleaseImportError("GitHub returned invalid release metadata.")
    for release in releases[:BROWSE_RELEASE_LIMIT]:
        if (not isinstance(release, dict) or release.get("draft") is not False
                or type(release.get("prerelease")) is not bool or not isinstance(release.get("assets"), list)):
            continue
        try:
            release_tag = validate_release_tag(release.get("tag_name"))
        except ValueError:
            continue
        assets = ReleaseArchives()
        if isinstance(release.get("published_at"), str):
            try:
                published = datetime.fromisoformat(release["published_at"])
                if published.tzinfo:
                    assets.published_at = published.timestamp()
            except (ValueError, OverflowError, OSError):
                pass
        for asset in _unique_uploaded_assets(release["assets"]):
            try:
                name = release_asset_name(asset["name"])
                name.encode("utf-8")
                assets[name] = _archive_source(repository, release_tag, name, asset)
            except ValueError:
                continue
        yield release_tag, release["prerelease"], assets


def release_archive_choices(home: Path, repository: str, *, private: bool, preferred: str = "",
                            depot_patterns: tuple[str, ...] = (), tag: str = "") -> list[dict]:
    """List recent or exact-tag archives as pinned preparation sources."""
    choices = []
    for release_tag, prerelease, assets in published_release_archives(home, repository, private=private, tag=tag):
        first = {expand_asset_pattern(preferred, release_tag),
                 *(expand_asset_pattern(pattern, release_tag) for pattern in depot_patterns)}
        names = sorted(assets, key=lambda name: (name not in first, name.casefold(), name))
        shown = names if tag else names[:BROWSE_ASSETS_PER_RELEASE]
        archives = [{"source": assets[name], "pin": digest(assets[name]), "preferred": name in first} for name in shown]
        if archives:
            choices.append({"tag": release_tag, "prerelease": prerelease, "archives": archives,
                            "more_archives": len(names) > len(shown)})
    return choices


def release_choices(home: Path, repository: str, *, private: bool, prerelease: bool) -> tuple[str, list[str]]:
    """Return selectable archives from the same track used by preparation."""
    repository = validate_github_runner_repository(repository)
    (tag, _, assets), _ = _fetch_release(home, repository, "", private=private, prerelease=prerelease, timeout=7)
    choices = []
    for asset in _unique_uploaded_assets(assets):
        try:
            name = release_asset_pattern(asset.get("name"))
            # A name containing a placeholder cannot be saved as an exact name.
            if "{" in name:
                continue
            name.encode("utf-8")
            _asset_metadata(asset)
        except ValueError:
            continue
        choices.append(name)
    return tag, sorted(choices)


def resolve_release(home: Path, repository: str, tag: str, name: str, *, private: bool,
                    prerelease: bool = False, pattern: bool = False, scheduled: bool = False,
                    archive_pin: str = "") -> tuple[dict, str]:
    repository = validate_github_runner_repository(repository)
    (published_tag, _, assets), token = _fetch_release(home, repository, tag, private=private, prerelease=prerelease)
    if pattern:
        name = expand_asset_pattern(name, published_tag)
    name = release_asset_name(name)
    matches = [item for item in assets if isinstance(item, dict) and item.get("name") == name]
    if scheduled and (not matches or len(matches) == 1 and matches[0].get("state") == "starter"):
        raise ReleasePending(f"Waiting for the configured archive on GitHub release {published_tag}.")
    if len(matches) != 1 or matches[0].get("state") != "uploaded":
        if archive_pin:
            raise ArchiveSelectionChanged("The selected GitHub archive is no longer available. Browse releases again.")
        raise ReleaseImportError("The configured archive was not found in this release.")
    source = _archive_source(repository, published_tag, name, matches[0])
    if archive_pin and digest(source) != archive_pin:
        raise ArchiveSelectionChanged("The selected GitHub archive changed. Browse releases again and review the replacement.")
    return source, token


def resolve_depot_archives(home: Path, repository: str, tag: str, selection: dict, *, private: bool,
                           patterns: bool = False, prerelease: bool = False) -> tuple[dict, str]:
    repository = validate_github_runner_repository(repository)
    (tag, _, assets), token = _fetch_release(home, repository, tag, private=private, prerelease=prerelease)
    selections = {}
    for depot, choice in selection.items():
        name = choice["asset"]
        if patterns:
            name = release_asset_name(expand_asset_pattern(name, tag))
        selections[depot] = name
    if len(set(selections.values())) != len(selections):
        raise ReleaseImportError("Each Steam depot must resolve to a distinct GitHub release archive.")
    by_name = {name: [] for name in selections.values()}
    for asset in assets:
        if isinstance(asset, dict) and isinstance(name := asset.get("name"), str) and name in by_name:
            by_name[name].append(asset)
    depots = {}
    for depot, name in selections.items():
        matches = by_name[name]
        if len(matches) > 1:
            raise ReleaseImportError("GitHub returned multiple assets for a selected Steam depot archive.")
        if not matches or matches[0].get("state") != "uploaded":
            if patterns:
                raise ReleasePending(f"Waiting for the configured archive for Steam depot {depot} on GitHub release {tag}.")
            raise ArchiveSelectionChanged("A selected depot archive is no longer available. Browse releases again.")
        metadata = _archive_source(repository, tag, name, matches[0])
        if not patterns and digest(metadata) != selection[depot]["archive_pin"]:
            raise ArchiveSelectionChanged("A selected depot archive changed. Browse releases again.")
        depots[depot] = metadata
    if len({archive["asset_id"] for archive in depots.values()}) != len(depots):
        raise ReleaseImportError("Each Steam depot must resolve to a distinct GitHub release archive.")
    return {"kind": "github-depots", "repository": repository, "tag": tag, "depots": depots}, token


def download_release(metadata: dict, token: str, output: Path) -> None:
    endpoint = f"/repos/{metadata['repository']}/releases/assets/{metadata['asset_id']}"
    size = metadata["size"]
    sha = hashlib.sha256()
    count = 0
    deadline = time.monotonic() + 1800
    with _response(endpoint, "application/octet-stream", token, download=True) as response, \
            os.fdopen(os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb") as archive:
        while True:
            with _network_request():
                chunk = response.read1(1024 * 1024)
            if not chunk:
                break
            count += len(chunk)
            if count > size:
                raise ReleaseImportError("The GitHub download exceeded its declared size.")
            if time.monotonic() > deadline:
                raise GitHubRetry("The GitHub download took too long to complete. Try again later.")
            archive.write(chunk)
            sha.update(chunk)
        archive.flush()
        os.fsync(archive.fileno())
    if count < size:
        raise GitHubRetry("The GitHub download ended before the complete archive arrived. Try again later.")
    if sha.hexdigest() != metadata["sha256"]:
        raise ReleaseImportError("The downloaded GitHub asset did not match its declared size and SHA-256.")


def redownload_release(home: Path, metadata: dict, output: Path, *, private: bool) -> None:
    """Restore by recorded asset ID, size, and checksum, independently of the tag."""
    _release_request(home, private, lambda token: download_release(metadata, token, output))


def _archive_path(name: str, seen: set[str]) -> str:
    path = relative_path(name)
    if (path != name or "\\" in name or path in seen or len(path.encode()) > 1024
            or any(part.endswith((" ", ".")) or ":" in part for part in path.split("/"))):
        raise ReleaseImportError("The archive contains duplicate or invalid paths.")
    for part in path.split("/"):
        validate_artifact_name(part)
    seen.add(path)
    return path


def _extract_file(source, output: Path, mode: int) -> None:
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with output.open("xb") as target:
        shutil.copyfileobj(source, target, length=1024 * 1024)
        target.flush()
        os.fchmod(target.fileno(), 0o700 if mode & 0o111 else 0o600)
        os.fsync(target.fileno())


@contextmanager
def release_zip_entries(stream, *, max_files: int = MAX_FILES, max_bytes: int = MAX_BYTES):
    """Check bounded ZIP metadata before inspecting or extracting any file."""
    # Bound the central directory before ZipFile loads it into memory.
    # Multi-volume and ZIP64 layouts are excluded.
    size = stream.seek(0, os.SEEK_END)
    stream.seek(max(0, size - 65577))
    tail = stream.read(65577)
    end = tail.rfind(b"PK\x05\x06")
    if end < 0 or len(tail) - end < 22 or tail[max(0, end - 20):end].startswith(b"PK\x06\x07"):
        raise ReleaseImportError("Use a standard single-volume ZIP archive.")
    disk, directory_disk, disk_files, files, metadata, offset, comment = struct.unpack_from("<4H2IH", tail, end + 4)
    if (disk or directory_disk or disk_files != files or not 0 < files <= MAX_FILES or metadata > MAX_METADATA_BYTES
            or offset + metadata != size - len(tail) + end or end + 22 + comment != len(tail)):
        raise ReleaseImportError("The ZIP directory is invalid or exceeds the metadata or file limit.")
    with zipfile.ZipFile(stream) as zipped:
        seen = set()
        entries = []
        count = 0
        total = 0
        for info in zipped.infolist():
            if len(seen) >= MAX_FILES:
                raise ReleaseImportError("The ZIP exceeds the file limit.")
            path = _archive_path(info.orig_filename.removesuffix("/"), seen)
            mode = info.external_attr >> 16
            expected_type = stat.S_IFDIR if info.is_dir() else stat.S_IFREG
            if stat.S_IFMT(mode) not in {0, expected_type} or info.flag_bits & 1:
                raise ReleaseImportError("The ZIP contains links, special files or encrypted files.")
            if info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
                raise ReleaseImportError("Use stored or deflated ZIP compression.")
            if not info.is_dir():
                count += 1
                total += info.file_size
                if count > max_files or total > max_bytes:
                    raise ReleaseImportError("The unpacked ZIP exceeds the artifact file or size limit.")
            entries.append((info, path))
        yield zipped, entries, count, total


def extract_zip(archive: Path, destination: Path, *, max_files: int = MAX_FILES,
                max_bytes: int = MAX_BYTES) -> tuple[int, int]:
    with archive.open("rb") as stream, release_zip_entries(
        stream, max_files=max_files, max_bytes=max_bytes
    ) as (zipped, entries, count, total):
        for info, path in entries:
            output = destination / path
            if info.is_dir():
                output.mkdir(mode=0o700, parents=True, exist_ok=True)
            else:
                try:
                    with zipped.open(info) as source:
                        _extract_file(source, output, info.external_attr >> 16)
                except zlib.error:
                    raise ReleaseImportError("The ZIP contains invalid compressed data.") from None
        return count, total


class _ReleaseTarInfo(tarfile.TarInfo):
    @classmethod
    def fromtarfile(cls, archive):
        # TarFile.next normally treats a bad header after a valid member as
        # end-of-archive. A partial depot must never pass as complete.
        try:
            return super().fromtarfile(archive)
        except tarfile.EOFHeaderError:
            raise
        except tarfile.HeaderError:
            raise ReleaseImportError("The tar archive contains an invalid or truncated header.") from None

    def _proc_member(self, archive):
        # tarfile parses extension payloads before returning a member. Keep
        # allocations bounded and exclude sparse/PAX metadata and links.
        if self.type == tarfile.GNUTYPE_LONGNAME:
            if not 0 < self.size <= 1025 or getattr(archive, "reading_long_name", False):
                raise ReleaseImportError("Invalid GNU tar long name.")
            archive.reading_long_name = True
            try:
                return super()._proc_member(archive)
            finally:
                archive.reading_long_name = False
        if self.type not in {tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE}:
            raise ReleaseImportError("Use a GNU or ustar archive with regular files and directories.")
        if self.size < 0 or (self.isdir() and self.size):
            raise ReleaseImportError("Invalid tar member size.")
        return super()._proc_member(archive)


def read_release_tar(stream, *, destination: Path | None = None, max_files: int = MAX_FILES,
                     max_bytes: int = MAX_BYTES,
                     inspect_file: Callable | None = None) -> tuple[set[str], set[str], int]:
    """Inspect the same bounded tar stream for offline review and optional extraction."""
    seen: set[str] = set()
    files: set[str] = set()
    has_root = False
    total = 0
    try:
        with gzip.GzipFile(fileobj=stream, mode="rb") as decoded, tarfile.open(
            fileobj=decoded, mode="r|", tarinfo=_ReleaseTarInfo
        ) as packed:
            for member in packed:
                if len(seen) >= MAX_FILES:
                    raise ReleaseImportError("The tar archive exceeds the file limit.")
                if member.isdir() and member.name.rstrip("/") == "." and not has_root:
                    has_root = True
                    continue
                path = _archive_path(member.name.removeprefix("./").removesuffix("/"), seen)
                if member.isdir():
                    if destination is not None:
                        (destination / path).mkdir(mode=0o700, parents=True, exist_ok=True)
                    continue
                files.add(path)
                total += member.size
                if len(files) > max_files or total > max_bytes:
                    raise ReleaseImportError("The unpacked tar archive exceeds the artifact file or size limit.")
                if destination is not None:
                    with packed.extractfile(member) as source:
                        _extract_file(source, destination / path, member.mode)
                elif inspect_file is not None:
                    inspect_file(path, member.size, partial(packed.extractfile, member))
            # Reach the gzip trailer for CRC and truncation checks. Bound extra padding.
            padding = packed.fileobj.read(1024 * 1024)
            if len(padding) == 1024 * 1024 or padding.strip(b"\0"):
                raise ReleaseImportError("The tar archive has unexpected trailing data.")
    except (tarfile.TarError, EOFError, gzip.BadGzipFile, zlib.error):
        raise ReleaseImportError("The GitHub tar archive could not be unpacked.") from None
    return seen, files, total


def extract_release_archive(archive: Path, destination: Path, name: str, *, max_files: int = MAX_FILES,
                            max_bytes: int = MAX_BYTES) -> tuple[int, int]:
    if name.lower().endswith(".zip"):
        return extract_zip(archive, destination, max_files=max_files, max_bytes=max_bytes)
    with archive.open("rb") as stream:
        _, files, total = read_release_tar(stream, destination=destination, max_files=max_files, max_bytes=max_bytes)
    return len(files), total
