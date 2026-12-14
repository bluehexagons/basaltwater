"""Shared helpers for GitHub release-backed service installs."""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import stat
import tempfile
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from lib.atomic_io import _fsync_directory, fsync_tree, parse_json, read_json_file, rename_path_durable, write_json_atomic
from lib.operation_state import OperationStateStore
from lib.remote_utils import run
from lib.state_read import StateReadError
from lib.update_policy import order_preferred_github_releases
from lib.validation import validate_filesystem_path, validate_no_control_characters


_RELEASE_TAG_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$")
_SHA256_DIGEST_PATTERN = re.compile(r"^sha256:([0-9a-fA-F]{64})$")
RELEASE_PAGE_SIZE = 20


@dataclass
class _ReleaseChecks:
    pages: dict[str, list[dict]]
    retry_at: float = 0


_checks: ContextVar[_ReleaseChecks | None] = ContextVar("release_checks", default=None)


@contextmanager
def setup_release_pages(pages: dict[str, list[dict]]):
    """Share successful lookups and anonymous backoff only within one run."""
    token = _checks.set(_ReleaseChecks(pages.copy()))
    try:
        yield
    finally:
        _checks.reset(token)


def validate_release_tag(value: str) -> str:
    """Return a release tag that is safe as metadata and a path component."""
    if not isinstance(value, str) or not _RELEASE_TAG_PATTERN.fullmatch(value):
        raise ValueError(f"Invalid release tag: {value}")
    validate_no_control_characters(value, "release tag")
    return value


def validate_release_download_url(value: str) -> str:
    """Require an HTTPS release asset URL without embedded credentials."""
    if not isinstance(value, str) or not value:
        raise ValueError("Release download URL must be a non-empty string")
    validate_no_control_characters(value, "release download URL")
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("Release download URL must use HTTPS")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Release download URL must not embed credentials")
    return value


def validate_release_sha256_digest(value: str) -> str:
    """Return the normalized hexadecimal value of a GitHub asset SHA-256."""
    if not isinstance(value, str):
        raise ValueError("Release asset digest must be a sha256 value")
    match = _SHA256_DIGEST_PATTERN.fullmatch(value)
    if not match:
        raise ValueError(
            "Release asset digest must be sha256 followed by 64 hexadecimal characters"
        )
    return match.group(1).lower()


def detect_release_arch() -> str:
    """Return the GitHub release architecture suffix for this machine."""
    result = run("uname -m", capture_output=True)
    arch = (result.stdout or "").strip()
    if not arch:
        raise RuntimeError("Could not detect release architecture")
    arch_map = {
        "x86_64": "amd64",
        "amd64": "amd64",
        "aarch64": "arm64",
        "arm64": "arm64",
    }
    try:
        return arch_map[arch]
    except KeyError as exc:
        raise RuntimeError(f"Unsupported release architecture: {arch}") from exc


class GitHubReleaseUnavailable(RuntimeError):
    """Release discovery was temporarily unavailable before asset selection."""


class GitHubRateLimit(GitHubReleaseUnavailable):
    def __init__(self, message: str, retry_at: float):
        super().__init__(message)
        self.retry_at = retry_at


def check_github_rate_limit(repo: str, status: str, remaining: str, reset: str, retry_after: str, body: str) -> None:
    """Recognize primary and secondary limits without logging provider content."""
    if status not in {"403", "429"}:
        return
    delay = int(retry_after) if re.fullmatch(r"[0-9]{1,8}", retry_after) else 0
    if status == "403" and remaining != "0" and not delay:
        try:
            error = parse_json(body)
        except ValueError:
            return
        detail = error.get("message") if isinstance(error, dict) else None
        if not isinstance(detail, str) or not re.search(
            r"\b(?:exceeded (?:a |the )?(?:secondary |API )?rate limit|(?:secondary |API )?rate limit exceeded)\b",
            detail, re.I,
        ):
            return
    message = f"Failed to fetch {repo} release data from GitHub (HTTP {status}) GitHub API rate limit reached"
    now = time.time()
    if remaining == "0" and re.fullmatch(r"[0-9]{10}", reset):
        when = datetime.fromtimestamp(int(reset), timezone.utc)
        message += f". Quota resets at {when:%Y-%m-%d %H:%M:%S} UTC"
        retry_at = max(int(reset), now + delay)
    else:
        delay = delay or 60
        message += f". Retry in {delay} seconds"
        retry_at = now + delay
    raise GitHubRateLimit(message, retry_at)


