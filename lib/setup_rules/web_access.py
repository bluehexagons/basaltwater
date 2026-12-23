"""Setup rules for inbound sources, web ports, agent web interfaces and the panel."""

from __future__ import annotations

import ipaddress
from typing import Any

from lib.validation import (
    validate_network_ip_or_cidr,
    validate_no_control_characters,
    validate_t3_bind_host,
)
from lib.validators import validate_username


def validate_access_source_settings(config: Any) -> None:
    """Validate the generic inbound-service source policy."""

    sources = getattr(config, "access_sources", None)
    if sources is None:
        sources = []
    if not isinstance(sources, list):
        raise ValueError("--access-source must contain one or more IPs or CIDRs")
    if not isinstance(getattr(config, "lan_access", False), bool):
        raise ValueError("lan_access must be a boolean")

    normalized_sources: set[str] = set()
    for source in sources:
        if not isinstance(source, str):
            raise ValueError("--access-source requires an IP address or CIDR")
        normalized = validate_network_ip_or_cidr(source, "access source")
        if normalized in normalized_sources:
            raise ValueError(f"Duplicate --access-source: {normalized}")
        normalized_sources.add(normalized)


def validate_web_port_settings(config: Any) -> None:
    """Validate managed TCP web ports and their default policy."""

    ports = getattr(config, "web_ports", None)
    default_ports = getattr(config, "default_web_ports", True)
    if not isinstance(default_ports, bool):
        raise ValueError("default_web_ports must be a boolean")
    if ports is None:
        return
    if not isinstance(ports, list):
        raise ValueError("--web-port must be a repeatable integer option")
    for port in ports:
        if not isinstance(port, int) or isinstance(port, bool):
            raise ValueError("--web-port must be an integer")
        if not 1 <= port <= 65535:
            raise ValueError("--web-port must be between 1 and 65535")


def validate_web_interface_settings(config: Any) -> None:
    """Validate explicit headless web-interface exposure settings."""

    validate_access_source_settings(config)
    validate_web_port_settings(config)

    interfaces = getattr(config, "web_interfaces", None) or []
    host = getattr(config, "web_interface_host", None)
    service_sources = getattr(config, "web_interface_sources", None) or []
    effective_sources = (
        config.effective_web_interface_sources()
        if hasattr(config, "effective_web_interface_sources")
        else service_sources
    )
    port = getattr(config, "web_interface_port", 3773)
    pairing_providers = getattr(config, "device_pairing_providers", None) or []
    pairing_port = getattr(config, "device_pairing_port", 3774)
    pairing_auth_file = getattr(config, "device_pairing_auth_file", None)
    pairing_auth_username = getattr(config, "device_pairing_auth_username", None)
    pairing_auth_password = getattr(config, "device_pairing_auth_password", None)
    pairing_payload = bool(getattr(config, "device_pairing_payload", False))
    if not interfaces:
        if host is not None or service_sources:
            raise ValueError(
                "--web-interface-host and --web-interface-source require --web-interface"
            )
        if port != 3773:
            raise ValueError(
                "--web-interface-port requires --web-interface"
            )
        if (
            pairing_providers
            or pairing_auth_file
            or pairing_auth_username
            or pairing_auth_password
            or pairing_payload
        ):
            raise ValueError("--device-pairing requires --web-interface")
        if pairing_port != 3774:
            raise ValueError("--device-pairing-port requires --device-pairing")
        return

    from lib.config import WEB_INTERFACES

    for interface in interfaces:
        if interface not in WEB_INTERFACES:
            raise ValueError(f"Unsupported web interface: {interface}")
    from lib.config import DEVICE_PAIRING_PROVIDERS

    for provider in pairing_providers:
        if provider not in DEVICE_PAIRING_PROVIDERS:
            raise ValueError(f"Unsupported device pairing provider: {provider}")
        if provider not in interfaces:
            raise ValueError(
                f"--device-pairing {provider} requires --web-interface {provider}"
            )
    if not pairing_providers:
        if pairing_port != 3774:
            raise ValueError("--device-pairing-port requires --device-pairing")
        if pairing_auth_file or pairing_auth_username or pairing_auth_password or pairing_payload:
            raise ValueError("Device-pairing authentication requires --device-pairing")
    else:
        if not isinstance(pairing_port, int) or isinstance(pairing_port, bool):
            raise ValueError("--device-pairing-port must be an integer")
        if not 1 <= pairing_port <= 65535:
            raise ValueError("--device-pairing-port must be between 1 and 65535")
        if pairing_port == port:
            raise ValueError(
                "--device-pairing-port must differ from --web-interface-port"
            )
        if pairing_auth_file and (
            pairing_auth_username is not None or pairing_auth_password is not None
        ):
            raise ValueError(
                "--device-pairing-auth-file cannot be combined with interactive credentials"
            )
        if pairing_auth_username is not None or pairing_auth_password is not None:
            if not pairing_auth_username or not pairing_auth_password:
                raise ValueError(
                    "Device-pairing Basic Auth requires a non-empty username and password"
                )
        if bool(pairing_auth_username) != bool(pairing_auth_password):
            raise ValueError(
                "Device-pairing Basic Auth requires both a username and password"
            )
        if pairing_auth_username:
            if not validate_username(pairing_auth_username):
                raise ValueError(
                    f"Invalid device-pairing username: {pairing_auth_username}"
                )
            validate_no_control_characters(
                pairing_auth_password, "Device-pairing password"
            )
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("--web-interface-port must be between 1 and 65535")
    if not isinstance(host, str) or not host:
        raise ValueError("--web-interface-host must be a non-empty IP address")
    normalized_host = host.lower()
    if "t3code" in interfaces:
        normalized_host = validate_t3_bind_host(host)
    elif normalized_host != "localhost":
        normalized_host = validate_network_ip_or_cidr(host, "web interface bind address")
    loopback = normalized_host in {"127.0.0.1", "::1", "localhost"}
    if "t3code" in interfaces and normalized_host != "localhost":
        loopback = ipaddress.ip_address(normalized_host).is_loopback
    # Lite uses a service-specific allowlist for the managed HTTPS proxy even
    # when both of its HTTP upstreams listen only on loopback.
    if loopback and service_sources and getattr(config, "system_type", None) != "agent_vm_lite":
        raise ValueError(
            "--web-interface-source requires a non-loopback web interface bind"
        )
    if not loopback and not effective_sources:
        raise ValueError(
            "A non-loopback web interface bind requires --access-source or "
            "--web-interface-source"
        )

    seen_sources: set[str] = set()
    for source in effective_sources:
        normalized = validate_network_ip_or_cidr(source, "web interface source")
        network = ipaddress.ip_network(
            normalized if "/" in normalized else f"{normalized}/32",
            strict=False,
        )
        if network.is_global:
            raise ValueError(
                "--web-interface-source must be a private or otherwise non-global network"
            )
        canonical = str(network)
        if canonical in seen_sources:
            raise ValueError(f"Duplicate --web-interface-source: {canonical}")
        seen_sources.add(canonical)


