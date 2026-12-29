"""Zero-edit temporary pacman --config mirror fallback for CachyOS updates."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
import glob
import http.client
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import tempfile
import time
from typing import Callable, Iterator
import urllib.error
import urllib.parse
import urllib.request

from lib.atomic_io import write_text_atomic
from lib.package_update_errors import PackageUpdateFailure, untranslated_environment
from lib.remote_utils import CommandTimeoutError, is_dry_run, run
from lib.validation import validate_filesystem_path


DEFAULT_PACMAN_CONF = "/etc/pacman.conf"
DEFAULT_GPG_DIR = "/etc/pacman.d/gnupg"
HEAD_TIMEOUT_SECONDS = 5.0
DOWNLOAD_TIMEOUT_SECONDS = 15.0
GPG_VERIFY_TIMEOUT_SECONDS = 15.0
MAX_CONFIG_BYTES = 256 * 1024
MAX_MIRRORLIST_BYTES = 512 * 1024
MAX_DB_BYTES = 24 * 1024 * 1024
MAX_SIG_BYTES = 64 * 1024
MAX_CANDIDATES_PER_REPO = 8
MAX_AGE_SKEW_SECONDS = 300
MAX_LAST_MODIFIED_SKEW_SECONDS = 3600
_MAX_REDIRECTS = 3
_PROBE_USER_AGENT = "pacman/7.1.0"
_REPO_NAME_PATTERN = re.compile(r"^[A-Za-z0-9@_+.-]{1,64}$")
_SAFE_HOSTS = re.compile(r"^[A-Za-z0-9._:\[\]-]{1,255}$")


@dataclass(frozen=True)
class PacmanRepoConfig:
    """One parsed repository block from pacman.conf."""

    name: str
    servers: tuple[str, ...]
    includes: tuple[str, ...]
    sig_level: str | None = None


@dataclass(frozen=True)
class PacmanConfig:
    """Parsed read-only view of pacman.conf and its configured mirrors."""

    path: str
    raw_lines: tuple[str, ...]
    architecture: str
    gpg_dir: str
    repos: tuple[PacmanRepoConfig, ...]
    include_servers: dict[str, tuple[str, ...]]


@dataclass(frozen=True)
class MirrorProbeResult:
    """Result of checking one mirror URL for one repository."""

    repo: str
    server_template: str
    host: str
    ok: bool
    reason: str
    signed: bool = False
    verified_gpg: bool = False


@dataclass(frozen=True)
class FallbackSelection:
    """Verified mirror-fallback plan built strictly from existing mirrorlists."""

    skipped_hosts: tuple[str, ...]
    selected_hosts: dict[str, str]
    verified_repos: tuple[str, ...]
    probes: tuple[MirrorProbeResult, ...]
    needs_fallback: bool
    unresolved_repos: tuple[str, ...] = ()
    fallback_hosts: tuple[str, ...] = ()


@dataclass(frozen=True)
class TempPacmanConfig:
    """Materialized temporary pacman.conf referencing filtered mirrorlists."""

    config_path: str
    selection: FallbackSelection


class _SafeHttpRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Permit bounded HTTP/HTTPS redirects only; refuse file:// or other schemes."""

    def __init__(self, max_redirects: int = _MAX_REDIRECTS) -> None:
        super().__init__()
        self._max_redirects = max_redirects

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urllib.parse.urlsplit(newurl)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            raise urllib.error.HTTPError(newurl, code, "Blocked unsafe redirect scheme", headers, fp)
        count = getattr(req, "_basaltwater_redirects", 0) + 1
        if count > self._max_redirects:
            raise urllib.error.HTTPError(newurl, code, "Too many redirects", headers, fp)
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            redirected._basaltwater_redirects = count  # type: ignore[attr-defined]
        return redirected


def _read_bounded_system_file(path: str, *, max_bytes: int, require_root_owned: bool) -> str:
    validate_filesystem_path(path, must_exist=True)
    target = Path(path)
    if target.is_symlink():
        raise ValueError(f"Refusing symlinked pacman configuration file: {path}")
    info = target.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Expected regular pacman configuration file: {path}")
    if require_root_owned and (info.st_uid != 0 or info.st_mode & 0o022):
        raise ValueError(f"Pacman configuration file must be root-owned and not writable by others: {path}")
    if info.st_size > max_bytes:
        raise ValueError(f"Pacman configuration file exceeds size limit: {path}")
    return target.read_text(encoding="utf-8", errors="replace")


def _extract_server_host(url: str) -> str | None:
    try:
        parsed = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return None
    host = parsed.hostname.lower()
    if not _SAFE_HOSTS.fullmatch(host):
        return None
    return host


