"""Setup rules for an Antistatic server."""

from __future__ import annotations

from typing import TYPE_CHECKING

from lib.antistatic_config import parse_antistatic_spec
from lib.validation import validate_no_control_characters
from lib.validators import validate_host

if TYPE_CHECKING:
    from lib.config import SetupConfig


def validate_antistatic_settings(config: "SetupConfig") -> None:
    """Validate antistatic-server deployment and optional admin settings."""
    if not config.antistatic_server:
        if config.antistatic_admin is not None:
            raise ValueError("--antistatic-admin requires --antistatic-server")
        return

    from lib.credentials import get_runtime_credential

    domain, _port = parse_antistatic_spec(config.antistatic_server, strict=True)
    if domain and not validate_host(domain):
        raise ValueError(f"Invalid Antistatic server domain: {domain}")

    if not config.antistatic_admin:
        return
    if not domain:
        raise ValueError("--antistatic-admin requires a hostname-based reverse proxy deployment")
    if not (config.enable_ssl or config.enable_cloudflare):
        raise ValueError("--antistatic-admin requires --ssl or --cloudflare")

    username = config.antistatic_admin
    if username != username.strip() or ":" in username or "," in username:
        raise ValueError(f"Invalid Antistatic admin username: {username}")
    validate_no_control_characters(username, "Antistatic admin username")

    password = get_runtime_credential(config, username, service="antistatic")
    if password is None:
        raise ValueError(f"Missing credential for Antistatic admin: {username}")
    validate_no_control_characters(password, "Antistatic admin password")


def validate_deploy_admin(config: SetupConfig, *, allow_retained: bool = False) -> None:
    from lib.credentials import get_runtime_credential

    destinations = {
        destination.strip().lower().removesuffix("/")
        for spec, _ in config.deploy_specs or [] for destination in spec.split(",")
    }
    if config.custom_steps:
        raise ValueError("Antistatic deployment admin requires a full setup or patch")
    for domain, username in config.deploy_antistatic_admin or []:
        if domain not in destinations:
            raise ValueError(f"Antistatic admin requires a matching --deploy destination for {domain}")
        if username:
            if not (config.enable_ssl or config.enable_cloudflare):
                raise ValueError("Antistatic deployment admin requires --ssl or --cloudflare")
            password = get_runtime_credential(config, username, service="antistatic-deploy", origin=domain)
            if password is None and not allow_retained:
                raise ValueError(f"Missing Antistatic deployment admin credential for {domain}")
            if password is not None:
                validate_no_control_characters(password, "Antistatic admin password")
