"""Setup rules for hostnames and static addresses."""

from __future__ import annotations

import ipaddress
from typing import Any

from lib.validation import validate_network_interface_name, validate_system_hostname


def _validate_static_interface(value: str, version: int, flag: str) -> ipaddress.IPv4Interface | ipaddress.IPv6Interface:
    if "/" not in value:
        raise ValueError(f"{flag} requires CIDR notation with a prefix length")
    try:
        interface = ipaddress.ip_interface(value)
    except ValueError as exc:
        raise ValueError(f"Invalid {flag} address: {value}") from exc
    if interface.version != version:
        family = "IPv4" if version == 4 else "IPv6"
        raise ValueError(f"{flag} requires an {family} address")
    if interface.ip.is_unspecified or interface.ip.is_multicast:
        raise ValueError(f"Invalid {flag} address: {value}")
    if (
        version == 4
        and interface.network.prefixlen < 31
        and interface.ip in {interface.network.network_address, interface.network.broadcast_address}
    ):
        raise ValueError(f"{flag} must be a usable host address: {value}")
    return interface


def validate_network_setup_settings(config: Any) -> None:
    """Validate hostname, static network options and LAN source inference."""

    hostname = getattr(config, "system_hostname", None)
    ipv4_value = getattr(config, "static_ipv4", None)
    ipv6_value = getattr(config, "static_ipv6", None)
    gateway4_value = getattr(config, "network_gateway4", None)
    gateway6_value = getattr(config, "network_gateway6", None)
    dns_values = getattr(config, "network_dns", None) or []
    interface_name = getattr(config, "network_interface", None)
    activate_network = bool(getattr(config, "activate_network", False))

    if hostname:
        validate_system_hostname(hostname)

    network_requested = any(
        (ipv4_value, ipv6_value, gateway4_value, gateway6_value, dns_values, interface_name)
    )
    if getattr(config, "system_type", None) == "server_proxmox" and (hostname or network_requested):
        raise ValueError(
            "--hostname and static network options are not supported for server_proxmox; "
            "changing Proxmox node identity or bridge networking requires a node-specific plan"
        )

    ipv4_interface = _validate_static_interface(ipv4_value, 4, "--ip") if ipv4_value else None
    ipv6_interface = _validate_static_interface(ipv6_value, 6, "--ipv6") if ipv6_value else None

    if getattr(config, "lan_access", False) and not config.inferred_lan_access_sources():
        raise ValueError(
            "--lan-access could not infer a private target subnet; "
            "remove it and use --access-source explicitly"
        )

    if activate_network and not (ipv4_interface or ipv6_interface):
        raise ValueError("--activate-network requires --ip or --ipv6")

    if activate_network:
        setup_host = str(getattr(config, "host", "")).lower().rstrip(".")
        local_host = setup_host == "localhost"
        try:
            local_host = local_host or ipaddress.ip_address(setup_host).is_loopback
        except ValueError:
            pass
        if local_host:
            raise ValueError(
                "--activate-network must run from a separate controller so the new "
                "address can be verified externally"
            )

    if gateway4_value:
        if not ipv4_interface:
            raise ValueError("--gateway requires --ip")
        try:
            gateway4 = ipaddress.ip_address(gateway4_value)
        except ValueError as exc:
            raise ValueError(f"Invalid IPv4 gateway: {gateway4_value}") from exc
        if gateway4.version != 4 or gateway4.is_unspecified or gateway4.is_multicast:
            raise ValueError(f"Invalid IPv4 gateway: {gateway4_value}")
        if gateway4 == ipv4_interface.ip or gateway4 not in ipv4_interface.network:
            raise ValueError(
                f"IPv4 gateway must be another address in {ipv4_interface.network}"
            )
        if (
            ipv4_interface.network.prefixlen < 31
            and gateway4
            in {
                ipv4_interface.network.network_address,
                ipv4_interface.network.broadcast_address,
            }
        ):
            raise ValueError(f"IPv4 gateway must be a usable host address: {gateway4_value}")

    if gateway6_value:
        if not ipv6_interface:
            raise ValueError("--gateway6 requires --ipv6")
        try:
            gateway6 = ipaddress.ip_address(gateway6_value)
        except ValueError as exc:
            raise ValueError(f"Invalid IPv6 gateway: {gateway6_value}") from exc
        if gateway6.version != 6 or gateway6.is_unspecified or gateway6.is_multicast:
            raise ValueError(f"Invalid IPv6 gateway: {gateway6_value}")
        if gateway6 == ipv6_interface.ip or (
            not gateway6.is_link_local and gateway6 not in ipv6_interface.network
        ):
            raise ValueError(
                "IPv6 gateway must be link-local or another address in "
                f"{ipv6_interface.network}"
            )

    if not ipv4_interface and not ipv6_interface and (dns_values or interface_name):
        raise ValueError("A network DNS or interface option requires --ip or --ipv6")

    normalized_dns: set[str] = set()
    for dns_value in dns_values:
        try:
            dns_address = ipaddress.ip_address(dns_value)
        except ValueError as exc:
            raise ValueError(f"Invalid DNS server address: {dns_value}") from exc
        if dns_address.is_unspecified or dns_address.is_multicast:
            raise ValueError(f"Invalid DNS server address: {dns_value}")
        normalized = str(dns_address)
        if normalized in normalized_dns:
            raise ValueError(f"Duplicate DNS server address: {normalized}")
        normalized_dns.add(normalized)

    if interface_name:
        validate_network_interface_name(interface_name)

    if getattr(config, "hosted_node", None) and (ipv4_interface or ipv6_interface):
        try:
            setup_host = ipaddress.ip_address(str(getattr(config, "host", "")))
        except ValueError:
            if not ipv4_interface:
                raise ValueError(
                    "Proxmox provisioning requires a literal IPv4 setup target"
                )
            return
        if setup_host.version == 6 and not ipv4_interface:
            raise ValueError(
                "Proxmox provisioning currently requires an IPv4 target for the SSH handoff"
            )
        configured = ipv4_interface if setup_host.version == 4 else ipv6_interface
        if configured is None or configured.ip != setup_host:
            if activate_network:
                return
            raise ValueError(
                "For Proxmox provisioning, the literal setup host must match the address "
                "provided by --ip or --ipv6 unless --activate-network is used for an "
                "existing guest"
            )