def expand_mirror_url(template: str, *, repo: str, arch: str) -> str:
    """Expand pacman's $repo and $arch placeholders for a server entry."""
    return template.strip().replace("$repo", repo).replace("$arch", arch).rstrip("/")


def _parse_directive(line: str) -> tuple[str, str] | None:
    stripped = line.split("#", 1)[0].strip()
    if not stripped or "=" not in stripped:
        return None
    key, _, value = stripped.partition("=")
    return key.strip(), value.strip()


def load_pacman_config(
    config_path: str = DEFAULT_PACMAN_CONF,
    *,
    architecture: str | None = None,
    require_root_owned: bool = True,
) -> PacmanConfig:
    """Parse /etc/pacman.conf and its included mirrorlists without mutating them."""
    content = _read_bounded_system_file(
        config_path,
        max_bytes=MAX_CONFIG_BYTES,
        require_root_owned=require_root_owned,
    )
    raw_lines = tuple(content.splitlines(keepends=True))
    current_section: str | None = None
    configured_arch = "auto"
    gpg_dir = DEFAULT_GPG_DIR
    repo_order: list[str] = []
    repo_servers: dict[str, list[str]] = {}
    repo_includes: dict[str, list[str]] = {}
    repo_sig_levels: dict[str, str | None] = {}
    include_servers: dict[str, tuple[str, ...]] = {}

    for line in raw_lines:
        stripped = line.split("#", 1)[0].strip()
        if not stripped:
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1].strip()
            current_section = section
            if section != "options" and _REPO_NAME_PATTERN.fullmatch(section):
                if section not in repo_servers:
                    repo_order.append(section)
                    repo_servers[section] = []
                    repo_includes[section] = []
                    repo_sig_levels[section] = None
            continue
        directive = _parse_directive(line)
        if directive is None or current_section is None:
            continue
        key, value = directive
        if current_section == "options":
            if key == "Architecture" and value:
                configured_arch = value.split()[0]
            elif key == "GPGDir" and value:
                gpg_dir = value
        elif current_section in repo_servers:
            if key == "Server" and value:
                repo_servers[current_section].append(value)
            elif key == "Include" and value:
                repo_includes[current_section].append(value)
            elif key == "SigLevel" and value:
                repo_sig_levels[current_section] = value

    resolved_arch = architecture or (
        platform.machine() if configured_arch == "auto" else configured_arch
    )

    for section in repo_order:
        for pattern in repo_includes[section]:
            matched = sorted(glob.glob(pattern)) if any(ch in pattern for ch in "*?[") else [pattern]
            for include_path in matched:
                if include_path in include_servers:
                    continue
                if not os.path.exists(include_path):
                    include_servers[include_path] = ()
                    continue
                text = _read_bounded_system_file(
                    include_path,
                    max_bytes=MAX_MIRRORLIST_BYTES,
                    require_root_owned=require_root_owned,
                )
                servers: list[str] = []
                for include_line in text.splitlines():
                    parsed = _parse_directive(include_line)
                    if parsed and parsed[0] == "Server" and parsed[1]:
                        servers.append(parsed[1])
                include_servers[include_path] = tuple(servers)

    repos = tuple(
        PacmanRepoConfig(
            name=section,
            servers=tuple(repo_servers[section]),
            includes=tuple(repo_includes[section]),
            sig_level=repo_sig_levels[section],
        )
        for section in repo_order
    )
    return PacmanConfig(
        path=config_path,
        raw_lines=raw_lines,
        architecture=resolved_arch,
        gpg_dir=gpg_dir,
        repos=repos,
        include_servers=include_servers,
    )


def repo_server_list(pacman_config: PacmanConfig, repo: PacmanRepoConfig) -> list[str]:
    """Return all configured Server templates for a repo in pacman evaluation order."""
    servers = list(repo.servers)
    for pattern in repo.includes:
        matched = sorted(glob.glob(pattern)) if any(ch in pattern for ch in "*?[") else [pattern]
        for include_path in matched:
            servers.extend(pacman_config.include_servers.get(include_path, ()))
    return servers


def _parse_age_header(value: str | None) -> int | None:
    if not value:
        return None
    stripped = value.strip()
    if stripped.isdigit():
        return int(stripped)
    return None


def _parse_http_datetime(value: str | None) -> float | None:
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if parsed is None:
        return None
    return parsed.timestamp()


_SAFE_PROXY_ENV_VARS = (
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "SSL_CERT_FILE", "SSL_CERT_DIR",
)


def _curl_env() -> dict[str, str]:
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
    for name in _SAFE_PROXY_ENV_VARS:
        value = os.environ.get(name)
        if value:
            env[name] = value
    return env


