"""Credentials for Basaltwater's GitHub REST and HTTPS Git requests."""

from __future__ import annotations

import base64
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from functools import lru_cache
from http.client import HTTPException
import os
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
from threading import Lock
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from lib.local_http import open_direct
from lib.setup_directories import directory_fd
from lib.validation import validate_github_token
from lib.validators import validate_username


_TOKEN_ENV = ("GH_TOKEN", "GITHUB_TOKEN")
_MISSING = "No GitHub credential found in GH_TOKEN, GITHUB_TOKEN or the current user's gh login"
_GH_ARGS = ("auth", "token", "--hostname", "github.com")
_credential_lock = Lock()
_warning_lock = Lock()
_warned: set[str] = set()
CURL_GITHUB_STATUS = ("%{stderr}%{http_code}:%header{x-ratelimit-remaining}:"
                      "%header{x-ratelimit-reset}:%header{retry-after}")


@dataclass(frozen=True)
class GitHubCredential:
    source: str
    token: str = field(repr=False)

    def rejected(self) -> str:
        action = (f"replace or unset {self.source}" if self.source in _TOKEN_ENV
                  else f"renew the {self.source} with gh auth login --hostname github.com")
        return f"GitHub rejected the credential from {self.source}. To restore authenticated access, {action}."

    def basic(self) -> str:
        return base64.b64encode(f"x-access-token:{self.token}".encode()).decode("ascii")


def _saved_setup_account() -> str | None:
    from lib.machine_state import PERSISTENT_SETUP_CONFIG_FILE
    from lib.privilege_policy import protected_path
    from lib.state_read import read_state_object

    try:
        protected_path(PERSISTENT_SETUP_CONFIG_FILE)
        value = read_state_object(PERSISTENT_SETUP_CONFIG_FILE) or {}
        username = value.get("username")
        if isinstance(username, str) and validate_username(username) and username != "root":
            return username
    except (OSError, ValueError):
        pass
    return None


def _valid_token(value: str, source: str) -> GitHubCredential | None:
    try:
        token = validate_github_token(value)
        if token.isascii() and len(token) <= 4096:
            return GitHubCredential(source, token)
    except ValueError:
        pass
    return None


def _gh_token(
    command: list[str], source: str, *, env: dict[str, str], cwd: str | None = None,
) -> GitHubCredential | None:
    try:
        result = subprocess.run(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            check=False, text=True, timeout=5, cwd=cwd, env=env,
        )
        if result.returncode == 0:
            return _valid_token(result.stdout, source)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        pass
    return None


def _setup_gh_token(username: str) -> GitHubCredential | None:
    # The subprocess reads the login as its owner. Root only inspects the home.
    try:
        account = pwd.getpwnam(username)
        if account.pw_uid == 0:
            return None
        with directory_fd(account.pw_dir) as descriptor:
            info = os.fstat(descriptor)
            if info.st_uid != account.pw_uid or info.st_mode & 0o022:
                return None
        path = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        gh = shutil.which("gh", path=path)
        runuser = shutil.which("runuser", path=path)
        if gh and runuser:
            return _gh_token(
                [runuser, "-u", username, "--", "/usr/bin/env", "-i", f"HOME={account.pw_dir}",
                 f"PATH={path}", f"USER={username}", f"LOGNAME={username}", "GH_PROMPT_DISABLED=1",
                 gh, *_GH_ARGS],
                "setup account's gh login", env={"PATH": path}, cwd="/",
            )
    except (KeyError, OSError, ValueError):
        pass
    return None


def resolve_github_credential() -> GitHubCredential | None:
    # A cache alone permits simultaneous misses to run separate gh commands.
    with _credential_lock:
        return _resolve_github_credential()


@lru_cache(maxsize=1)
def _resolve_github_credential() -> GitHubCredential | None:
    for source in _TOKEN_ENV:
        if credential := _valid_token(os.environ.get(source, ""), source):
            return credential
    gh = shutil.which("gh")
    if gh:
        env = {key: value for key, value in os.environ.items() if key not in (*_TOKEN_ENV, "GH_DEBUG")}
        env["GH_PROMPT_DISABLED"] = "1"
        if credential := _gh_token([gh, *_GH_ARGS], "current user's gh login", env=env):
            return credential
    if os.geteuid() == 0 and (username := _saved_setup_account()):
        return _setup_gh_token(username)
    return None


def _missing() -> str:
    setup = " or the saved non-root setup account's gh login" if os.geteuid() == 0 else ""
    return f"{_MISSING}{setup}. Set GH_TOKEN or sign in with gh auth login --hostname github.com."