def _request_releases(repo: str, api_url: str) -> str:
    # Keep status separate from the JSON. Never echo response bodies, proxy
    # diagnostics or arbitrary header values into setup reports.
    result = run(
        ["curl", "-q", "-s", "--fail-with-body", "--connect-timeout", "5", "--max-time", "15",
         "--write-out", "%{stderr}%{http_code}:%header{x-ratelimit-remaining}:"
                        "%header{x-ratelimit-reset}:%header{retry-after}", api_url],
        check=False,
        capture_output=True,
        display_cmd=f"curl -s --fail-with-body {api_url}",
    )
    status, _, headers = (result.stderr or "").partition(":")
    remaining, _, headers = headers.partition(":")
    reset, _, retry_after = headers.partition(":")
    message = f"Failed to fetch {repo} release data from GitHub"
    if result.returncode == 22 and re.fullmatch(r"[45][0-9]{2}", status):
        message += f" (HTTP {status})"
        check_github_rate_limit(repo, status, remaining, reset, retry_after, result.stdout or "")
        if status == "408" or status.startswith("5"):
            if retry_after:
                raise GitHubReleaseUnavailable(f"{message} GitHub requested a later retry")
            raise ConnectionError(message)
        raise RuntimeError(message)
    if result.returncode:
        message += f" (curl exit {result.returncode})"
        if result.returncode in {5, 6, 7, 16, 18, 28, 52, 55, 56, 92}:
            raise ConnectionError(message)
        raise RuntimeError(message)
    if status and status != "200" and re.fullmatch(r"[0-9]{3}", status):
        raise RuntimeError(f"{message} (HTTP {status})")
    if not result.stdout:
        raise RuntimeError(f"{message} (empty response)")
    return result.stdout


def fetch_github_releases(repo: str, *, per_page: int = RELEASE_PAGE_SIZE) -> list[Mapping[str, Any]]:
    """Retry short network interruptions without retrying a rate limit."""
    checks = _checks.get()
    if checks is not None:
        if per_page == RELEASE_PAGE_SIZE and repo in checks.pages:
            return checks.pages[repo]
        if time.time() < checks.retry_at:
            when = datetime.fromtimestamp(checks.retry_at, timezone.utc)
            raise GitHubRateLimit(f"GitHub API rate limit reached. Retry after {when:%Y-%m-%d %H:%M:%S} UTC",
                                  checks.retry_at)
    api_url = f"https://api.github.com/repos/{repo}/releases?per_page={per_page}"
    for attempt in range(3):
        try:
            body = _request_releases(repo, api_url)
            break
        except GitHubRateLimit as exc:
            if checks is not None:
                checks.retry_at = exc.retry_at
            raise
        except ConnectionError as exc:
            if attempt == 2:
                raise GitHubReleaseUnavailable(f"{exc} after 3 attempts") from exc
            time.sleep(2 ** attempt)
    try:
        payload = parse_json(body)
    except ValueError:
        raise RuntimeError(f"Failed to parse {repo} release data") from None
    if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
        raise RuntimeError(f"Unexpected {repo} release response payload")
    if checks is not None and per_page == RELEASE_PAGE_SIZE:
        checks.pages[repo] = payload
    return payload


def fetch_preferred_verified_github_release_asset(
    repo: str,
    *,
    asset_matches: Callable[[str, str], bool],
    missing_asset_description: str,
    per_page: int = RELEASE_PAGE_SIZE,
    release_version: Callable[[str], tuple[int, ...]] | None = None,
) -> tuple[str, str, str]:
    """Fetch a preferred release asset with its publisher-provided SHA-256."""
    releases = order_preferred_github_releases(
        _rank_releases(fetch_github_releases(repo, per_page=per_page), release_version)
    )
    for release in releases:
        tag_name = release.get("tag_name")
        assets = release.get("assets")
        if not isinstance(tag_name, str) or not isinstance(assets, list):
            continue
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            asset_name = asset.get("name")
            download_url = asset.get("browser_download_url")
            digest = asset.get("digest")
            if not (
                isinstance(asset_name, str)
                and isinstance(download_url, str)
                and isinstance(digest, str)
                and asset_matches(tag_name, asset_name)
            ):
                continue
            try:
                return (
                    validate_release_tag(tag_name),
                    validate_release_download_url(download_url),
                    validate_release_sha256_digest(digest),
                )
            except ValueError:
                continue
    raise RuntimeError(
        f"{missing_asset_description}; a publisher-provided SHA-256 is required"
    )