def _parse_curl_headers(raw: str) -> tuple[int, dict[str, str]]:
    """Parse the final HTTP status and headers from curl --head output."""
    status: int | None = None
    headers: dict[str, str] = {}
    for line in raw.splitlines():
        cleaned = line.rstrip("\r")
        match = re.match(r"^HTTP/\S+\s+(\d{3})\b", cleaned)
        if match:
            status = int(match.group(1))
            headers = {}
            continue
        if status is not None and ":" in cleaned:
            key, _, value = cleaned.partition(":")
            headers[key.strip().lower()] = value.strip()
    if status is None:
        raise OSError("curl returned no HTTP status line")
    return status, headers


def _curl_head(url: str, *, timeout: float = HEAD_TIMEOUT_SECONDS) -> tuple[int, dict[str, str]]:
    curl = shutil.which("curl", path="/usr/bin:/bin")
    if not curl:
        return _http_head(url, timeout=timeout)
    cmd = [
        curl,
        "--silent",
        "--show-error",
        "--head",
        "--location",
        "--max-redirs",
        str(_MAX_REDIRECTS),
        "--proto",
        "=http,https",
        "--proto-redir",
        "=http,https",
        "--connect-timeout",
        f"{timeout:.1f}",
        "--max-time",
        f"{max(timeout * 2.0, timeout + 2.0):.1f}",
        "--user-agent",
        _PROBE_USER_AGENT,
        "--",
        url,
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=max(timeout * 2.0 + 2.0, timeout + 4.0),
            env=_curl_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError("Mirror HEAD request timed out") from exc
    if result.returncode != 0:
        raise OSError(f"curl HEAD failed with exit status {result.returncode}")
    return _parse_curl_headers(result.stdout)


def _curl_download_bounded(
    url: str,
    destination: Path,
    *,
    max_bytes: int,
    deadline: float,
) -> None:
    curl = shutil.which("curl", path="/usr/bin:/bin")
    if not curl:
        _http_download_bounded(url, destination, max_bytes=max_bytes, deadline=deadline)
        return
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Mirror download timed out before connecting")
    cmd = [
        curl,
        "--silent",
        "--show-error",
        "--fail",
        "--location",
        "--max-redirs",
        str(_MAX_REDIRECTS),
        "--proto",
        "=http,https",
        "--proto-redir",
        "=http,https",
        "--connect-timeout",
        f"{min(HEAD_TIMEOUT_SECONDS, remaining):.1f}",
        "--max-time",
        f"{max(1.0, remaining):.1f}",
        "--max-filesize",
        str(max_bytes),
        "--user-agent",
        _PROBE_USER_AGENT,
        "--",
        url,
    ]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=_curl_env(),
    )
    assert proc.stdout is not None
    total = 0
    try:
        with destination.open("wb") as handle:
            while True:
                if time.monotonic() > deadline:
                    proc.kill()
                    raise TimeoutError("Mirror download exceeded wall-clock budget")
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    proc.kill()
                    raise ValueError(f"Mirror response exceeded {max_bytes} bytes")
                handle.write(chunk)
        wait_left = max(1.0, deadline - time.monotonic())
        rc = proc.wait(timeout=wait_left)
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        proc.wait()
        raise TimeoutError("Mirror download timed out") from exc
    except BaseException:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        raise
    if rc != 0:
        raise OSError(f"curl download failed with exit status {rc}")


def _http_head(url: str, *, timeout: float = HEAD_TIMEOUT_SECONDS) -> tuple[int, dict[str, str]]:
    opener = urllib.request.build_opener(_SafeHttpRedirectHandler())
    request = urllib.request.Request(
        url,
        method="HEAD",
        headers={"User-Agent": _PROBE_USER_AGENT, "Connection": "close"},
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            headers = {key.lower(): value for key, value in response.headers.items()}
            return int(response.status), headers
    except urllib.error.HTTPError as exc:
        headers = {key.lower(): value for key, value in exc.headers.items()} if exc.headers else {}
        status = int(exc.code)
        exc.close()
        return status, headers


def _http_download_bounded(
    url: str,
    destination: Path,
    *,
    max_bytes: int,
    deadline: float,
) -> None:
    opener = urllib.request.build_opener(_SafeHttpRedirectHandler())
    request = urllib.request.Request(
        url,
        method="GET",
        headers={"User-Agent": _PROBE_USER_AGENT, "Connection": "close"},
    )
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Mirror download timed out before connecting")
    with opener.open(request, timeout=min(HEAD_TIMEOUT_SECONDS, remaining)) as response:
        if int(response.status) != 200:
            raise urllib.error.HTTPError(url, int(response.status), "Unexpected HTTP status", response.headers, None)
        total = 0
        with destination.open("wb") as handle:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Mirror download exceeded wall-clock budget")
                chunk = response.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"Mirror response exceeded {max_bytes} bytes")
                handle.write(chunk)


