"""Checks for single values: paths, names, sizes and network values.

Rules that compare settings with each other belong in ``lib.setup_rules``.
"""

from __future__ import annotations

import os
import re
from typing import Optional


_CONTROL_CHARACTER_PATTERN = re.compile(r"[\x00-\x1f\x7f]")
_MULTILINE_CONTROL_CHARACTER_PATTERN = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def has_control_characters(value: str, *, allow_multiline: bool = False) -> bool:
    """Return True when ``value`` contains disallowed ASCII control characters."""

    pattern = (
        _MULTILINE_CONTROL_CHARACTER_PATTERN
        if allow_multiline
        else _CONTROL_CHARACTER_PATTERN
    )
    return pattern.search(value) is not None


def validate_no_control_characters(value: str, name: str) -> None:
    """Reject values that could add lines to generated configuration files."""

    if _CONTROL_CHARACTER_PATTERN.search(value) is not None:
        raise ValueError(f"{name} must not contain control characters")


def validate_github_runner_repository(value: object) -> str:
    """Accept a single github.com OWNER/REPO, never a URL or organization."""
    from lib.validators import validate_github_login

    if not isinstance(value, str) or value.count("/") != 1:
        raise ValueError("--ci-repository requires OWNER/REPO on github.com")
    owner, repository = value.split("/")
    if (not validate_github_login(owner) or repository in {".", ".."}
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", repository)):
        raise ValueError("--ci-repository requires OWNER/REPO on github.com")
    return value


def validate_github_runner_labels(value: object) -> None:
    if (not isinstance(value, list) or len(value) > 20
            or any(not isinstance(label, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", label)
                   for label in value)):
        raise ValueError("GitHub runner labels must be up to 20 simple labels of 1–64 characters")


def validate_github_runner_group(value: object) -> str:
    """Accept a bounded runner-group name, including GitHub's default group."""
    if (not isinstance(value, str) or not 1 <= len(value) <= 100 or value != value.strip()
            or _CONTROL_CHARACTER_PATTERN.search(value) is not None):
        raise ValueError("--ci-runner-group requires a trimmed group name of 1–100 characters")
    return value


def validate_runner_registration_token(value: object) -> bytes:
    """Validate the one-time input without including it in an error."""
    if (not isinstance(value, bytes) or not re.fullmatch(rb"[A-Za-z0-9_-]{20,4096}", value)
            or value.startswith((b"ghp_", b"github_pat_", b"gho_", b"ghu_", b"ghs_", b"ghr_"))):
        raise ValueError("Invalid short-lived runner registration token")
    return value


def validate_systemd_exec_command(
    value: str,
    name: str = "systemd ExecStart command",
) -> str:
    """Reject command text that can bypass a generated unit's isolation.

    systemd treats ``+`` and ``!`` before an executable as privilege-control
    prefixes. They override ``User=``, ``Group=``, and some sandbox settings,
    so repository-controlled commands must never be allowed to use them.
    """

    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    validate_no_control_characters(value, name)
    prefix_match = re.match(r"^\s*([@:+!\-]+)", value)
    if prefix_match and ({"+", "!"} & set(prefix_match.group(1))):
        raise ValueError(
            f"{name} must not use systemd privilege-control prefixes '+' or '!'"
        )
    return value


MOUNT_PATH_PATTERN = re.compile(r"^/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")


def validate_filesystem_path(path: str, must_exist: bool = False, check_writable: bool = False) -> None:
    """Validate filesystem path with extended checks.
    
    Args:
        path: Path to validate
        must_exist: If True, path must exist
        check_writable: If True, path must be writable
        
    Raises:
        ValueError: If validation fails
    """
    if not path:
        raise ValueError("Path must be a non-empty string")

    validate_no_control_characters(path, "Path")

    if must_exist and not os.path.exists(path):
        raise ValueError(f"Path does not exist: {path}")
    
    if check_writable:
        if os.path.exists(path):
            if not os.access(path, os.W_OK):
                raise ValueError(f"Path is not writable: {path}")
        else:
            # Check parent directory for writability
            parent = os.path.dirname(path)
            if not os.path.exists(parent):
                raise ValueError(f"Parent directory does not exist: {parent}")
            if not os.access(parent, os.W_OK):
                raise ValueError(f"Parent directory is not writable: {parent}")


_CHANNEL_VERSION_PATTERN = re.compile(
    r"^v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"(?:[-+][0-9A-Za-z.-]+)?$"
)
_CHANNEL_BRANCH_PATTERN = re.compile(r"^[A-Za-z0-9_](?:[A-Za-z0-9._/-]*[A-Za-z0-9_])?$")
_CHANNEL_COMMIT_PATTERN = re.compile(r"^[0-9A-Fa-f]{4,64}$")


def validate_channel(channel: str) -> str:
    """Validate and return a Basaltwater release channel selector."""

    if not isinstance(channel, str) or not channel:
        raise ValueError("Channel must be a non-empty string")
    validate_no_control_characters(channel, "Channel")

    if channel in {"stable", "dev"}:
        return channel

    if channel.startswith("v"):
        if not _CHANNEL_VERSION_PATTERN.fullmatch(channel):
            raise ValueError(
                "Version channels must use a semantic version such as v1.2.3"
            )
        return channel

    if channel.startswith("branch-"):
        branch = channel.removeprefix("branch-")
        if (
            not _CHANNEL_BRANCH_PATTERN.fullmatch(branch)
            or branch.startswith(".")
            or branch.endswith(".")
            or ".." in branch
            or "//" in branch
            or "@{" in branch
        ):
            raise ValueError(f"Invalid branch channel: {channel}")
        return channel

    if channel.startswith("commit-"):
        commit = channel.removeprefix("commit-")
        if not _CHANNEL_COMMIT_PATTERN.fullmatch(commit):
            raise ValueError(
                "Commit channels must contain a hexadecimal commit hash"
            )
        return channel

    raise ValueError(
        "Unknown channel; use stable, dev, v<version>, branch-<branch>, "
        "or commit-<hash>"
    )


def validate_database_path(db_path: str) -> None:
    """Validate database path for parity file storage.
    
    The database path is a directory (e.g. .pardatabase) used to store parity
    files.  It may live inside the protected directory as a hidden subdirectory,
    which is the common usage pattern.
    
    Args:
        db_path: Database directory path to validate
        
    Raises:
        ValueError: If validation fails
    """
    # Don't require existence - database may not exist on first run
    validate_filesystem_path(db_path, must_exist=False)


def validate_service_name_uniqueness(service_name: str, existing_services: list[str]) -> bool:
    """Validate service name uniqueness and format.
    
    Args:
        service_name: Service name to validate
        existing_services: List of existing service names
        
    Returns:
        True if validation passes
        
    Raises:
        ValueError: If validation fails
    """
    if not service_name:
        raise ValueError("Service name must be a non-empty string")
    
    # Systemd unit names allow letters, digits, hyphens, underscores, and dots.
    # Max 255 chars (well within systemd limits).
    pattern = r'^[a-z_][a-z0-9_.-]{0,254}$'
    if not re.match(pattern, service_name):
        raise ValueError(f"Service name '{service_name}' must follow pattern: {pattern}")
    
    if service_name in existing_services:
        raise ValueError(f"Service name '{service_name}' already exists")
    
    # Check for systemd reserved names
    systemd_reserved = ['system', 'user', 'service', 'target', 'slice', 'scope']
    if service_name in systemd_reserved:
        raise ValueError(f"Service name '{service_name}' is reserved by systemd")
    
    return True


def validate_redundancy_percentage(redundancy: str) -> int:
    """Validate and convert redundancy percentage to integer.
    
    Args:
        redundancy: Redundancy percentage as string
        
    Returns:
        int: Validated redundancy percentage
        
    Raises:
        ValueError: If validation fails
    """
    if not redundancy:
        raise ValueError("Redundancy must be a non-empty string")
    
    # Remove % symbol if present
    redundancy_clean = redundancy.strip().rstrip('%')
    
    try:
        redundancy_int = int(redundancy_clean)
    except ValueError as e:
        raise ValueError(f"Redundancy must be a valid integer: {redundancy}") from e
    
    if not 0 <= redundancy_int <= 100:
        raise ValueError(f"Redundancy percentage must be between 0 and 100: {redundancy_int}")
    
    return redundancy_int


def validate_workspace_dir(path: str) -> None:
    """Validate a workspace directory path for CLI entry points."""

    if not path:
        raise ValueError("Workspace path must be a non-empty string")

    expanded_path = os.path.abspath(os.path.expanduser(path))
    validate_filesystem_path(expanded_path, must_exist=False)

    if os.path.exists(expanded_path):
        if not os.path.isdir(expanded_path):
            raise ValueError(f"Workspace path is not a directory: {expanded_path}")
        if not os.access(expanded_path, os.W_OK):
            raise ValueError(f"Workspace path is not writable: {expanded_path}")
        return

    existing_parent = expanded_path
    while not os.path.exists(existing_parent):
        parent = os.path.dirname(existing_parent)
        if parent == existing_parent:
            break
        existing_parent = parent

    if not os.path.isdir(existing_parent):
        raise ValueError(f"Workspace parent is not a directory: {existing_parent}")
    if not os.access(existing_parent, os.W_OK):
        raise ValueError(f"Workspace parent is not writable: {existing_parent}")


def validate_network_port(port: int, name: str = "port", *, minimum: int = 1) -> int:
    """Validate a literal network port without accepting booleans or strings."""
    if type(port) is not int or not minimum <= port <= 65535:
        raise ValueError(f"{name} must be an integer between {minimum} and 65535")
    return port


def validate_cloudflare_tunnel_name(name: str) -> str:
    """Validate the name accepted by the interactive tunnel wizard."""
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
        raise ValueError("Tunnel name must use 1–64 letters, digits, hyphens, or underscores")
    return name


def validate_git_ref_name(ref: str) -> str:
    """Validate a branch or tag name before constructing an explicit refspec."""
    if (
        not isinstance(ref, str)
        or len(ref) > 1024
        or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._/-]*", ref)
        or ref.endswith(".")
        or ".." in ref
        or any(not part or part.startswith(".") or part.endswith(".lock") for part in ref.split("/"))
    ):
        raise ValueError("Invalid deployment Git branch or tag name")
    return ref


def validate_deploy_git_url(git_url: str) -> None:
    """Keep credentials and option-like values out of deployment Git URLs."""
    if not isinstance(git_url, str) or not git_url or not git_url.strip():
        raise ValueError("Deploy git URL must be a non-empty string")
    if git_url != git_url.strip():
        raise ValueError("Deploy git URL must be trimmed")
    validate_no_control_characters(git_url, "Deploy git URL")
    if git_url.startswith("-"):
        raise ValueError("Deploy git URL must not start with an option")
    from urllib.parse import urlparse
    from lib.deploy_utils import parse_repository_source, repository_stage_name

    repository_url, _ref = parse_repository_source(git_url)
    parsed = urlparse(repository_url)
    if parsed.query:
        raise ValueError("Deploy git URL must not contain a query")
    if parsed.scheme != "ssh" and "@" in parsed.netloc:
        raise ValueError("Deploy git URL must not contain embedded credentials")
    if parsed.scheme == "ssh" and parsed.password is not None:
        raise ValueError("Deploy SSH URL must not contain an embedded password")
    try:
        repository_stage_name(git_url)
    except ValueError as exc:
        raise ValueError("Deploy git URL has an unsafe repository name") from exc


def validate_t3_bind_host(host: str) -> str:
    """Require a T3 listener that also permits literal loopback management."""
    import ipaddress

    if isinstance(host, str) and host.lower() == "localhost":
        return "localhost"
    normalized = validate_network_ip(host, "T3 Code bind address")
    address = ipaddress.ip_address(normalized)
    if not (address.is_loopback or address.is_unspecified):
        raise ValueError(
            "T3 Code does not support a specific non-loopback bind address; "
            "use --web-interface-host 0.0.0.0 or :: with --access-source or "
            "--web-interface-source to allow trusted sources, or use a loopback bind"
        )
    return normalized


def validate_ssl_email(email: Optional[str]) -> None:
    """Validate the optional SSL registration email before setup or patch execution."""

    if not email:
        return

    from lib.notifications import NotificationConfig, validate_notification_config

    try:
        validate_notification_config(NotificationConfig(type="mailbox", target=email))
    except ValueError as exc:
        raise ValueError(f"Invalid SSL email address: {email}") from exc


def validate_notification_level(notification_level: object) -> None:
    """Validate the optional system-wide outbound notification threshold."""

    from lib.notifications import normalize_notification_level

    normalize_notification_level(notification_level)


def validate_apt_packages(packages: Optional[list[str]]) -> None:
    """Validate custom apt package names before setup or patch execution."""

    if not packages:
        return

    for package in packages:
        validate_package_name(package, name="--apt-install")


def validate_timezone_name(timezone: Optional[str]) -> None:
    """Validate a timezone identifier before setup or patch execution."""

    if not timezone:
        return

    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        ZoneInfo(timezone)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Invalid timezone: {timezone}") from exc


def validate_positive_integer(value: str, name: str = "value") -> int:
    """Validate and convert string to positive integer.
    
    Args:
        value: String value to validate
        name: Name of the value for error messages
        
    Returns:
        int: Validated positive integer
        
    Raises:
        ValueError: If validation fails
    """
    if not value:
        raise ValueError(f"{name} must be a non-empty string")
    
    try:
        value_int = int(value.strip())
    except ValueError as e:
        raise ValueError(f"{name} must be a valid integer: {value}") from e
    
    if value_int <= 0:
        raise ValueError(f"{name} must be positive: {value_int}")

    return value_int


_MEMORY_PATTERN = re.compile(r'^\d+(?:\.\d+)?[KMGT]$', re.IGNORECASE)
_INTEGER_SIZE_PATTERN = re.compile(r'^\d+[KMGT]$', re.IGNORECASE)
_MEMORY_UNIT_TO_KIB = {
    "K": 1,
    "M": 1024,
    "G": 1024 * 1024,
    "T": 1024 * 1024 * 1024,
}
_PACKAGE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+.-]*$")
_ARCH_PACKAGE_NAME_PATTERN = re.compile(r"[A-Za-z0-9@_+][A-Za-z0-9@_+.-]*")
_ENVIRONMENT_VARIABLE_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_NETWORK_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_NETWORK_PROVIDER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")
_NETWORK_INTERFACE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,14}$")
_PROXMOX_STORAGE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_VM_STORAGE_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9-]{0,16}$")
_HOSTNAME_LABEL_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_GIT_AUTHOR_EMAIL_PATTERN = re.compile(r"^[^<>@\s]+@[^<>@\s]+$")


