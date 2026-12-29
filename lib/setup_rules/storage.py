"""Setup rules for Samba shares, mounts, sync and scrub jobs."""

from __future__ import annotations

import ipaddress
import os
import re
from typing import TYPE_CHECKING, Any, Callable, Optional, cast

from lib.plugin_registry import resolve_validator
from lib.task_utils import parse_backup_options
from lib.validation import (
    validate_database_path,
    validate_filesystem_path,
    validate_network_ip_or_cidr,
    validate_no_control_characters,
    validate_redundancy_percentage,
)
from lib.validators import validate_host, validate_username

if TYPE_CHECKING:
    from lib.config import SetupConfig


def validate_sync_specs(sync_specs: Optional[list[list[str]]]) -> None:
    """Validate sync specs before setup or patch execution."""

    if not sync_specs:
        return

    parse_sync_spec = cast(
        Callable[[list[str]], dict[str, Any]],
        resolve_validator("parse_sync_spec"),
    )

    for sync_spec in sync_specs:
        sync_config = parse_sync_spec(sync_spec)
        validate_filesystem_path(sync_config["source"], must_exist=False)
        validate_filesystem_path(sync_config["destination"], must_exist=False)


def validate_backup_specs(backup_specs: Optional[list[list[str]]]) -> None:
    """Validate backup paths and schedules with the mirror parser, then their options."""

    for spec in backup_specs or []:
        if len(spec) < 3:
            raise ValueError("--backup requires SOURCE DESTINATION INTERVAL [keep=N] [git=include]")
        validate_sync_specs([spec[:3]])
        parse_backup_options(spec[3:])


def validate_scrub_specs(scrub_specs: Optional[list[list[str]]]) -> None:
    """Validate scrub specs before setup or patch execution."""

    if not scrub_specs:
        return

    parse_scrub_spec = cast(
        Callable[[list[str]], dict[str, Any]],
        resolve_validator("parse_scrub_spec"),
    )

    for scrub_spec in scrub_specs:
        scrub_config = parse_scrub_spec(scrub_spec)
        validate_filesystem_path(scrub_config["directory"], must_exist=False)
        validate_database_path(scrub_config["database_path"])
        validate_redundancy_percentage(scrub_config["redundancy"])


def validate_smb_mount_specs(smb_mounts: Optional[list[list[str]]]) -> None:
    """Validate SMB mount specs before setup or patch execution."""

    if not smb_mounts:
        return
    parse_smb_mount_spec = cast(
        Callable[[Optional[list[str]]], dict[str, Any]],
        resolve_validator("parse_smb_mount_spec"),
    )

    mountpoints: set[str] = set()
    for mount_spec in smb_mounts:
        mount_config = parse_smb_mount_spec(mount_spec)
        mountpoint = mount_config["mountpoint"]
        validate_filesystem_path(mountpoint, must_exist=False)
        normalized_mountpoint = os.path.normpath(mountpoint)
        if normalized_mountpoint != mountpoint or not normalized_mountpoint.startswith("/mnt/"):
            raise ValueError(
                "SMB mountpoint must be a normalized directory below /mnt: "
                f"{mountpoint}"
            )
        if normalized_mountpoint in mountpoints:
            raise ValueError(f"Duplicate SMB mountpoint: {mountpoint}")
        mountpoints.add(normalized_mountpoint)
        if not validate_host(mount_config["ip"]):
            raise ValueError(f"Invalid SMB mount host: {mount_config['ip']}")
        if not mount_config["username"] or not mount_config["password"]:
            raise ValueError("SMB mount credentials must include a non-empty username and password")
        validate_no_control_characters(mount_config["username"], "SMB mount username")
        validate_no_control_characters(mount_config["password"], "SMB mount password")
        if (
            not mount_config["share"]
            or "/" in mount_config["share"]
            or "\\" in mount_config["share"]
            or any(char.isspace() for char in mount_config["share"])
        ):
            raise ValueError(f"Invalid share name (cannot contain /, \\, or spaces): {mount_config['share']}")
        validate_no_control_characters(mount_config["subdir"], "SMB mount subdirectory")
        if mount_config["subdir"] and not mount_config["subdir"].startswith("/"):
            raise ValueError(f"Subdirectory must start with /: {mount_config['subdir']}")