def _warn(message: str) -> None:
    with _warning_lock:
        if message in _warned:
            return
        _warned.add(message)
    print(f"Warning: {message} Trying GitHub anonymously.", file=sys.stderr)


def missing_github_credential() -> None:
    _warn(_missing())


def rejected_github_credential(credential: GitHubCredential) -> None:
    _warn(credential.rejected())


def _https_host(url: str, host: str) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme == "https" and parsed.netloc.lower() in {host, f"{host}:443"}
            and not any(ord(char) <= 32 or ord(char) == 127 for char in url)
        )
    except ValueError:
        return False


def github_git_url(url: str) -> bool:
    return _https_host(url, "github.com") and bool(re.fullmatch(
        r"/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/?", urlsplit(url).path
    )) and not any(char in url for char in "?#")


def _api_credential() -> GitHubCredential | None:
    credential = resolve_github_credential()
    if credential is None:
        missing_github_credential()
    return credential


@contextmanager
def _private_file(prefix: str, value: str, *, directory: str | None = None):
    if directory is None and os.geteuid() == 0:
        # Root-owned files must remain in a directory unprivileged users
        # cannot rename them out of, even when the caller sets TMPDIR.
        directory = "/tmp"
    with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", prefix=prefix, dir=directory) as file:
        file.write(value)
        file.flush()
        yield file.name


def curl_github_status(stderr: str | None) -> tuple[str, str, str, str]:
    status, _, details = (stderr or "").partition(":")
    remaining, _, details = details.partition(":")
    reset, _, retry_after = details.partition(":")
    return status, remaining, reset, retry_after


def github_curl(command: list[str], runner, **kwargs):
    """Run a REST curl command with its URL last and HTTP status on stderr."""
    if not _https_host(command[-1], "api.github.com"):
        return runner(command, **kwargs)
    command = [*command[:-1], "--no-location", "--globoff", "--proto", "=https",
               "--write-out", CURL_GITHUB_STATUS, command[-1]]
    credential = _api_credential()
    if credential is None:
        return runner(command, **kwargs)
    with _private_file(".github-header-", f"Authorization: Bearer {credential.token}\n") as header:
        result = runner([*command[:-1], "-H", f"@{header}", command[-1]], **kwargs)
    if (result.stderr or "").partition(":")[0] == "401":
        rejected_github_credential(credential)
        return runner(command, **kwargs)
    return result


def open_github_request(request: Request, *, timeout: float, other_open=urlopen):
    """Open API requests without redirects and retry a rejected token once."""
    if not _https_host(request.full_url, "api.github.com"):
        return other_open(request, timeout=timeout)
    credential = _api_credential()
    for selected in (credential, None) if credential else (None,):
        if selected:
            request.add_unredirected_header("Authorization", f"Bearer {selected.token}")
        try:
            return open_direct(request, timeout=timeout)
        except HTTPError as exc:
            status = exc.code
            with exc:
                if selected and status == 401:
                    rejected_github_credential(selected)
                    continue
                if status in {403, 429}:
                    from lib.release_management import check_github_rate_limit

                    headers = exc.headers or {}
                    check_github_rate_limit(
                        "upstream", str(status), headers.get("X-RateLimit-Remaining", ""),
                        headers.get("X-RateLimit-Reset", ""), headers.get("Retry-After", ""),
                        exc.read(65536).decode("utf-8", errors="replace"),
                    )
            raise HTTPError(request.full_url, status, "GitHub API request failed", None, None) from None
        finally:
            request.remove_header("Authorization")


def github_credential_readiness() -> tuple[str, str | None]:
    """Check the selected credential with a single bounded, authenticated probe."""
    credential = resolve_github_credential()
    if credential is None:
        return "missing", _missing()
    request = Request("https://api.github.com/rate_limit", headers={"User-Agent": "Basaltwater"})
    request.add_unredirected_header("Authorization", f"Bearer {credential.token}")
    try:
        with open_direct(request, timeout=5):
            return "ready", None
    except HTTPError as exc:
        exc.close()
        if exc.code == 401:
            return "rejected", credential.rejected()
    except (OSError, HTTPException):
        pass
    finally:
        request.remove_header("Authorization")
    return "unverified", f"GitHub could not verify the credential from {credential.source}."