def fetch_latest_verified_github_release_asset(
    repo: str,
    *,
    asset_matches: Callable[[str, str], bool],
    missing_asset_description: str,
    per_page: int = RELEASE_PAGE_SIZE,
    release_version: Callable[[str], tuple[int, ...]] | None = None,
) -> tuple[str, str, str]:
    """Fetch the newest stable release asset and its publisher SHA-256."""
    releases = _rank_releases(fetch_github_releases(repo, per_page=per_page), release_version)
    for release in releases:
        if bool(release.get("draft")) or bool(release.get("prerelease")):
            continue
        tag_name = release.get("tag_name")
        assets = release.get("assets")
        if not isinstance(tag_name, str) or not isinstance(assets, list):
            continue
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            asset_name = asset.get("name")
            if not isinstance(asset_name, str) or not asset_matches(tag_name, asset_name):
                continue
            try:
                return (
                    validate_release_tag(tag_name),
                    validate_release_download_url(asset.get("browser_download_url")),
                    validate_release_sha256_digest(asset.get("digest")),
                )
            except ValueError as exc:
                raise RuntimeError(f"Invalid release asset metadata for {asset_name}: {exc}") from exc
    raise RuntimeError(
        f"{missing_asset_description}; a publisher-provided SHA-256 is required"
    )


def _rank_releases(
    releases: list[Mapping[str, Any]],
    release_version: Callable[[str], tuple[int, ...]] | None,
) -> list[Mapping[str, Any]]:
    """Prefer version order for projects that publish parallel release lines."""
    if release_version is None:
        return releases
    return sorted(releases, key=lambda release: release_version(str(release.get("tag_name"))), reverse=True)


def load_json_state(
    path: str,
    *,
    read_error_label: str,
    invalid_state_message: str,
) -> dict[str, Any]:
    """Return fresh state only when the file is missing; retain invalid evidence."""
    try:
        payload = read_json_file(path)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise StateReadError(path, f"failed to read {read_error_label}") from exc
    if not isinstance(payload, dict) or not payload:
        raise StateReadError(path, invalid_state_message)
    return payload


def write_json_state(path: str, payload: Mapping[str, Any], *, mode: int | None = None) -> None:
    """Persist a JSON state mapping."""
    write_json_atomic(path, payload, mode=mode or 0o600, sort_keys=True)


def install_binary_release(
    *,
    binary_name: str,
    binary_path: str,
    tag_name: str,
    download_url: str,
    sha256: str,
    state_path: str,
) -> str:
    """Verify the release bytes on install and reuse, including legacy tag-only state."""
    validate_no_control_characters(binary_name, "release binary name")
    if (
        not binary_name
        or os.path.basename(binary_name) != binary_name
        or binary_name in {".", ".."}
    ):
        raise ValueError(f"Invalid release binary name: {binary_name}")
    validate_filesystem_path(binary_path, must_exist=False)
    validate_filesystem_path(state_path, must_exist=False)
    tag_name = validate_release_tag(tag_name)
    download_url = validate_release_download_url(download_url)
    sha256 = validate_release_sha256_digest(f"sha256:{sha256}")
    binary_path, state_path = os.path.abspath(binary_path), os.path.abspath(state_path)
    with OperationStateStore(state_path + ".operation.json").ownership() as operation:
        _recover_binary_release(operation, binary_path, state_path)
        return _install_binary_release(operation, binary_name, binary_path, state_path,
                                       {"tag_name": tag_name, "sha256": sha256}, download_url)


def _release_state(state_path: str) -> dict[str, Any]:
    state = load_json_state(state_path, read_error_label="release metadata",
                            invalid_state_message="Invalid release metadata")
    if state:
        try:
            validate_release_tag(state.get("tag_name"))
            if "sha256" in state:
                validate_release_sha256_digest(f"sha256:{state['sha256']}")
        except ValueError as exc:
            raise StateReadError(state_path, "invalid installed release metadata") from exc
    return state


def _binary_digest_if_present(path: str) -> str | None:
    try:
        return _verify_binary(path, None)
    except FileNotFoundError:
        return None