def validate_git_author_name(value: str) -> str:
    """Validate a Git author name copied into target-user configuration."""

    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("Git user.name must be a non-empty trimmed string")
    validate_no_control_characters(value, "Git user.name")
    if len(value) > 256 or "<" in value or ">" in value:
        raise ValueError("Git user.name is invalid")
    return value


def validate_git_author_email(value: str) -> str:
    """Validate a Git author email copied into target-user configuration."""

    if (
        not isinstance(value, str)
        or len(value) > 320
        or value != value.strip()
        or not _GIT_AUTHOR_EMAIL_PATTERN.fullmatch(value)
    ):
        raise ValueError("Git user.email must be a valid email address")
    validate_no_control_characters(value, "Git user.email")
    return value


def parse_memory_mib(value: str, name: str = "memory") -> int:
    """Validate a binary memory size and return an exact whole-MiB value."""

    if not value:
        raise ValueError(f"{name} must be a non-empty string")
    if not _MEMORY_PATTERN.fullmatch(value):
        raise ValueError(
            f"Invalid {name} value '{value}' (e.g. 2G, 1.5G, 512M, 1T)"
        )

    whole, separator, fraction = value[:-1].partition(".")
    scale = 10 ** len(fraction) if separator else 1
    amount_numerator = int(whole + fraction)
    memory_kib_numerator = (
        amount_numerator * _MEMORY_UNIT_TO_KIB[value[-1].upper()]
    )
    if memory_kib_numerator <= 0:
        raise ValueError(f"{name} must be positive")
    mib_denominator = scale * 1024
    if memory_kib_numerator % mib_denominator:
        raise ValueError(
            f"{name} value '{value}' must resolve to a whole MiB"
        )
    return memory_kib_numerator // mib_denominator


