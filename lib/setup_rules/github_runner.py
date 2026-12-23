"""Setup rules for the managed GitHub runner."""

from __future__ import annotations

from typing import Any

from lib.validation import validate_filesystem_path, validate_runner_registration_token


def validate_github_runner_settings(config: Any) -> None:
    """Validate runner inputs before staging credentials or changing a target."""
    from lib.github_runner_config import ACCOUNT, MINIMUM_RUNNER_VERSION, PROFILE, runner_repositories, validate_policy

    repositories = runner_repositories(config)
    organization = getattr(config, "ci_organization", "")
    runner_group = getattr(config, "ci_runner_group", "")
    users = getattr(config, "ci_allowed_users", None)
    labels = getattr(config, "ci_labels", None)
    token = getattr(config, "ci_registration_token_file", None)
    inline_token = getattr(config, "ci_registration_token", None)
    use_gh = getattr(config, "ci_register_with_gh", False)
    payload = getattr(config, "ci_registration_payload", False)
    if type(use_gh) is not bool:
        raise ValueError("ci_register_with_gh must be boolean")
    enabled = config.system_type == PROFILE or getattr(config, "enable_github_runner", False)
    if not enabled:
        if repositories or organization or runner_group or users or labels or token or inline_token or use_gh or payload:
            raise ValueError("--ci-* runner options require --github-runner")
        return
    if config.username == ACCOUNT:
        raise ValueError("The setup/panel account must differ from the dedicated runner account")
    if config.machine_type in {"oci", "wsl", "unprivileged", "privileged"}:
        raise ValueError("GitHub runner phase 1 requires a native Debian VM or hardware")
    for repository in repositories or [""]:
        validate_policy(dict(schema=1, repository=repository, organization=organization, runner_group=runner_group,
                             allowed_users=users, labels=labels or [], runner_version=MINIMUM_RUNNER_VERSION))
    if type(payload) is not bool:
        raise ValueError("ci_registration_payload must be boolean")
    if sum((use_gh, token is not None, inline_token is not None)) > 1:
        raise ValueError("Choose one runner registration credential source")
    if inline_token is not None:
        if not isinstance(inline_token, str) or len(repositories) > 1:
            raise ValueError("Inline runner registration token requires a single scope")
        try:
            validate_runner_registration_token(inline_token.encode("ascii"))
        except (UnicodeError, ValueError):
            raise ValueError("Invalid short-lived runner registration token") from None
    if token is not None:
        if len(repositories) > 1:
            raise ValueError("For multiple repositories use --ci-register-with-gh or register each repository in the HTTPS panel")
        if not isinstance(token, str):
            raise ValueError("--ci-registration-token-file must be a path")
        validate_filesystem_path(token)
    if config.system_type != PROFILE:
        return
    if any((config.enable_webhook_builds, config.is_build_server,
            config.has_agent_features(), config.enable_rdp, config.guacamole)):
        raise ValueError("The dedicated runner profile cannot host agents, RDP or other CI services")
    unrelated = (
        "deploy_specs", "deploy_latest", "custom_steps", "enable_cloudflare", "enable_samba",
        "samba_shares", "share_credentials", "enable_smbclient", "smb_mounts", "enable_syncthing",
        "sync_specs", "backup_specs", "scrub_specs", "antistatic_server", "antistatic_db",
        "gogs", "homebox", "device_pairing_providers",
    )
    if any(getattr(config, name, None) for name in unrelated) or any(
        value is not None for name, value in vars(config).items()
        if name == "maintenance_agent" or name.startswith("maintenance_agent_")
    ):
        raise ValueError("The dedicated runner profile supports only runner setup, the web panel and privilege approvals")