def _gpg_verify_files(db_path: Path, sig_path: Path, *, gpg_dir: str) -> bool:
    gpg = shutil.which("gpg", path="/usr/bin:/bin")
    if not gpg or not os.path.isdir(gpg_dir):
        return False
    result = subprocess.run(
        [
            gpg,
            "--homedir",
            gpg_dir,
            "--batch",
            "--no-permission-warning",
            "--verify",
            str(sig_path),
            str(db_path),
        ],
        capture_output=True,
        text=True,
        timeout=GPG_VERIFY_TIMEOUT_SECONDS,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
    )
    return result.returncode == 0


def _repo_disables_db_sig(sig_level: str | None) -> bool:
    if not sig_level:
        return False
    tokens = set(sig_level.split())
    return bool(tokens & {"Never", "DatabaseNever"})


def probe_mirror_for_repo(
    repo: str,
    server_template: str,
    *,
    arch: str,
    gpg_dir: str = DEFAULT_GPG_DIR,
    verify_gpg: bool = True,
    sig_level: str | None = None,
    head_fn: Callable[[str], tuple[int, dict[str, str]]] | None = None,
    download_fn: Callable[[str, Path, int, float], None] | None = None,
    gpg_verify_fn: Callable[[Path, Path, str], bool] | None = None,
) -> MirrorProbeResult:
    """Probe one configured mirror URL for a repository without modifying system state."""
    host = _extract_server_host(server_template)
    if host is None:
        return MirrorProbeResult(repo, server_template, "unknown", False, "unsupported_url")

    base_url = expand_mirror_url(server_template, repo=repo, arch=arch)
    db_url = f"{base_url}/{repo}.db"
    sig_url = f"{base_url}/{repo}.db.sig"

    do_head = head_fn or (lambda u: _curl_head(u, timeout=HEAD_TIMEOUT_SECONDS))
    do_download = download_fn or (
        lambda u, dest, cap, dl: _curl_download_bounded(u, dest, max_bytes=cap, deadline=dl)
    )
    do_verify = gpg_verify_fn or (lambda db, sig, gdir: _gpg_verify_files(db, sig, gpg_dir=gdir))

    try:
        db_status, db_headers = do_head(db_url)
    except (OSError, http.client.HTTPException, urllib.error.URLError, TimeoutError):
        return MirrorProbeResult(repo, server_template, host, False, "db_unreachable")
    if db_status != 200:
        return MirrorProbeResult(repo, server_template, host, False, f"db_http_{db_status}")

    if _repo_disables_db_sig(sig_level):
        return MirrorProbeResult(repo, server_template, host, True, "db_sig_disabled_ok", signed=False)

    try:
        sig_status, sig_headers = do_head(sig_url)
    except (OSError, http.client.HTTPException, urllib.error.URLError, TimeoutError):
        return MirrorProbeResult(repo, server_template, host, False, "sig_unreachable")

    if sig_status == 404:
        return MirrorProbeResult(repo, server_template, host, True, "unsigned_db_ok", signed=False)
    if sig_status != 200:
        return MirrorProbeResult(repo, server_template, host, False, f"sig_http_{sig_status}", signed=True)

    db_mtime = _parse_http_datetime(db_headers.get("last-modified"))
    sig_mtime = _parse_http_datetime(sig_headers.get("last-modified"))
    if db_mtime is not None and sig_mtime is not None and abs(db_mtime - sig_mtime) > MAX_LAST_MODIFIED_SKEW_SECONDS:
        return MirrorProbeResult(repo, server_template, host, False, "last_modified_skew", signed=True)

    if not verify_gpg:
        if db_mtime is None or sig_mtime is None:
            db_age = _parse_age_header(db_headers.get("age"))
            sig_age = _parse_age_header(sig_headers.get("age"))
            if db_age is not None and sig_age is not None and abs(db_age - sig_age) > MAX_AGE_SKEW_SECONDS:
                return MirrorProbeResult(repo, server_template, host, False, "cache_age_skew", signed=True)
        return MirrorProbeResult(repo, server_template, host, True, "headers_ok", signed=True)

    with tempfile.TemporaryDirectory(prefix="basaltwater-mirror-probe-") as probe_dir:
        os.chmod(probe_dir, 0o700)
        db_file = Path(probe_dir) / f"{repo}.db"
        sig_file = Path(probe_dir) / f"{repo}.db.sig"
        deadline = time.monotonic() + DOWNLOAD_TIMEOUT_SECONDS
        try:
            do_download(db_url, db_file, MAX_DB_BYTES, deadline)
            do_download(sig_url, sig_file, MAX_SIG_BYTES, deadline)
        except (OSError, ValueError, http.client.HTTPException, urllib.error.URLError, TimeoutError):
            return MirrorProbeResult(repo, server_template, host, False, "download_failed", signed=True)
        try:
            valid = do_verify(db_file, sig_file, gpg_dir)
        except (OSError, subprocess.SubprocessError):
            return MirrorProbeResult(repo, server_template, host, False, "gpg_error", signed=True)
        if not valid:
            return MirrorProbeResult(repo, server_template, host, False, "bad_signature", signed=True)
    return MirrorProbeResult(
        repo, server_template, host, True, "gpg_verified", signed=True, verified_gpg=True,
    )


