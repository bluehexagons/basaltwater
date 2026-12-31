"""Configuration validation shared by controller and target setup."""

from __future__ import annotations

import argparse
import ipaddress
import json
import re

from lib.privilege_auth import validate_auth
from lib.privilege_policy import DEFAULT_REQUEST_TTL_SECONDS, validate_policy

DEFAULT_PRIVILEGE_BROKER_PORT = 9444
AGENT_VM_PROFILES = frozenset({"agent_vm", "agent_vm_lite", "agent_code_vm", "agent_workstation"})


def resolve_approval_panel_args(args: argparse.Namespace, *, saved_port: int | None = None) -> None:
    """Select the independent password's listener before hashing or validation.

    Resolve against saved settings on patches so a password rotation keeps its
    custom port. The flag itself selects the listener even in a prompt-free dry run.
    """
    if not isinstance(getattr(args, "privilege_broker_password", None), str):
        return
    if getattr(args, "disable_privilege_broker", False):
        raise ValueError("Cannot change approval credentials while disabling the broker")
    if getattr(args, "disable_approval_panel", False):
        raise ValueError("Cannot change approval panel credentials while removing it")
    if getattr(args, "privilege_broker", None) in {None, 0}:
        args.privilege_broker = saved_port if saved_port is not None else DEFAULT_PRIVILEGE_BROKER_PORT
        print(f"The standalone password flag selects --approval-panel {args.privilege_broker}.")
    if getattr(args, "dry_run", False):
        print("  [DRY-RUN] Would set or replace the standalone approval panel password.")


def broker_enabled(config) -> bool:
    """Install the local engine whenever either approval surface needs it."""
    return not config.disable_privilege_broker and (
        config.web_panel_port is not None or config.privilege_broker_port is not None
    )


def integrated_approvals(config) -> bool:
    return broker_enabled(config) and config.web_panel_port is not None


def approval_origin(config) -> str:
    """Prefer the main panel for request review when it is installed."""
    if not integrated_approvals(config):
        return privilege_broker_origin(config)
    host = config.privilege_broker_host or config.target_host or config.host
    if "/" in host:
        host = str(ipaddress.IPv4Interface(host).ip)
    host = host.strip("[]").lower()
    displayed = f"[{host}]" if ":" in host else host
    scheme = "https" if config.enable_ssl else "http"
    return f"{scheme}://{displayed}:{config.web_panel_port}"


def privilege_broker_origin(config) -> str:
    """Build the approval origin from managed host metadata and its port."""
    host = config.privilege_broker_host or config.host
    if not config.privilege_broker_host and "/" in host:
        try:
            host = str(ipaddress.IPv4Interface(host).ip)
        except (ipaddress.AddressValueError, ipaddress.NetmaskValueError, TypeError) as exc:
            raise ValueError("Approval host CIDR must be a valid IPv4 address and prefix") from exc
    host = host.strip("[]").lower()
    displayed_host = f"[{host}]" if ":" in host else host
    return f"https://{displayed_host}:{config.privilege_broker_port}"


def saved_no_sudo(data: dict) -> bool | None:
    """Older records coupled both approval modes to removal of sudo."""
    legacy = data.get("brokered_agent", False)
    if type(legacy) is not bool:
        raise ValueError("brokered_agent must be a boolean")
    if legacy or ("no_sudo" not in data and data.get("privilege_broker_port") is not None):
        return True
    value = data.get("no_sudo")
    if value is not None and type(value) is not bool:
        raise ValueError("no_sudo must be a boolean")
    # Only the current command line can authorize --sudo.
    return True if value else None


def no_sudo_receipt(request_id: str) -> str:
    """Bind the target's inherited restriction to one private setup request."""
    if not re.fullmatch(r"[0-9a-f]{32}", request_id):
        raise ValueError("Invalid account policy request ID")
    return f"BASALTWATER_NO_SUDO={request_id}"


def preserve_no_sudo(config) -> None:
    """A full setup replay also needs an explicit --sudo to lift a restriction."""
    if config.no_sudo is None:
        config.no_sudo = True
        validate_broker_settings(config)


def _validate_vm_operator(config, option: str) -> None:
    if config.username == "root" or config.system_type not in AGENT_VM_PROFILES | {"custom_steps", "server_github_runner"}:
        raise ValueError(f"{option} requires a non-root agent or runner VM operator")
    if config.machine_type not in {"auto", "vm"}:
        raise ValueError(f"{option} is supported on VMs only")


def validate_broker_settings(config, *, partial_patch: bool = False) -> None:
    if config.no_sudo is not None:
        if type(config.no_sudo) is not bool:
            raise ValueError("no_sudo must be a boolean")
        option = "--no-sudo" if config.no_sudo else "--sudo"
        _validate_vm_operator(config, option)
        if config.nopasswd or config.harden_agent or config.harden_user:
            raise ValueError(f"{option} cannot be combined with --nopasswd or hardened modes")
    if type(config.integrated_broker) is not bool:
        raise ValueError("integrated_broker must be a boolean")
    if config.disable_approval_panel is not None and type(config.disable_approval_panel) is not bool:
        raise ValueError("disable_approval_panel must be a boolean")
    if config.disable_approval_panel:
        if config.privilege_broker_auth:
            raise ValueError("Cannot change approval panel credentials while removing it")
        config.privilege_broker_port = None
    if config.disable_privilege_broker:
        if config.privilege_broker_auth:
            raise ValueError("Cannot change approval credentials while disabling the broker")
        config.privilege_broker_port = None
        config.integrated_broker = False
        return
    if config.privilege_broker_auth:
        validate_auth(json.loads(config.privilege_broker_auth))
    if integrated_approvals(config):
        validate_policy({"version": 1, "machine": "0" * 32, "origin": approval_origin(config),
                         "requester_uid": 1000, "ttl_seconds": DEFAULT_REQUEST_TTL_SECONDS,
                         "services": {}, "reboot": "approve"})
    if config.integrated_broker:
        if config.system_type not in AGENT_VM_PROFILES or config.privilege_broker_port is not None:
            raise ValueError("Invalid integrated approval selection")
        if config.web_panel_port is None and (not partial_patch or config.disable_web_panel):
            raise ValueError("--privilege-broker requires --web-panel on agent VMs. Use --approval-panel for standalone approvals")
    if config.privilege_broker_port is None:
        return
    _validate_vm_operator(config, "--approval-panel")
    if config.nopasswd or config.harden_agent or config.harden_user:
        raise ValueError("--approval-panel cannot be combined with --nopasswd or hardened modes")
    if type(config.privilege_broker_port) is not int or not 1024 <= config.privilege_broker_port <= 65535:
        raise ValueError("--approval-panel port must be between 1024 and 65535")
    validate_policy({"version": 1, "machine": "0" * 32, "origin": privilege_broker_origin(config),
                     "requester_uid": 1000, "ttl_seconds": DEFAULT_REQUEST_TTL_SECONDS,
                     "services": {}, "reboot": "approve"})
    # The shared gateway reserves 8443 plus its automatic forward range.
    reserved = set(range(8443, 9000)) | {config.web_panel_port}
    if config.web_interfaces:
        reserved.add(config.web_interface_port)
    if config.device_pairing_providers:
        reserved.add(config.device_pairing_port)
    if config.privilege_broker_port in reserved:
        raise ValueError("Approval HTTPS port conflicts with another managed interface")