def github_git_config(
    credential: GitHubCredential | None, *, directory: str | None = None, url: str = "https://github.com/",
):
    """Yield a private Git config containing only the scoped HTTPS header."""
    if credential is None:
        return nullcontext(None)
    if url != "https://github.com/" and not github_git_url(url):
        raise ValueError("GitHub authentication requires an HTTPS GitHub repository URL")
    config = f'[http "{url}"]\n'
    if url != "https://github.com/":
        # Override a user-configured Authorization header for this URL only.
        config += "\textraHeader =\n"
    config += f"\textraHeader = Authorization: Basic {credential.basic()}\n"
    return _private_file(".github-git-", config, directory=directory)


_GITHUB_GIT_OPTIONS = (
    "-c", "http.followRedirects=false", "-c", "http.sslVerify=true",
    "-c", "credential.helper=", "-c", "credential.interactive=false",
)


def git_rejected(diagnostic: str) -> bool:
    # Git versions report a final HTTP 401 either directly or as a failed
    # credential prompt. The caller has disabled helpers and prompting.
    return any(re.search(pattern, diagnostic, re.M) for pattern in (
        r"^fatal: unable to access .*: The requested URL returned error: 401$",
        r"^fatal: unable to get password from user$",
        r"^fatal: could not read (?:Username|Password) for 'https://(?:[^'@/]+@)?github\.com(?::443)?(?:/[^']*)?': terminal prompts disabled$",
        r"^fatal: Authentication failed for 'https://(?:[^'@/]+@)?github\.com(?::443)?(?:/[^']*)?'$",
    ))


def run_github_git(
    command: list[str], url: str, runner, *, trusted: bool = False, remote: str | None = None,
    probe_cwd: str | None = None, **kwargs,
):
    """Run a clone/fetch using normal Git config or the trusted source profile."""
    if not github_git_url(url):
        return runner(command, **kwargs)

    if not trusted:
        # Git's URL-specific settings take precedence over generic -c options.
        # Match the effective URL even when the user's insteadOf rules rewrite it.
        caller_env = kwargs.get("env")
        source_env = os.environ if caller_env is None else caller_env
        environment = {
            key: value for key, value in source_env.items()
            if key not in (*_TOKEN_ENV, "GIT_CURL_VERBOSE", "GIT_SSL_NO_VERIFY", "SSLKEYLOGFILE")
            and not key.startswith("GIT_TRACE")
        }
        environment.update(LC_ALL="C", GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="/bin/false")
        # Override destinations set by Git's system or global configuration.
        environment.update(GIT_TRACE2="0", GIT_TRACE2_EVENT="0", GIT_TRACE2_PERF="0")
        effective = runner(
            ["git", "ls-remote", "--get-url", "--", remote or url], cwd=probe_cwd or kwargs.get("cwd"),
            capture_output=True, text=True, timeout=10, check=False, env=environment,
        )
        if effective.returncode:
            return effective
        url = effective.stdout.strip()
        if not github_git_url(url):
            # Keep the mirror's Git settings without forwarding a GitHub
            # credential to a user-configured transport or remote helper.
            kwargs["env"] = {key: value for key, value in source_env.items() if key not in _TOKEN_ENV}
            return runner(command, **kwargs)
        kwargs["env"] = environment

    credential = resolve_github_credential()
    if credential is None:
        missing_github_credential()

    def attempt(selected: GitHubCredential | None):
        with github_git_config(selected, url="https://github.com/" if trusted else url) as config:
            if trusted:
                from lib.runtime_source import trusted_git_command
                args = trusted_git_command(*_GITHUB_GIT_OPTIONS, *command[1:], github_config=config)
            else:
                options = [
                    *_GITHUB_GIT_OPTIONS,
                    "-c", f"http.{url}.followRedirects=false", "-c", f"http.{url}.sslVerify=true",
                ]
                if config:
                    options.extend(["-c", f"include.path={config}"])
                else:
                    options.extend(["-c", f"http.{url}.extraHeader="])
                args = [command[0], *options, *command[1:]]
            try:
                result = runner(args, **kwargs)
            except subprocess.TimeoutExpired:
                raise TimeoutError("GitHub Git request timed out") from None
            except TimeoutError as exc:
                from lib.remote_utils import CommandTimeoutError
                if isinstance(exc, CommandTimeoutError) and selected:
                    raise CommandTimeoutError("GitHub Git request", exc.timeout) from None
                raise
            rejected = bool(selected and result.returncode and git_rejected(result.stderr or ""))
            if selected:
                for name in ("stdout", "stderr"):
                    value = getattr(result, name, None)
                    if isinstance(value, str):
                        setattr(result, name, value.replace(selected.basic(), "[redacted]").replace(
                            selected.token, "[redacted]"))
            return result, rejected

    result, rejected = attempt(credential)
    if credential and rejected:
        rejected_github_credential(credential)
        result, _ = attempt(None)
    return result