def validate_web_panel_settings(config: Any) -> None:
    """Validate the optional authenticated web panel listener and secret."""

    port = getattr(config, "web_panel_port", None)
    password = getattr(config, "web_panel_auth_password", None)
    payload = bool(getattr(config, "web_panel_payload", False))
    notification_ingest = getattr(config, "web_panel_notification_ingest", None)
    disabled = bool(getattr(config, "disable_web_panel", False))
    if notification_ingest is not None and not isinstance(
        notification_ingest, bool
    ):
        raise ValueError("web_panel_notification_ingest must be a boolean")
    if port is None:
        if password is not None or payload:
            raise ValueError("--web-panel-password requires --web-panel")
        if notification_ingest is True:
            raise ValueError("--web-panel-notification-ingest requires --web-panel")
        return
    if disabled:
        raise ValueError("--web-panel cannot be combined with --no-web-panel")
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ValueError("--web-panel PORT must be between 1 and 65535")
    if port == 8443:
        raise ValueError(
            "--web-panel PORT 8443 is reserved for the shared internal HTTPS host"
        )
    if getattr(config, "system_type", None) == "server_proxmox" and port == 8006:
        raise ValueError("--web-panel PORT 8006 is reserved for the Proxmox web UI")
    if notification_ingest is True and getattr(config, "enable_ssl", None) is not True:
        raise ValueError("--web-panel-notification-ingest requires --ssl")
    if password is not None:
        if not isinstance(password, str) or not password:
            raise ValueError("--web-panel-password must not be empty")
        validate_no_control_characters(password, "Web panel password")
    if getattr(config, "web_interfaces", None) and port == getattr(
        config, "web_interface_port", 3773
    ):
        raise ValueError(
            "--web-panel PORT must differ from --web-interface-port"
        )
    if getattr(config, "device_pairing_providers", None) and port == getattr(
        config, "device_pairing_port", 3774
    ):
        raise ValueError(
            "--web-panel PORT must differ from --device-pairing-port"
        )