def validate_samba_share_specs(
    samba_shares: Optional[list[list[str]]],
    share_credentials: Optional[list[list[str]]] = None,
    *,
    require_passwords: bool = True,
) -> None:
    """Validate setup shares or credential-free access changes."""

    if not require_passwords and share_credentials:
        raise ValueError("Access-only share changes must not include credentials")

    if not samba_shares:
        return

    parse_share_credentials = cast(
        Callable[[Optional[list[list[str]]]], dict[str, str]],
        resolve_validator("parse_share_credentials"),
    )
    parse_share_spec = cast(
        Callable[..., dict[str, Any]],
        resolve_validator("parse_share_spec"),
    )

    credentials = parse_share_credentials(share_credentials)

    share_names: set[str] = set()
    share_roots: list[str] = []
    for share_spec in samba_shares:
        share_config = (parse_share_spec(share_spec, credentials) if require_passwords else
                        parse_share_spec(share_spec, credentials, require_passwords=False))
        share_name = share_config["share_name"]
        validate_samba_share_name(share_name)
        if share_name in share_names:
            raise ValueError(f"Duplicate Samba share name: {share_name}")
        share_names.add(share_name)

        if not share_config["paths"]:
            raise ValueError(f"No paths specified for share: {share_name}")

        if len(share_config["paths"]) != 1:
            raise ValueError("Samba shares support exactly one path; create one --share per directory")

        for path in cast(list[str], share_config["paths"]):
            if not os.path.isabs(path):
                raise ValueError(f"Share path must be absolute: {path}")
            normalized_path = "/" + os.path.normpath(path).lstrip("/")
            if normalized_path == "/":
                raise ValueError("Samba share path must not be the filesystem root")
            validate_filesystem_path(path, must_exist=False)
            for previous_root in share_roots:
                if os.path.commonpath((normalized_path, previous_root)) in {
                    normalized_path, previous_root,
                }:
                    raise ValueError(
                        "Overlapping Samba share roots are not supported: "
                        f"{previous_root}, {path}"
                    )
            share_roots.append(normalized_path)

        if not share_config["users"]:
            raise ValueError(f"No users specified for share: {share_name}")
        for user in cast(list[dict[str, str]], share_config["users"]):
            username = user["username"]
            password = user["password"]
            if not validate_username(username):
                raise ValueError(f"Invalid Samba username: {username}")
            if require_passwords and not password:
                raise ValueError(f"Samba password must not be empty for user: {username}")
            validate_no_control_characters(username, "Samba username")
            validate_no_control_characters(password, "Samba password")


def validate_samba_settings(config: "SetupConfig") -> None:
    """Validate Samba-specific network policy before remote execution."""

    sources = config.samba_sources or []
    if sources and not config.enable_samba:
        raise ValueError("--samba-source requires --samba")

    normalized_sources: set[str] = set()
    for source in sources:
        normalized = validate_network_ip_or_cidr(source, "Samba source")
        canonical_source = (
            str(ipaddress.ip_network(normalized, strict=False))
            if "/" in normalized
            else str(ipaddress.ip_address(normalized))
        )
        if canonical_source in normalized_sources:
            raise ValueError(f"Duplicate --samba-source: {canonical_source}")
        normalized_sources.add(canonical_source)

    cache_path = config.samba_metadata_cache
    if not cache_path:
        return
    if not config.enable_samba:
        raise ValueError("--samba-metadata-cache requires --samba")
    if not os.path.isabs(cache_path):
        raise ValueError(f"Samba metadata cache path must be absolute: {cache_path}")
    if os.path.normpath(cache_path) == "/":
        raise ValueError("Samba metadata cache path must not be the filesystem root")
    validate_filesystem_path(cache_path, must_exist=False)

    normalized_cache = os.path.normpath(cache_path)
    for share_spec in config.samba_shares or []:
        if len(share_spec) < 3:
            continue
        normalized_share = os.path.normpath(share_spec[2])
        common_path = os.path.commonpath((normalized_cache, normalized_share))
        if common_path in {normalized_cache, normalized_share}:
            raise ValueError(
                "Samba metadata cache must not overlap share path "
                f"{share_spec[2]}"
            )


def validate_samba_share_name(share_name: str) -> None:
    """Validate a Samba share name used in config sections and Unix groups."""

    validate_no_control_characters(share_name, "Samba share name")
    if not share_name or "/" in share_name or "\\" in share_name or " " in share_name:
        raise ValueError(
            f"Invalid Samba share name (cannot contain /, \\, or spaces): {share_name}"
        )
    if not re.fullmatch(r"[A-Za-z0-9._-]+", share_name):
        raise ValueError(
            "Invalid Samba share name (use only letters, numbers, dots, "
            f"underscores, and hyphens): {share_name}"
        )
    if len(f"smb_{share_name}_write") > 32:
        raise ValueError(f"Samba share name is too long for its Unix group: {share_name}")


def validate_samba_share_credentials(config: "SetupConfig") -> None:
    """Validate Samba share credentials through the plugin registry."""

    validator = cast(
        Callable[["SetupConfig"], None],
        resolve_validator("validate_samba_share_credentials"),
    )
    validator(config)
