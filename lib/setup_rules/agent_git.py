"""Setup rules for agent repositories and GitHub credentials."""

from __future__ import annotations

import re
from typing import Any, Optional

from lib.validation import (
    has_control_characters,
    validate_filesystem_path,
    validate_github_token,
    validate_no_control_characters,
)


def _repo_name_from_git_url(git_url: str) -> str:
    repo_name = git_url.rstrip('/').split('/')[-1]
    if ':' in repo_name:
        repo_name = repo_name.rsplit(':', 1)[-1]
    if repo_name.endswith('.git'):
        repo_name = repo_name[:-4]
    return repo_name


_SAFE_REPO_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def validate_agent_repositories(repositories: Optional[list[str]], flag: str = "--repo") -> None:
    """Validate HTTPS repository URLs supplied through a repeatable option."""
    if not repositories:
        return

    from urllib.parse import urlparse

    seen_repo_names: set[str] = set()
    for repository in repositories:
        if not isinstance(repository, str):
            raise ValueError(f"{flag} requires a git URL")

        git_url = repository.strip()
        if not git_url:
            raise ValueError(f"{flag} requires a non-empty git URL")
        if git_url != repository:
            raise ValueError(f"Invalid {flag} git URL: {repository}")
        if git_url.startswith('-'):
            raise ValueError(f"Invalid {flag} git URL: {repository}")
        if has_control_characters(git_url):
            raise ValueError(f"Invalid {flag} git URL: {repository}")

        parsed = urlparse(git_url)
        if parsed.scheme != "https" or not parsed.netloc or not parsed.path.strip("/"):
            raise ValueError(
                f"{flag} must be an https:// URL; SSH/scp and other schemes are not supported"
            )
        if parsed.password is not None or parsed.username is not None:
            raise ValueError(f"{flag} URLs must not contain embedded credentials")
        if parsed.query or parsed.fragment:
            raise ValueError(f"{flag} URLs must not contain a query or fragment")

        repo_name = _repo_name_from_git_url(git_url)
        if not repo_name or not _SAFE_REPO_NAME_PATTERN.match(repo_name):
            raise ValueError(f"Invalid {flag} repository name derived from URL: {repository}")
        if repo_name in seen_repo_names:
            raise ValueError(f"Duplicate {flag} repository name: {repo_name}")
        seen_repo_names.add(repo_name)


def validate_live_check_repositories(repositories: Optional[list[str]]) -> None:
    """Validate the repositories whose live checks run on a schedule."""
    # auto selects the projects that the machine finds in its own checkouts.
    urls = [url for url in repositories or [] if url != "auto"]
    if len(urls) > 20:
        raise ValueError("--live-checks accepts at most 20 repositories")
    validate_agent_repositories(urls, "--live-checks")


def validate_github_auth_sources(config: Any) -> None:
    """Reject ambiguous or malformed controller-side GitHub token sources."""
    sources = [
        getattr(config, field, None)
        for field in (
            "git_auth_file", "git_auth_token", "git_auth_credential"
        )
    ]
    if sum(value is not None for value in sources) > 1 or (
        getattr(config, "disable_git_auth", False)
        and any(value is not None for value in sources)
    ):
        raise ValueError("GitHub credentials must use exactly one GitHub auth source")
    path, token, credential = sources
    if path is not None:
        validate_filesystem_path(path)
    if token is not None:
        validate_github_token(token)
    if credential is not None:
        if (
            not isinstance(credential, str)
            or not credential
            or credential != credential.strip()
            or ":" in credential
            or "," in credential
        ):
            raise ValueError("--git-auth-credential requires a non-empty credential name")
        validate_no_control_characters(credential, "GitHub credential name")