def _recover_binary_release(operation: OperationStateStore, binary_path: str, state_path: str) -> None:
    pending = operation.load()
    if pending is None:
        return
    receipt = pending.context.get("receipt")
    old_digest = pending.context.get("previous_digest")
    temporary = pending.context.get("workspace")
    if (pending.operation_type != "binary_release" or pending.resource != binary_path
            or pending.phase != "replace" or not isinstance(receipt, dict)
            or set(receipt) != {"tag_name", "sha256"} or not isinstance(temporary, str)
            or os.path.dirname(temporary) != os.path.dirname(binary_path)
            or not os.path.basename(temporary).startswith(".basaltwater-release-")):
        raise RuntimeError(f"Invalid release recovery record: {operation.path}")
    validate_release_tag(receipt["tag_name"])
    candidate_digest = validate_release_sha256_digest(f"sha256:{receipt['sha256']}")
    if old_digest is not None:
        validate_release_sha256_digest(f"sha256:{old_digest}")
    state = _release_state(state_path)
    previous = pending.context.get("previous_state")
    observed = _binary_digest_if_present(binary_path)
    if observed == candidate_digest and state in (previous, receipt):
        write_json_state(state_path, receipt)
        outcome = "succeeded"
    elif state == previous and observed in (None, old_digest):
        if observed is None and old_digest is not None:
            backup = os.path.join(temporary, "previous")
            _verify_binary(backup, old_digest)
            rename_path_durable(backup, binary_path)
        outcome = "rolled_back"
    else:
        raise RuntimeError(f"Binary or receipt changed during release recovery: {operation.path}")
    operation.complete(pending.operation_id, outcome=outcome, keep_ownership=True)
    if os.path.isdir(temporary):
        shutil.rmtree(temporary)


def _install_binary_release(operation: OperationStateStore, binary_name: str, binary_path: str,
                            state_path: str, receipt: dict[str, str], download_url: str) -> str:
    tag_name, sha256 = receipt["tag_name"], receipt["sha256"]
    state = _release_state(state_path)
    if state.get("tag_name") == tag_name:
        recorded = state.get("sha256")
        if recorded is not None and recorded.lower() != sha256:
            raise RuntimeError(f"Publisher SHA-256 changed for {binary_name} {tag_name}")
        try:
            _verify_binary(binary_path, sha256)
        except FileNotFoundError:
            pass  # Reinstall missing bytes after checking the recorded digest.
        else:
            if state != receipt:
                write_json_state(state_path, receipt)
            print(f"  ✓ Verified {binary_name} ({tag_name})")
            return tag_name

    print(f"  Downloading {binary_name} ({tag_name})...")
    # Staging on the destination filesystem permits atomic replacement.
    temporary_dir = tempfile.mkdtemp(prefix=".basaltwater-release-", dir=os.path.dirname(binary_path))
    try:
        tmp_path = os.path.join(temporary_dir, "candidate")
        download_result = run(
            "curl -fL --proto '=https' --proto-redir '=https' "
            f"-o {shlex.quote(tmp_path)} {shlex.quote(download_url)}",
            check=True,
            display_cmd=(
                "curl -fL --proto '=https' --proto-redir '=https' "
                f"-o {tmp_path} <release URL>"
            ),
        )
        if download_result.returncode != 0:
            raise RuntimeError(f"Failed to download {binary_name} {tag_name}")
        _verify_binary(tmp_path, sha256, prepare_install=True)
        old_digest = _binary_digest_if_present(binary_path)
        if old_digest is not None:
            backup = os.path.join(temporary_dir, "previous")
            os.link(binary_path, backup, follow_symlinks=False)
            _verify_binary(backup, old_digest)
        fsync_tree(temporary_dir)
        _fsync_directory(os.path.dirname(temporary_dir))
        pending = operation.begin("binary_release", binary_path, "replace", context={
            "workspace": temporary_dir, "previous_digest": old_digest, "previous_state": state, "receipt": receipt,
        })
        rename_path_durable(tmp_path, binary_path)
        write_json_state(state_path, receipt)
        operation.complete(pending.operation_id, keep_ownership=True)
    finally:
        if not os.path.lexists(operation.path):
            shutil.rmtree(temporary_dir)
    print(f"  ✓ Installed {binary_path} ({tag_name})")
    return tag_name


def _verify_binary(path: str, sha256: str | None, *, prepare_install: bool = False) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RuntimeError("Release binary must be a regular file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            observed = hashlib.file_digest(stream, "sha256").hexdigest()
        if sha256 is not None and observed != sha256:
            raise RuntimeError(f"SHA-256 mismatch for {os.path.basename(path)}")
        if prepare_install:
            os.fchmod(fd, 0o755)
            os.fsync(fd)
        return observed
    finally:
        os.close(fd)