def _target_repos_for_check(
    pacman_config: PacmanConfig,
    *,
    affected_repos: tuple[str, ...] = (),
) -> list[PacmanRepoConfig]:
    """Choose repos to verify, expanding from affected repos to sibling CachyOS repos."""
    if not affected_repos:
        return list(pacman_config.repos)

    affected_set = set(affected_repos)
    # Any repo that shares an Include file or top mirror host with an affected
    # repo is likely broken by the same mirror (for example mirror6.krfoss.org
    # sits #1 in both cachyos-v3-mirrorlist and cachyos-mirrorlist).
    affected_includes: set[str] = set()
    affected_top_hosts: set[str] = set()
    for repo in pacman_config.repos:
        if repo.name in affected_set:
            affected_includes.update(repo.includes)
            servers = repo_server_list(pacman_config, repo)
            if servers:
                top_host = _extract_server_host(servers[0])
                if top_host:
                    affected_top_hosts.add(top_host)

    selected: list[PacmanRepoConfig] = []
    # Check explicitly affected repos first so broken hosts are discovered immediately.
    for repo in pacman_config.repos:
        if repo.name in affected_set:
            selected.append(repo)
    for repo in pacman_config.repos:
        if repo.name in affected_set:
            continue
        servers = repo_server_list(pacman_config, repo)
        top_host = _extract_server_host(servers[0]) if servers else None
        if (
            affected_includes.intersection(repo.includes)
            or (top_host is not None and top_host in affected_top_hosts)
        ):
            selected.append(repo)
    return selected


def select_healthy_mirrors(
    pacman_config: PacmanConfig,
    *,
    affected_repos: tuple[str, ...] = (),
    verify_gpg: bool = True,
    max_candidates: int = MAX_CANDIDATES_PER_REPO,
    probe_fn: Callable[..., MirrorProbeResult] | None = None,
    on_probe: Callable[[MirrorProbeResult], None] | None = None,
) -> FallbackSelection:
    """Probe existing configured mirrors and identify broken hosts + verified fallbacks."""
    do_probe = probe_fn or probe_mirror_for_repo
    targets = _target_repos_for_check(pacman_config, affected_repos=affected_repos)
    repo_servers_map: dict[str, list[str]] = {}
    repo_first_host: dict[str, str | None] = {}
    for repo in targets:
        servers = [
            template
            for template in repo_server_list(pacman_config, repo)
            if _extract_server_host(template) is not None
        ]
        if servers:
            repo_servers_map[repo.name] = servers
            repo_first_host[repo.name] = _extract_server_host(servers[0])

    skipped_hosts: list[str] = []
    selected_hosts: dict[str, str] = {}
    unresolved_set: set[str] = set()
    probes: list[MirrorProbeResult] = []
    probe_cache: dict[tuple[str, str], MirrorProbeResult] = {}

    def verify_repo(repo: PacmanRepoConfig) -> None:
        servers = repo_servers_map.get(repo.name)
        if not servers:
            return
        candidate_servers = servers[:1] if max_candidates == 1 else servers
        chosen: MirrorProbeResult | None = None
        attempted = 0
        seen_hosts: set[str] = set()
        for template in candidate_servers:
            host = _extract_server_host(template)
            if host is None or host in seen_hosts:
                continue
            seen_hosts.add(host)
            if host in skipped_hosts:
                continue
            cache_key = (repo.name, host)
            if cache_key in probe_cache:
                result = probe_cache[cache_key]
            else:
                if attempted >= max_candidates:
                    break
                attempted += 1
                probe_kwargs: dict[str, object] = {
                    "arch": pacman_config.architecture,
                    "gpg_dir": pacman_config.gpg_dir,
                    "verify_gpg": verify_gpg,
                }
                if probe_fn is None and repo.sig_level is not None:
                    probe_kwargs["sig_level"] = repo.sig_level
                result = do_probe(repo.name, template, **probe_kwargs)
                probe_cache[cache_key] = result
                probes.append(result)
                if on_probe is not None:
                    on_probe(result)
            if result.ok:
                chosen = result
                break
            if host not in skipped_hosts:
                skipped_hosts.append(host)
        if chosen is not None:
            selected_hosts[repo.name] = chosen.host
            unresolved_set.discard(repo.name)
        else:
            selected_hosts.pop(repo.name, None)
            unresolved_set.add(repo.name)

    for repo in targets:
        verify_repo(repo)

    # If a later repo invalidated a mirror host already selected by an earlier
    # repo (for example mirror6 passing cachyos-v3 before failing cachyos-extra-v3),
    # re-verify those earlier repos against non-skipped mirrors so every repo in
    # selected_hosts is genuinely verified and never references a skipped host.
    for _ in range(len(targets)):
        invalidated = [
            repo for repo in targets
            if repo.name in selected_hosts and selected_hosts[repo.name] in skipped_hosts
        ]
        if not invalidated:
            break
        for repo in invalidated:
            verify_repo(repo)

    verified_repos = tuple(
        repo.name for repo in targets if repo.name in selected_hosts
    )
    unresolved_repos = tuple(
        repo.name for repo in targets if repo.name in unresolved_set
    )
    needs_fallback = any(
        (
            repo.name in repo_first_host
            and repo_first_host[repo.name] is not None
            and (
                repo_first_host[repo.name] in skipped_hosts
                or (
                    repo.name in selected_hosts
                    and selected_hosts[repo.name] != repo_first_host[repo.name]
                )
            )
        )
        for repo in targets
    )

    fallback_hosts = tuple(
        dict.fromkeys(
            selected_hosts[repo.name]
            for repo in targets
            if repo.name in selected_hosts
            and repo.name in repo_first_host
            and repo_first_host[repo.name] is not None
            and selected_hosts[repo.name] != repo_first_host[repo.name]
        )
    )

    return FallbackSelection(
        skipped_hosts=tuple(skipped_hosts),
        selected_hosts=selected_hosts,
        verified_repos=verified_repos,
        probes=tuple(probes),
        needs_fallback=needs_fallback,
        unresolved_repos=unresolved_repos,
        fallback_hosts=fallback_hosts,
    )


