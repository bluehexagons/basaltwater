"""Setup rules for Gogs."""

from __future__ import annotations

import ipaddress
import os
import re
from typing import TYPE_CHECKING

from lib.gogs_config import (
    DEFAULT_GOGS_DATA_PATH,
    GOGS_INSTALL_ROOT,
    effective_gogs_ipv4_sources,
    parse_gogs_spec,
)
from lib.validation import validate_filesystem_path, validate_network_ip_or_cidr
from lib.validators import validate_host

if TYPE_CHECKING:
    from lib.config import SetupConfig


def validate_gogs_settings(config: "SetupConfig") -> None:
    """Validate Gogs setup arguments before setup or patch execution."""
    gogs = config.gogs
    sources = config.gogs_sources or []
    if not gogs:
        if sources:
            raise ValueError("--gogs-source requires --gogs")
        return

    if len(gogs) not in (1, 2):
        raise ValueError("--gogs requires DOMAIN[:PORT] and optional DATA_PATH")

    spec = str(gogs[0]).strip()
    if not spec:
        raise ValueError("Gogs target spec must be a non-empty string")

    domain, port = parse_gogs_spec(spec, strict=True)
    if port == 80 and (
        domain
        or config.enable_ssl
        or config.enable_cloudflare
        or getattr(config, "include_web_server", False)
    ):
        raise ValueError(
            "Gogs port 80 is reserved for nginx HTTP ingress and TLS certificate "
            "validation; choose another --gogs port"
        )
    if domain and not validate_host(domain):
        raise ValueError(f"Invalid Gogs domain: {domain}")
    if domain:
        if sources:
            raise ValueError("--gogs-source is valid only for hostless Gogs")
        if not (config.enable_ssl or config.enable_cloudflare):
            raise ValueError(
                "Hostname-based Gogs requires --ssl or --cloudflare so credentials "
                "are not sent over plaintext HTTP"
            )
        if config.enable_ssl and not config.enable_cloudflare and config.effective_access_sources():
            raise ValueError(
                "Hostname-based Gogs with --ssl requires public port 80 for "
                "Let's Encrypt HTTP-01 validation; remove source restrictions "
                "or use --cloudflare for public HTTPS"
            )
        try:
            ipaddress.ip_address(domain)
        except ValueError:
            pass
        else:
            raise ValueError(
                "Hostname-based Gogs requires a DNS hostname; use --gogs :PORT "
                "for an IP-address deployment"
            )
    elif config.enable_cloudflare:
        raise ValueError("Hostless Gogs cannot use --cloudflare; supply a DNS hostname")

    normalized_sources: set[str] = set()
    for source in sources:
        normalized = validate_network_ip_or_cidr(source, "Gogs source")
        network = ipaddress.ip_network(
            normalized if "/" in normalized else f"{normalized}/32",
            strict=False,
        )
        if network.version != 4:
            raise ValueError("--gogs-source currently supports only private IPv4 sources")
        if network.is_global:
            raise ValueError(
                "--gogs-source must be private or otherwise non-global"
            )
        canonical_source = str(network)
        if canonical_source in normalized_sources:
            raise ValueError(f"Duplicate --gogs-source: {canonical_source}")
        normalized_sources.add(canonical_source)

    if not domain:
        for source in effective_gogs_ipv4_sources(config):
            network = ipaddress.ip_network(source, strict=False)
            if network.is_global:
                raise ValueError(
                    "Hostless Gogs access sources must be private or otherwise "
                    f"non-global: {source}"
                )

    data_path = DEFAULT_GOGS_DATA_PATH
    if len(gogs) == 2:
        data_path = str(gogs[1])
        if not os.path.isabs(data_path):
            raise ValueError(f"Gogs data path must be absolute: {data_path}")
        validate_filesystem_path(data_path, must_exist=False)

    validate_gogs_owned_directory(data_path)
    normalized_data_path = "/" + os.path.normpath(data_path).lstrip("/")
    if config.samba_metadata_cache:
        normalized_cache_path = "/" + os.path.normpath(config.samba_metadata_cache).lstrip("/")
        common_path = os.path.commonpath(
            (normalized_data_path, normalized_cache_path)
        )
        if common_path in {normalized_data_path, normalized_cache_path}:
            raise ValueError(
                "Samba metadata cache must not overlap the live Gogs data "
                f"path {data_path}"
            )
    for share_spec in config.samba_shares or []:
        if len(share_spec) < 3:
            continue
        share_name = share_spec[1]
        normalized_share_path = "/" + os.path.normpath(share_spec[2]).lstrip("/")
        common_path = os.path.commonpath(
            (normalized_data_path, normalized_share_path)
        )
        if common_path in {normalized_data_path, normalized_share_path}:
            raise ValueError(
                f"Samba share '{share_name}' at {share_spec[2]} must not overlap "
                f"the live Gogs data path {data_path}"
            )


def validate_gogs_owned_directory(path: str, *, account_home: bool = False) -> None:
    """Reject directories that Gogs must never take ownership of."""
    validate_filesystem_path(path, must_exist=False)
    if not os.path.isabs(path):
        raise ValueError(f"Gogs owned directory must be absolute: {path}")
    # POSIX preserves exactly two leading slashes in normpath; Linux resolves
    # them to the same root, so they must not bypass ownership/overlap checks.
    normalized_path = "/" + os.path.normpath(path).lstrip("/")
    protected_trees = (
        "/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/dev", "/proc",
        "/sys", "/run", "/boot", "/root", "/opt/basaltwater",
        "/var/lib/basaltwater", GOGS_INSTALL_ROOT,
    )
    shared_roots = {
        "/", "/home", "/var", "/var/lib", "/var/log", "/var/cache",
        "/srv", "/mnt", "/opt", "/tmp",
    }
    if (
        normalized_path in shared_roots
        or (not account_home and re.fullmatch(r"/home/[^/]+", normalized_path))
        or any(
            normalized_path == root or normalized_path.startswith(root + "/")
            for root in protected_trees
        )
    ):
        raise ValueError(
            "Gogs must use a dedicated data directory or account home outside "
            f"system, shared-root and Basaltwater runtime paths: {path}"
        )
