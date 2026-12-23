"""Setup rules for desktop applications, browsers and RDP."""

from __future__ import annotations

import os
import pwd
import subprocess
from typing import Any

from lib.validation import (
    validate_network_ip,
    validate_network_ip_or_cidr,
    validate_no_control_characters,
)


def validate_setup_browsers(browser: str | None, browsers: list[str] | None) -> None:
    from lib.config import SETUP_BROWSERS

    if browsers is not None and not isinstance(browsers, list):
        raise ValueError("browsers must be a list")
    if (browser is not None and browser not in SETUP_BROWSERS
            or any(name not in SETUP_BROWSERS for name in browsers or [])):
        raise ValueError(f"--browser must be one of: {', '.join(SETUP_BROWSERS)}")


def validate_browser_automation_settings(config: Any) -> None:
    """Validate the explicit browser provider and compatible selected agents."""
    from lib.config import BROWSER_AUTOMATION_PROVIDERS

    provider = getattr(config, "browser_automation", None)
    if provider is None:
        return
    if not isinstance(provider, str) or provider not in BROWSER_AUTOMATION_PROVIDERS:
        raise ValueError(
            "--browser-automation must be one of: "
            f"{', '.join(BROWSER_AUTOMATION_PROVIDERS)}"
        )

    compatible_tools = {"codex", "opencode"}
    selected_tools = set(config.selected_agent_tools())
    if not selected_tools.intersection(compatible_tools):
        raise ValueError(
            "--browser-automation requires --agent-tool codex or "
            "--agent-tool opencode"
        )


def validate_godot_bundle_settings(config: Any) -> None:
    """Validate repeatable Godot workflow bundle selections."""
    from lib.config import GODOT_BUNDLES

    bundles = getattr(config, "godot_bundles", None)
    if bundles is None:
        return
    if not isinstance(bundles, list):
        raise ValueError("--godot-bundle must be a repeatable option")
    for bundle in bundles:
        if not isinstance(bundle, str) or bundle not in GODOT_BUNDLES:
            raise ValueError(
                "--godot-bundle must be one of: " + ", ".join(GODOT_BUNDLES)
            )
    if "publishing" in bundles and getattr(config, "username", None) == "root":
        raise ValueError("--godot-bundle publishing requires a non-root setup user")


def validate_blender_profile(config: Any) -> None:
    """Refuse Blender on profiles whose setup plan does not install it.

    This runs on the merged setup, so --no-blender can clear a saved selection.
    """
    if config.install_blender and config.system_type in {"server_proxmox", "server_wsl"}:
        raise ValueError(
            f"--blender is not available with the {config.system_type} profile. Use a Debian workstation or "
            "server, CachyOS or native Windows. Pass --no-blender to clear a saved selection."
        )


def validate_rdp_settings(config: Any) -> None:
    """Validate credentials and network policy required for xRDP.

    xRDP authenticates against the Unix account password. Hosted cloud images
    are deliberately provisioned key-only, so remote or newly-created desktop
    accounts must receive a password. A local setup may explicitly reuse the
    password of an already-existing account.
    """
    use_existing_password = bool(getattr(config, "rdp_existing_password", False))
    if not getattr(config, "enable_rdp", False):
        if use_existing_password:
            raise ValueError("--rdp-existing-password requires --rdp")
        has_rdp_policy = bool(getattr(config, "rdp_allowed_sources", None)) or any(
            (
                getattr(config, "rdp_bind_address", "0.0.0.0") != "0.0.0.0",
                not bool(getattr(config, "rdp_clipboard", True)),
                bool(getattr(config, "rdp_drive_redirection", False)),
                bool(getattr(config, "rdp_audio", False)),
                getattr(config, "rdp_idle_timeout", 0) != 0,
            )
        )
        if has_rdp_policy:
            raise ValueError("RDP policy options require --rdp")
        return

    username = str(getattr(config, "username", "")).strip()
    if username == "root":
        raise ValueError("--rdp cannot be used with the root account")

    password = getattr(config, "password", None)
    if use_existing_password:
        if getattr(config, "hosted_node", None):
            raise ValueError(
                "--rdp-existing-password cannot be used while provisioning a guest"
            )
        local_hosts = {"localhost", "127.0.0.1", "::1"}
        if str(getattr(config, "host", "")).strip().lower() not in local_hosts:
            raise ValueError("--rdp-existing-password requires a local setup target")
        if password is not None:
            raise ValueError("--rdp-existing-password cannot be combined with --password")
        try:
            pwd.getpwnam(username)
        except KeyError as exc:
            raise ValueError(
                "--rdp-existing-password requires an existing local desktop account"
            ) from exc

        try:
            password_status = subprocess.run(
                ["passwd", "-S", username],
                capture_output=True,
                text=True,
                env={**os.environ, "LC_ALL": "C"},
            )
        except OSError as exc:
            raise ValueError(
                "--rdp-existing-password could not inspect the account password status"
            ) from exc
        status_fields = (password_status.stdout or "").split()
        if password_status.returncode != 0 or len(status_fields) < 2:
            raise ValueError(
                "--rdp-existing-password could not inspect the account password status"
            )
        if status_fields[1] != "P":
            raise ValueError(
                "--rdp-existing-password requires an existing account with an unlocked password"
            )
    else:
        if not isinstance(password, str) or not password.strip():
            if not getattr(config, "dry_run", False):
                raise ValueError("--rdp requires --password for the desktop login account")
        else:
            validate_no_control_characters(password, "RDP password")

    _validate_rdp_network_policy(config)


def _validate_rdp_network_policy(config: Any) -> None:
    """Validate RDP bind, source, session, and timeout policy."""

    bind_address = getattr(config, "rdp_bind_address", "0.0.0.0")
    if not isinstance(bind_address, str):
        raise ValueError("--rdp-bind-address requires an IP address")
    validate_network_ip(bind_address, "RDP bind address")

    normalized_sources: set[str] = set()
    for source in getattr(config, "rdp_allowed_sources", None) or []:
        if not isinstance(source, str):
            raise ValueError("--rdp-source requires an IP address or CIDR")
        normalized = validate_network_ip_or_cidr(source, "RDP source")
        if normalized in normalized_sources:
            raise ValueError(f"Duplicate RDP source: {normalized}")
        normalized_sources.add(normalized)

    idle_timeout = getattr(config, "rdp_idle_timeout", 0)
    if type(idle_timeout) is not int or idle_timeout < 0:
        raise ValueError("--rdp-idle-timeout must be a non-negative integer")
    # xorgxrdp converts seconds to signed 32-bit milliseconds for the Xorg timer.
    max_idle_seconds = (2**31 - 1) // 1000
    if idle_timeout > max_idle_seconds:
        raise ValueError(f"--rdp-idle-timeout cannot exceed {max_idle_seconds} seconds")