def _rewrite_mirrorlist(
    servers: tuple[str, ...],
    *,
    skipped_hosts: set[str],
    preferred_host: str | None = None,
) -> list[str]:
    """Filter skipped hosts out of a mirrorlist while keeping original order."""
    retained: list[str] = []
    preferred: list[str] = []
    for template in servers:
        host = _extract_server_host(template)
        if host is not None and host in skipped_hosts:
            continue
        if preferred_host is not None and host == preferred_host:
            preferred.append(template)
        else:
            retained.append(template)
    return preferred + retained


@contextmanager
def temporary_fallback_pacman_config(
    pacman_config: PacmanConfig,
    selection: FallbackSelection,
) -> Iterator[TempPacmanConfig]:
    """Materialize a temporary pacman.conf + filtered mirrorlists, leaving /etc untouched."""
    skipped = set(selection.skipped_hosts)
    if not skipped:
        yield TempPacmanConfig(pacman_config.path, selection)
        return

    with tempfile.TemporaryDirectory(prefix="basaltwater-pacman-") as temp_dir:
        os.chmod(temp_dir, 0o700)
        root = Path(temp_dir)
        rewritten_includes: dict[tuple[str, str | None], str] = {}
        counter = 0

        def filtered_include_path(original_path: str, preferred_host: str | None) -> str | None:
            nonlocal counter
            servers = pacman_config.include_servers.get(original_path, ())
            filtered = _rewrite_mirrorlist(servers, skipped_hosts=skipped, preferred_host=preferred_host)
            if not filtered:
                return None
            key = (original_path, preferred_host)
            if key not in rewritten_includes:
                counter += 1
                safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(original_path).name)
                dest = root / f"{counter:02d}-{safe_name}"
                body = "# Temporary basaltwater mirrorlist; /etc/pacman.d/* was not modified.\n" + "".join(
                    f"Server = {entry}\n" for entry in filtered
                )
                write_text_atomic(str(dest), body, mode=0o600)
                rewritten_includes[key] = str(dest)
            return rewritten_includes[key]

        output_lines: list[str] = [
            "# Temporary basaltwater pacman configuration; /etc/pacman.conf was not modified.\n",
        ]
        current_section: str | None = None
        active_sources: dict[str, int] = {}
        original_sources: dict[str, int] = {}
        for line in pacman_config.raw_lines:
            stripped = line.split("#", 1)[0].strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                current_section = stripped[1:-1].strip()
                output_lines.append(line)
                continue
            directive = _parse_directive(line)
            if directive is None or current_section in (None, "options"):
                output_lines.append(line)
                continue
            key, value = directive
            preferred_host = selection.selected_hosts.get(current_section)
            if key == "Server":
                original_sources[current_section] = original_sources.get(current_section, 0) + 1
                host = _extract_server_host(value)
                if host is not None and host in skipped:
                    output_lines.append(f"# Skipped broken mirror by basaltwater fallback: {line}")
                    continue
                active_sources[current_section] = active_sources.get(current_section, 0) + 1
                output_lines.append(line)
            elif key == "Include":
                original_sources[current_section] = original_sources.get(current_section, 0) + 1
                matched = sorted(glob.glob(value)) if any(ch in value for ch in "*?[") else [value]
                replaced_any = False
                new_includes: list[str] = []
                for include_path in matched:
                    servers = pacman_config.include_servers.get(include_path, ())
                    contains_skipped = any(
                        (_extract_server_host(item) in skipped) for item in servers
                    )
                    if contains_skipped:
                        replacement = filtered_include_path(include_path, preferred_host)
                        if replacement is None:
                            raise RuntimeError(
                                f"All configured mirrors in {include_path} failed health verification"
                            )
                        new_includes.append(replacement)
                        replaced_any = True
                    else:
                        new_includes.append(include_path)
                if new_includes:
                    active_sources[current_section] = active_sources.get(current_section, 0) + len(new_includes)
                if replaced_any:
                    for item in new_includes:
                        output_lines.append(f"Include = {item}\n")
                else:
                    output_lines.append(line)
            else:
                output_lines.append(line)

        empty_repos = [
            repo for repo, count in original_sources.items()
            if count > 0 and active_sources.get(repo, 0) == 0
        ]
        if empty_repos:
            raise RuntimeError(
                "All configured mirrors failed health verification for: " + ", ".join(empty_repos)
            )

        conf_path = root / "pacman.conf"
        write_text_atomic(str(conf_path), "".join(output_lines), mode=0o600)
        yield TempPacmanConfig(str(conf_path), selection)