def validate_memory_string(value: str, name: str = "memory") -> None:
    """Validate a memory string like '2G', '1.5G', '512M', or '1024K'.

    Args:
        value: Memory string to validate
        name: Field name for error messages

    Raises:
        ValueError: If validation fails
    """
    parse_memory_mib(value, name)


def validate_proxmox_storage_name(
    value: str,
    name: str = "--image-storage",
) -> None:
    """Validate a Proxmox storage ID before it enters a remote command."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty storage ID")
    if not _PROXMOX_STORAGE_NAME_PATTERN.fullmatch(value):
        raise ValueError(
            f"Invalid {name} storage ID '{value}'; use letters, numbers, '.', '_' or '-'"
        )


def validate_vm_storage_name(value: str) -> str:
    """Validate a logical VM data-disk name that fits its Proxmox serial."""

    if not isinstance(value, str) or not _VM_STORAGE_NAME_PATTERN.fullmatch(value):
        raise ValueError(
            "VM data-disk names must start with a lowercase letter, contain only "
            "lowercase letters, numbers, or '-', and be at most 17 characters"
        )
    if value in {"root", "template"}:
        raise ValueError(f"'{value}' is reserved and cannot name a VM data disk")
    return value


def memory_string_kib(value: str, name: str) -> int:
    """Validate an integer storage-size string and return its value in KiB."""
    if not value:
        raise ValueError(f"{name} must be a non-empty string")
    if not _INTEGER_SIZE_PATTERN.fullmatch(value):
        raise ValueError(
            f"Invalid {name} value '{value}' (e.g. 2G, 512M, 1T)"
        )
    amount = int(value[:-1])
    if amount <= 0:
        raise ValueError(f"{name} must be positive")
    return amount * _MEMORY_UNIT_TO_KIB[value[-1].upper()]


def validate_package_name(value: str, name: str = "package") -> str:
    """Validate a package name used in apt/system package lookups."""
    normalized_value = value.strip()
    if not normalized_value:
        raise ValueError(f"{name} must be a non-empty string")

    if not _PACKAGE_NAME_PATTERN.match(normalized_value):
        raise ValueError(f"Invalid {name} name: {value}")

    return normalized_value


def validate_arch_package_name(value: str) -> str:
    """Validate a literal Arch pkgname, including underscores and '@'."""
    if not isinstance(value, str) or not _ARCH_PACKAGE_NAME_PATTERN.fullmatch(value):
        raise ValueError(f"Invalid Arch package name: {value}")
    return value


_DEBIAN_CODENAME_PATTERN = re.compile(r"^[a-z][a-z0-9-]{0,31}$")


def validate_debian_codename(value: str) -> str:
    """Validate a Debian release codename used in APT source suites."""

    if not isinstance(value, str) or not _DEBIAN_CODENAME_PATTERN.fullmatch(value):
        raise ValueError(f"Invalid Debian release codename: {value}")
    return value


def validate_environment_variable_name(
    value: str,
    name: str = "environment variable",
) -> str:
    """Validate a shell environment variable name without normalizing it."""

    if not isinstance(value, str) or not _ENVIRONMENT_VARIABLE_NAME_PATTERN.fullmatch(value):
        raise ValueError(
            f"Invalid {name} name {value!r}; expected a letter or underscore "
            "followed by letters, digits, or underscores"
        )
    return value


def validate_github_token(value: str) -> str:
    """Validate opaque token input without imposing classic-token scopes."""
    if not isinstance(value, str):
        raise ValueError("GitHub token must be a non-empty single-line value")
    normalized = value.strip()
    if not normalized or any(character.isspace() for character in normalized):
        raise ValueError("GitHub token must be a non-empty single-line value")
    validate_no_control_characters(normalized, "GitHub token")
    return normalized


def validate_network_name(value: str, name: str = "network name") -> str:
    """Validate a generic network inventory name or role label."""

    normalized_value = value.strip()
    if not normalized_value or not _NETWORK_NAME_PATTERN.match(normalized_value):
        raise ValueError(
            f"{name} must start with a letter or digit and contain only "
            "letters, digits, dots, underscores, or hyphens"
        )
    return normalized_value


def validate_network_provider(value: str) -> str:
    """Validate a network inventory provider tag."""

    normalized_value = value.strip()
    if not normalized_value or not _NETWORK_PROVIDER_PATTERN.match(normalized_value):
        raise ValueError(f"Invalid provider name: {value}")
    return normalized_value


def validate_network_ip(value: str, name: str = "network address") -> str:
    """Validate an IP address and return its normalized text form."""
    import ipaddress
    try:
        return str(ipaddress.ip_address(value))
    except ValueError as exc:
        raise ValueError(f"Invalid {name}: {value}") from exc


def validate_system_hostname(value: str) -> str:
    """Validate a static system hostname or fully qualified domain name."""

    normalized = value.strip()
    if not normalized or normalized != value or len(normalized) > 63:
        raise ValueError(f"Invalid system hostname: {value}")
    validate_no_control_characters(normalized, "System hostname")
    if normalized.endswith("."):
        raise ValueError("System hostname must not end with a dot")
    if any(not _HOSTNAME_LABEL_PATTERN.fullmatch(label) for label in normalized.split(".")):
        raise ValueError(f"Invalid system hostname: {value}")
    return normalized


def validate_network_interface_name(value: str) -> str:
    """Validate a Linux network interface name used in generated config."""

    normalized = value.strip()
    if normalized != value or not _NETWORK_INTERFACE_PATTERN.fullmatch(normalized):
        raise ValueError(f"Invalid network interface: {value}")
    return normalized


def validate_network_cidr(value: str, name: str = "network CIDR") -> str:
    """Validate a CIDR and return its normalized text form."""
    import ipaddress
    try:
        return str(ipaddress.ip_network(value, strict=False))
    except ValueError as exc:
        raise ValueError(f"Invalid {name}: {value}") from exc


def validate_network_ip_or_cidr(value: str, name: str = "network address") -> str:
    """Validate either an IP address or a CIDR range."""

    if "/" in value:
        return validate_network_cidr(value, name)
    return validate_network_ip(value, name)


def validate_network_vlan_id(value: int | str) -> int:
    """Validate an IEEE 802.1Q VLAN ID."""

    try:
        vlan_id = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid VLAN ID: {value}") from exc
    if not 1 <= vlan_id <= 4094:
        raise ValueError(f"VLAN ID must be between 1 and 4094: {vlan_id}")
    return vlan_id
