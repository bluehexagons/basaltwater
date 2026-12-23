"""Gogs addresses, ports and paths that setup, display and other services share."""

from __future__ import annotations

import ipaddress
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from lib.config import SetupConfig


GOGS_INSTALL_ROOT = "/opt/gogs"
DEFAULT_GOGS_PUBLIC_PORT = 3000
DEFAULT_GOGS_PROXY_BACKEND_PORT = 13000
DEFAULT_GOGS_DATA_PATH = "/var/lib/gogs"


def parse_gogs_spec(spec: str, *, strict: bool = False) -> tuple[str, int]:
    """Parse a Gogs 'DOMAIN[:port]' spec into (domain, port)."""
    normalized = spec.strip()
    if not normalized:
        raise ValueError("Gogs target spec must be a non-empty string")

    if normalized.isdigit():
        port = int(normalized)
        if strict and not 1 <= port <= 65535:
            raise ValueError(f"Invalid Gogs port: {normalized}")
        return "", port if 1 <= port <= 65535 else DEFAULT_GOGS_PUBLIC_PORT

    if ":" not in normalized:
        return normalized, DEFAULT_GOGS_PUBLIC_PORT

    domain, _, raw_port = normalized.rpartition(":")
    domain = domain.strip()
    raw_port = raw_port.strip()
    if not raw_port:
        return domain, DEFAULT_GOGS_PUBLIC_PORT

    try:
        port = int(raw_port)
    except ValueError as exc:
        if strict:
            raise ValueError(f"Invalid Gogs port: {raw_port}") from exc
        return domain, DEFAULT_GOGS_PUBLIC_PORT

    if strict and not 1 <= port <= 65535:
        raise ValueError(f"Invalid Gogs port: {raw_port}")
    if not 1 <= port <= 65535:
        return domain, DEFAULT_GOGS_PUBLIC_PORT
    return domain, port


def effective_gogs_ipv4_sources(config: SetupConfig) -> list[str]:
    """Return the effective source policy supported by Gogs' IPv4 listener."""
    sources: list[str] = []
    for source in config.effective_gogs_sources():
        network = ipaddress.ip_network(
            source if "/" in source else f"{source}/32",
            strict=False,
        )
        if network.version == 4:
            sources.append(str(network))
    return sources


def gogs_backend_port(config: SetupConfig, public_port: int) -> int:
    """Return the loopback HTTP port used behind direct TLS."""
    if config.enable_ssl:
        if public_port == DEFAULT_GOGS_PROXY_BACKEND_PORT:
            return DEFAULT_GOGS_PROXY_BACKEND_PORT + 1
        return DEFAULT_GOGS_PROXY_BACKEND_PORT
    return public_port