def can_retry_with_mirror_fallback(failure: PackageUpdateFailure) -> bool:
    """Return whether a pacman upgrade failure warrants trying another configured mirror."""
    return failure.manager == "pacman" and failure.category in {"mirror_signature", "mirror_network"}


def retry_pacman_upgrade_with_fallback(
    failure: PackageUpdateFailure,
    *,
    noconfirm: bool = True,
    config_path: str = DEFAULT_PACMAN_CONF,
) -> tuple[subprocess.CompletedProcess[str] | None, FallbackSelection | None]:
    """Probe existing mirrors and retry once via a temporary --config -Syyu.

    Never modifies /etc/pacman.conf or /etc/pacman.d/* and never weakens SigLevel.
    Returns ``(result, selection)``; ``result`` is ``None`` if no healthy fallback
    mirror could be verified from the existing mirrorlists.
    """
    if not can_retry_with_mirror_fallback(failure):
        return None, None
    try:
        pacman_config = load_pacman_config(config_path)
    except (OSError, ValueError) as exc:
        print(f"  Mirror fallback skipped: could not inspect {config_path} ({exc})", flush=True)
        return None, None

    print("  Probing other configured mirrors without modifying /etc/pacman.d/*...", flush=True)
    selection = select_healthy_mirrors(
        pacman_config,
        affected_repos=failure.affected,
        verify_gpg=True,
    )
    if not selection.skipped_hosts or selection.unresolved_repos or not selection.verified_repos:
        return None, selection

    skipped_text = ", ".join(selection.skipped_hosts)
    chosen_hosts = ", ".join(
        selection.fallback_hosts or tuple(dict.fromkeys(selection.selected_hosts.values()))
    )
    print(
        f"  Retrying full upgrade via temporary pacman config (skipping {skipped_text}; "
        f"verified fallback: {chosen_hosts}; /etc/pacman.conf and /etc/pacman.d/* unchanged)",
        flush=True,
    )
    base_cmd = ["pacman"] if os.geteuid() == 0 else ["sudo", "pacman"]
    with temporary_fallback_pacman_config(pacman_config, selection) as temp_config:
        command = [*base_cmd, "--config", temp_config.config_path, "-Syyu"]
        if noconfirm:
            command.append("--noconfirm")
        try:
            result = run(command, interactive=True, tee_output=True, check=False, env=untranslated_environment())
        except CommandTimeoutError:
            return subprocess.CompletedProcess(command, 124, "", "Operation timed out\n"), selection
    return result, selection