def validate_agent_git_settings(config: Any) -> None:
    """Validate the VM Git policy and the currently supported auth provider."""
    from lib.config import AGENT_AUTH_FILE_TOOLS, AGENT_TOOLS, GIT_ACCESS_POLICIES
    from lib.credentials import get_runtime_credential
    from lib.git_credentials import (
        decode_git_ca_pem,
        normalize_git_https_origin,
        parse_git_ca_ssh_source,
    )

    validate_github_auth_sources(config)

    git_access = getattr(config, "git_access", "none")
    if git_access not in GIT_ACCESS_POLICIES:
        raise ValueError(
            f"--git-access must be one of: {', '.join(GIT_ACCESS_POLICIES)}"
        )

    git_host = str(getattr(config, "git_host", "")).strip()
    if not git_host or git_host != getattr(config, "git_host", None):
        raise ValueError("--git-host must be a non-empty hostname")
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", git_host):
        raise ValueError(f"Invalid --git-host: {git_host}")

    git_credentials = getattr(config, "git_credentials", None) or []
    git_ca_certificates = getattr(config, "git_ca_certificates", None) or []
    git_ca_pems = getattr(config, "git_ca_pems", None) or []
    clear_git_credentials = bool(
        getattr(config, "clear_git_credentials", False)
    )
    if clear_git_credentials and (
        git_credentials or git_ca_certificates or git_ca_pems
    ):
        raise ValueError(
            "--no-git-credentials cannot be combined with Git credential or CA options"
        )
    if git_credentials and git_access == "none":
        raise ValueError(
            "--git-credential requires --git-access read or read-write"
        )

    from urllib.parse import urlparse

    seen_credential_origins: set[str] = set()
    for spec in git_credentials:
        if (
            not isinstance(spec, (list, tuple))
            or len(spec) != 2
            or not all(isinstance(value, str) for value in spec)
        ):
            raise ValueError(
                "--git-credential requires HTTPS_ORIGIN and USERNAME"
            )
        origin = normalize_git_https_origin(spec[0])
        username = spec[1]
        if (
            not username
            or username != username.strip()
            or ":" in username
            or "," in username
        ):
            raise ValueError(f"Invalid Git credential username: {username!r}")
        validate_no_control_characters(username, "Git credential username")
        if urlparse(origin).hostname == "github.com":
            raise ValueError(
                "GitHub credentials must use --git-auth-file or --agent-auth-file gh"
            )
        if origin in seen_credential_origins:
            raise ValueError(f"Duplicate --git-credential origin: {origin}")
        seen_credential_origins.add(origin)
        if get_runtime_credential(config, username, service="git", origin=origin) is None:
            raise ValueError(
                f"Missing resolved credential for Git user {username} at {origin}"
            )

    seen_ca_origins: set[str] = set()
    for option, specs, encoded in (
        ("--git-ca-certificate", git_ca_certificates, False),
        ("--git-ca-pem", git_ca_pems, True),
    ):
        for spec in specs:
            if (
                not isinstance(spec, (list, tuple))
                or len(spec) != 2
                or not all(isinstance(value, str) for value in spec)
            ):
                raise ValueError(f"{option} requires HTTPS_ORIGIN and a value")
            origin = normalize_git_https_origin(spec[0])
            if origin in seen_ca_origins:
                raise ValueError(f"Duplicate Git CA certificate origin: {origin}")
            seen_ca_origins.add(origin)
            if encoded:
                decode_git_ca_pem(spec[1])
            elif parse_git_ca_ssh_source(spec[1]) is None:
                validate_filesystem_path(spec[1], must_exist=True)

    github_auth_requested = bool(
        getattr(config, "git_auth_file", None)
        or getattr(config, "git_auth_token", None)
        or getattr(config, "git_auth_credential", None)
    )
    agent_auth_source = getattr(config, "agent_auth_source", None)
    github_agent_auth_requested = any(
        isinstance(spec, (list, tuple))
        and len(spec) == 2
        and spec[0] == "gh"
        for spec in getattr(config, "agent_auth_files", None) or []
    )
    if (github_auth_requested or github_agent_auth_requested) and git_access == "none":
        raise ValueError(
            "GitHub credentials require --git-access read or read-write"
        )
    if (github_auth_requested or github_agent_auth_requested) and git_host != "github.com":
        raise ValueError(
            "GitHub CLI credentials currently support only --git-host github.com; "
            "other Git hosts may be used publicly for now"
        )

    selected_tools = set(config.selected_agent_tools())
    if github_auth_requested and "gh" not in selected_tools:
        raise ValueError("GitHub auth requires --gh")
    for tool in selected_tools:
        if tool not in AGENT_TOOLS:
            raise ValueError(f"Unsupported --agent-tool: {tool}")

    if (
        getattr(config, "agent_auth_source", None)
        and not selected_tools.intersection(AGENT_AUTH_FILE_TOOLS)
    ):
        raise ValueError(
            "--agent-auth requires a selected tool with supported credentials"
        )

    seen_auth_tools: set[str] = set()
    if agent_auth_source not in {None, "login", "check"}:
        raise ValueError("--agent-auth accepts login or none; active agent credential copying was removed")
    if agent_auth_source and "codex" not in selected_tools:
        raise ValueError("--agent-auth login requires --agent-tool codex")
    for spec in getattr(config, "agent_auth_files", None) or []:
        if (
            not isinstance(spec, (list, tuple))
            or len(spec) != 2
            or not all(isinstance(value, str) for value in spec)
            or spec[0] not in selected_tools
            or spec[0] not in AGENT_AUTH_FILE_TOOLS
        ):
            raise ValueError(
                "--agent-auth-file requires a selected agent TOOL with supported credentials "
                "and a file PATH"
            )
        tool = spec[0]
        if tool == "codex" and agent_auth_source in {"login", "check"}:
            raise ValueError("Codex credentials must use either --agent-auth login or --agent-auth-file codex, not both")
        if tool in seen_auth_tools:
            raise ValueError(f"Duplicate --agent-auth-file for tool: {tool}")
        seen_auth_tools.add(tool)
        if tool == "gh" and github_auth_requested:
            raise ValueError(
                "GitHub credentials must use either --git-auth-file, --git-auth-token, --git-auth-credential "
                "or --agent-auth-file gh, not both"
            )
        if tool == "gh" and git_host != "github.com":
            raise ValueError(
                "GitHub CLI credentials currently support only --git-host github.com"
            )