def run_standalone_cachyos_update(
    *,
    dry_run: bool = False,
    check_only: bool = False,
    noconfirm: bool = False,
    no_fallback: bool = False,
    config_path: str = DEFAULT_PACMAN_CONF,
) -> int:
    """Run a standalone CachyOS system upgrade with zero-edit mirror verification/fallback."""
    from lib.cachyos import _no_new_privs, is_cachyos
    from lib.package_update_errors import classify_pacman_failure

    if not is_cachyos():
        print("Error: cachyos-update requires a CachyOS host.")
        return 1
    if not shutil.which("pacman"):
        print("Error: pacman is not installed.")
        return 1

    try:
        pacman_config = load_pacman_config(config_path)
    except (OSError, ValueError) as exc:
        print(f"Error: Could not read {config_path}: {exc}")
        return 1

    selection: FallbackSelection | None = None
    should_probe = check_only or not no_fallback
    if should_probe:
        probe_limit = 1 if (check_only and no_fallback) else MAX_CANDIDATES_PER_REPO
        print("Checking configured pacman mirrors (read-only; /etc/pacman.d/* will not be modified)...", flush=True)
        printed_live = False

        def _print_probe(probe: MirrorProbeResult) -> None:
            nonlocal printed_live
            printed_live = True
            marker = "✓" if probe.ok else "✗"
            print(f"  {marker} [{probe.repo}] {probe.host}: {probe.reason}", flush=True)

        selection = select_healthy_mirrors(
            pacman_config,
            verify_gpg=True,
            max_candidates=probe_limit,
            on_probe=_print_probe,
        )
        if not printed_live:
            for probe in selection.probes:
                _print_probe(probe)
        if selection.unresolved_repos:
            print(
                "Error: Could not find a healthy configured mirror for: "
                + ", ".join(selection.unresolved_repos)
            )
            return 1
        if selection.skipped_hosts:
            chosen = ", ".join(
                selection.fallback_hosts or tuple(dict.fromkeys(selection.selected_hosts.values()))
            )
            print(
                f"  ⚠ Bypassing unhealthy mirror(s) {', '.join(selection.skipped_hosts)} "
                f"using verified fallback {chosen} (temporary --config only; /etc/pacman.d/* unchanged).",
                flush=True,
            )
        else:
            print("  ✓ Top configured mirrors verified healthy.", flush=True)

    if check_only:
        return 0

    use_fallback = bool(
        not no_fallback and selection and selection.needs_fallback and selection.skipped_hosts
    )
    if dry_run or is_dry_run():
        flags = "-Syyu" if use_fallback else "-Syu"
        suffix = " --noconfirm" if noconfirm else ""
        if use_fallback:
            print(f"[DRY-RUN] Would run: sudo pacman --config <temporary-pacman.conf> {flags}{suffix}")
        else:
            print(f"[DRY-RUN] Would run: sudo pacman {flags}{suffix}")
        return 0

    if os.geteuid() != 0 and _no_new_privs():
        print(
            "Error: This session has NoNewPrivs=1, so sudo cannot run pacman. "
            "Run from a KDE Konsole terminal outside restricted sandboxes."
        )
        return 1

    # Load these before pacman can replace the running Python's standard library.
    from common.cachyos_cleanup import print_pending_package_configs
    from common.cachyos_reboot import print_reboot_notice

    base_cmd = ["pacman"] if os.geteuid() == 0 else ["sudo", "pacman"]
    # Only unattended output is classified; prompts keep the user's language.
    env = untranslated_environment() if noconfirm else None
    try:
        if use_fallback and selection is not None:
            with temporary_fallback_pacman_config(pacman_config, selection) as temp_config:
                cmd = [*base_cmd, "--config", temp_config.config_path, "-Syyu"]
                if noconfirm:
                    cmd.append("--noconfirm")
                result = run(cmd, interactive=True, tee_output=noconfirm, check=False, env=env)
        else:
            cmd = [*base_cmd, "-Syu"]
            if noconfirm:
                cmd.append("--noconfirm")
            result = run(cmd, interactive=True, tee_output=noconfirm, check=False, env=env)
    except CommandTimeoutError:
        print("Error: pacman upgrade timed out waiting for mirrors or network.")
        return 124

    if result.returncode != 0 and noconfirm and not use_fallback and not no_fallback:
        combined = "\n".join(part for part in (result.stderr, result.stdout) if part)
        failure = classify_pacman_failure(combined, result.returncode)
        if can_retry_with_mirror_fallback(failure):
            retry_result, retry_selection = retry_pacman_upgrade_with_fallback(
                failure,
                noconfirm=noconfirm,
                config_path=config_path,
            )
            if retry_result is not None:
                result = retry_result
                selection = retry_selection
                use_fallback = True

    if result.returncode == 0:
        if use_fallback and selection is not None:
            print(
                f"✓ CachyOS upgrade completed via temporary fallback mirror "
                f"(skipped {', '.join(selection.skipped_hosts)}; /etc/pacman.d/* unchanged)."
            )
        else:
            print("✓ CachyOS upgrade completed.")
        print_pending_package_configs()
        print_reboot_notice()
        return 0

    if noconfirm:
        combined = "\n".join(part for part in (result.stderr, result.stdout) if part)
        failure = classify_pacman_failure(combined, result.returncode)
        print(f"Error: {failure.summary}. {failure.guidance}")
    else:
        print(f"Error: pacman exited with status {result.returncode}.")
    return result.returncode or 1
