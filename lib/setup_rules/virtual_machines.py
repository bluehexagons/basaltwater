"""Setup rules for Proxmox guests, their disks and swap."""

from __future__ import annotations

import ipaddress
import os
import re
from typing import Any, cast

from lib.validation import (
    MOUNT_PATH_PATTERN,
    memory_string_kib,
    parse_memory_mib,
    validate_filesystem_path,
    validate_network_interface_name,
    validate_no_control_characters,
    validate_proxmox_storage_name,
    validate_vm_storage_name,
)
from lib.validators import validate_host


_VM_MOUNT_ALLOWED_PREFIXES = ("/srv/", "/var/lib/", "/opt/", "/mnt/")
_VM_MOUNT_EXACT_PATHS = {"/data"}


def _nested_string_specs(value: Any, flag: str) -> list[list[str]]:
    """Normalize an argparse append/nargs value and reject malformed records."""

    if not value:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{flag} must be repeated argument records")
    if value and isinstance(value[0], str):
        raw_specs: list[Any] = [value]
    else:
        raw_specs = value
    specs: list[list[str]] = []
    for raw_spec in raw_specs:
        if not isinstance(raw_spec, list) or not all(
            isinstance(part, str) for part in raw_spec
        ):
            raise ValueError(f"{flag} must contain only string values")
        specs.append(list(raw_spec))
    return specs


def _validate_vm_mount_path(path: str, *, allow_home: bool = False) -> str:
    """Validate an empty-path mount target supported by VM storage setup."""

    if not isinstance(path, str) or not os.path.isabs(path):
        raise ValueError(f"--storage-mount PATH must be absolute: {path}")
    validate_filesystem_path(path, must_exist=False)
    normalized = os.path.normpath(path)
    if normalized != path:
        raise ValueError(
            f"--storage-mount PATH must be normalized without a trailing slash: {path}"
        )
    if not MOUNT_PATH_PATTERN.fullmatch(path):
        raise ValueError(
            "--storage-mount PATH components may contain only letters, numbers, "
            "'.', '_', or '-'"
        )
    if (path == "/home" or path.startswith("/home/")) and not allow_home:
        raise ValueError(
            "/home storage migration is not implemented; use an empty tool-owned "
            "path such as /srv/agent-workspace"
        )
    if (
        path not in _VM_MOUNT_EXACT_PATHS
        and not (allow_home and path == "/home")
        and not path.startswith(_VM_MOUNT_ALLOWED_PREFIXES)
    ):
        raise ValueError(
            "--storage-mount PATH must be /data or below /srv, /var/lib, /opt, or /mnt"
        )
    return path


def validate_vm_storage_settings(
    config: Any,
    *,
    require_provisioning: bool,
) -> None:
    """Validate named VM data disks, empty mounts, and agent placement."""

    storage_specs = _nested_string_specs(
        getattr(config, "container_storage", None), "--storage"
    )
    mount_specs = _nested_string_specs(
        getattr(config, "storage_mounts", None), "--storage-mount"
    )
    cache_specs = _nested_string_specs(
        getattr(config, "storage_caches", None), "--storage-cache"
    )
    disk_setting_specs = _nested_string_specs(
        getattr(config, "vm_disk_settings", None),
        "--disk-ssd/--disk-discard/--disk-backup",
    )
    swap_device_specs = _nested_string_specs(
        getattr(config, "swap_devices", None), "--swap-device"
    )
    agent_workspace = getattr(config, "agent_workspace", None)

    provisional_data_names = {
        spec[0]
        for spec in storage_specs
        if len(spec) == 3 and spec[0] not in {"root", "template"}
    }
    named_swap_sources = {
        spec[1]
        for spec in swap_device_specs
        if len(spec) >= 2 and spec[1] in provisional_data_names
    }
    has_storage_declaration = bool(
        storage_specs or mount_specs or cache_specs or disk_setting_specs
        or named_swap_sources
    )
    if (
        require_provisioning
        and has_storage_declaration
        and not getattr(config, "hosted_node", None)
    ):
        raise ValueError(
            "VM storage and per-device disk settings require --provision-on"
        )

    if agent_workspace is not None:
        if not isinstance(agent_workspace, str) or not os.path.isabs(agent_workspace):
            raise ValueError("--agent-workspace must be an absolute path")
        validate_filesystem_path(agent_workspace, must_exist=False)
        if os.path.normpath(agent_workspace) != agent_workspace or agent_workspace == "/":
            raise ValueError("--agent-workspace must be a normalized non-root path")
        user_home_prefix = f"/home/{getattr(config, 'username', '')}/"
        if not agent_workspace.startswith(user_home_prefix):
            try:
                _validate_vm_mount_path(agent_workspace)
            except ValueError as exc:
                raise ValueError(
                    "--agent-workspace must be below the setup user's /home directory "
                    "or use an approved tool-owned path below /srv, /var/lib, /opt, "
                    "/mnt, or at /data"
                ) from exc

    data_names: set[str] = set()
    data_sizes_kib: dict[str, int] = {}
    for spec in storage_specs:
        if not spec or spec[0] in {"root", "template"}:
            continue
        if len(spec) != 3:
            raise ValueError(
                "VM data storage requires NAME POOL AMOUNT (or NAME AMOUNT before "
                "Proxmox defaults are resolved)"
            )
        name, pool, amount = spec
        validate_vm_storage_name(name)
        if name in data_names:
            raise ValueError(f"Duplicate --storage NAME '{name}'")
        data_names.add(name)
        validate_proxmox_storage_name(pool, f"--storage {name}")
        data_sizes_kib[name] = memory_string_kib(
            amount,
            f"--storage {name} AMOUNT",
        )
    if len(data_names) > 30:
        raise ValueError("A Proxmox VM supports at most 30 declared data disks")

    declared_disk_names = {"root", *data_names}
    disk_setting_names: set[str] = set()
    for spec in disk_setting_specs:
        if not 2 <= len(spec) <= 4:
            raise ValueError(
                "Per-device disk settings require NAME and one or both of "
                "discard=on|off, ssd=on|off, and backup=on|off"
            )
        name = spec[0]
        if name != "root":
            validate_vm_storage_name(name)
        if name in disk_setting_names:
            raise ValueError(f"Duplicate per-device disk settings for '{name}'")
        disk_setting_names.add(name)
        if name not in declared_disk_names:
            raise ValueError(
                f"Per-device disk settings reference unknown VM disk '{name}'"
            )
        setting_names: set[str] = set()
        for option in spec[1:]:
            setting, separator, enabled = option.partition("=")
            if (
                not separator
                or setting not in {"discard", "ssd", "backup"}
                or enabled not in {"on", "off"}
            ):
                raise ValueError(
                    "Per-device disk settings must use discard=on|off, "
                    "ssd=on|off, or backup=on|off"
                )
            if setting in setting_names:
                raise ValueError(
                    f"Duplicate {setting} setting for VM disk '{name}'"
                )
            setting_names.add(setting)

    mount_names: set[str] = set()
    mount_paths: list[str] = []
    machine_type = getattr(config, "machine_type", None)
    for spec in mount_specs:
        if not 2 <= len(spec) <= 4:
            raise ValueError(
                "--storage-mount requires NAME PATH [ext4|xfs|btrfs] [empty]"
            )
        name, path = spec[:2]
        validate_vm_storage_name(name)
        if name in mount_names:
            raise ValueError(f"Duplicate --storage-mount NAME '{name}'")
        mount_names.add(name)
        filesystem = spec[2] if len(spec) >= 3 else "ext4"
        policy = spec[3] if len(spec) >= 4 else "empty"
        if filesystem not in {"ext4", "xfs", "btrfs"}:
            raise ValueError(
                "--storage-mount filesystem must be ext4, xfs, or btrfs"
            )
        if policy != "empty":
            raise ValueError(
                "--storage-mount currently supports only the empty policy; "
                "populated-path migration is not implemented"
            )
        mount_paths.append(
            _validate_vm_mount_path(
                path,
                allow_home=machine_type == "vm",
            )
        )

    for index, path in enumerate(mount_paths):
        for other in mount_paths[index + 1:]:
            common = os.path.commonpath((path, other))
            if common in {path, other}:
                raise ValueError(
                    f"Overlapping --storage-mount paths are not supported: {path}, {other}"
                )

    cache_origins: set[str] = set()
    cache_devices: set[str] = set()
    for spec in cache_specs:
        if not 2 <= len(spec) <= 3:
            raise ValueError(
                "--storage-cache requires DATA_NAME CACHE_NAME "
                "[writethrough|writeback]"
            )
        data_name, cache_name = spec[:2]
        validate_vm_storage_name(data_name)
        validate_vm_storage_name(cache_name)
        if data_name == cache_name:
            raise ValueError("--storage-cache data and cache disks must differ")
        if data_name in cache_origins:
            raise ValueError(f"Duplicate --storage-cache data disk '{data_name}'")
        if cache_name in cache_devices:
            raise ValueError(f"Duplicate --storage-cache cache disk '{cache_name}'")
        if data_name in cache_devices or cache_name in cache_origins:
            raise ValueError("A VM disk cannot be both cache data and cache media")
        mode = spec[2] if len(spec) == 3 else "writethrough"
        if mode not in {"writethrough", "writeback"}:
            raise ValueError(
                "--storage-cache mode must be writethrough or writeback"
            )
        cache_origins.add(data_name)
        cache_devices.add(cache_name)

    unknown_cache_disks = (cache_origins | cache_devices) - data_names
    if unknown_cache_disks:
        raise ValueError(
            "--storage-cache references unknown VM data disk(s): "
            + ", ".join(sorted(unknown_cache_disks))
        )
    for cache_name in cache_devices:
        if data_sizes_kib.get(cache_name, 0) < 512 * 1024:
            raise ValueError(
                f"--storage-cache disk '{cache_name}' must be at least 512M"
            )
    mounted_cache_devices = cache_devices & mount_names
    if mounted_cache_devices:
        raise ValueError(
            "Cache disks are consumed by LVM and must not use --storage-mount: "
            + ", ".join(sorted(mounted_cache_devices))
        )

    swap_mount_conflicts = named_swap_sources & mount_names
    if swap_mount_conflicts:
        raise ValueError(
            "Swap disks must not use --storage-mount: "
            + ", ".join(sorted(swap_mount_conflicts))
        )
    swap_cache_conflicts = named_swap_sources & (cache_origins | cache_devices)
    if swap_cache_conflicts:
        raise ValueError(
            "Swap disks cannot also participate in --storage-cache: "
            + ", ".join(sorted(swap_cache_conflicts))
        )
    for spec in disk_setting_specs:
        if spec[0] not in named_swap_sources:
            continue
        if "backup=on" in spec[1:]:
            raise ValueError(
                f"Swap disk '{spec[0]}' cannot be included in Proxmox backups"
            )

    missing_mounts = data_names - mount_names - cache_devices - named_swap_sources
    if missing_mounts:
        raise ValueError(
            "Every VM data disk requires --storage-mount; missing: "
            + ", ".join(sorted(missing_mounts))
        )
    unknown_mounts = mount_names - data_names
    if unknown_mounts:
        raise ValueError(
            "--storage-mount references unknown VM data disk(s): "
            + ", ".join(sorted(unknown_mounts))
        )

    if (
        data_names or mount_names or cache_specs or disk_setting_specs
        or named_swap_sources
    ) and machine_type != "vm":
        raise ValueError(
            "Named data disks, mounts, caches, and per-device disk settings "
            "require --machine vm"
        )

    if getattr(config, "publishing_storage", None) is not None:
        from lib.publishing_config import publishing_archive_mount

        publishing_archive_mount(config)


_SWAP_AREA_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_SWAP_ALGORITHM_PATTERN = re.compile(r"^[a-z0-9_-]{1,32}$")


def validate_swap_settings(config: Any) -> None:
    """Validate declarative swap areas before any block-device mutation."""

    mode = getattr(config, "swap_mode", "auto")
    if mode not in {"auto", "preserve", "none"}:
        raise ValueError("--swap-mode must be auto, preserve, or none")

    file_specs = _nested_string_specs(
        getattr(config, "swap_files", None), "--swap-file"
    )
    device_specs = _nested_string_specs(
        getattr(config, "swap_devices", None), "--swap-device"
    )
    zram_specs = _nested_string_specs(
        getattr(config, "swap_zram", None), "--swap-zram"
    )
    explicit_areas = bool(file_specs or device_specs or zram_specs)
    if explicit_areas and mode != "auto":
        raise ValueError("Explicit swap areas require --swap-mode auto")

    names: set[str] = set()
    file_paths: set[str] = set()
    device_sources: set[str] = set()

    def add_name(name: str) -> None:
        if not _SWAP_AREA_NAME_PATTERN.fullmatch(name):
            raise ValueError(
                "Swap NAME must start with a lowercase letter and contain only "
                "lowercase letters, numbers, and '-' (maximum 32 characters)"
            )
        if name in names:
            raise ValueError(f"Duplicate swap area NAME '{name}'")
        names.add(name)

    def parse_options(
        spec: list[str], start: int, allowed: set[str], flag: str
    ) -> dict[str, str]:
        options: dict[str, str] = {}
        for option in spec[start:]:
            key, separator, value = option.partition("=")
            if not separator or key not in allowed or not value:
                raise ValueError(
                    f"{flag} options must use "
                    + " or ".join(f"{item}=VALUE" for item in sorted(allowed))
                )
            if key in options:
                raise ValueError(f"Duplicate {key} option for swap area '{spec[0]}'")
            options[key] = value
        if "priority" in options:
            try:
                priority = int(options["priority"])
            except ValueError as exc:
                raise ValueError(f"{flag} priority must be an integer") from exc
            if not 0 <= priority <= 32767:
                raise ValueError(f"{flag} priority must be between 0 and 32767")
        return options

    for spec in file_specs:
        if len(spec) < 3:
            raise ValueError("--swap-file requires NAME PATH SIZE [priority=N]")
        add_name(spec[0])
        path = spec[1]
        if not os.path.isabs(path) or os.path.normpath(path) != path or path == "/":
            raise ValueError("--swap-file PATH must be an absolute normalized file path")
        validate_no_control_characters(path, "--swap-file PATH")
        size_kib = memory_string_kib(spec[2], "--swap-file SIZE")
        if size_kib < 64 * 1024:
            raise ValueError("--swap-file SIZE must be at least 64M")
        if size_kib % 1024:
            raise ValueError("--swap-file SIZE must resolve to a whole MiB")
        if path in file_paths:
            raise ValueError(f"Duplicate --swap-file PATH '{path}'")
        file_paths.add(path)
        parse_options(spec, 3, {"priority"}, "--swap-file")

    device_names: set[str] = set()
    declared_data = {
        spec[0]
        for spec in getattr(config, "container_storage", None) or []
        if len(spec) == 3 and spec[0] not in {"root", "template"}
    }
    for spec in device_specs:
        if len(spec) < 2:
            raise ValueError(
                "--swap-device requires NAME SOURCE [priority=N] [discard=POLICY]"
            )
        add_name(spec[0])
        device_names.add(spec[0])
        source = spec[1]
        validate_no_control_characters(source, "--swap-device SOURCE")
        stable_uuid = re.fullmatch(r"UUID=[A-Fa-f0-9-]{8,64}", source)
        stable_by_id = re.fullmatch(
            r"/dev/disk/by-id/[A-Za-z0-9._:+-]+", source
        )
        if (
            source not in declared_data
            and stable_uuid is None
            and stable_by_id is None
        ):
            raise ValueError(
                "--swap-device SOURCE must name a declared VM data disk, use "
                "UUID=..., or use /dev/disk/by-id/..."
            )
        if source in device_sources:
            raise ValueError(f"Duplicate --swap-device SOURCE '{source}'")
        device_sources.add(source)
        options = parse_options(
            spec, 2, {"discard", "priority"}, "--swap-device"
        )
        if options.get("discard", "off") not in {"off", "once", "pages", "both"}:
            raise ValueError(
                "--swap-device discard must be off, once, pages, or both"
            )

    for spec in zram_specs:
        if len(spec) < 2:
            raise ValueError(
                "--swap-zram requires NAME SIZE [priority=N] [algorithm=TOKEN]"
            )
        add_name(spec[0])
        size_kib = memory_string_kib(spec[1], "--swap-zram SIZE")
        if size_kib < 64 * 1024:
            raise ValueError("--swap-zram SIZE must be at least 64M")
        if size_kib % 1024:
            raise ValueError("--swap-zram SIZE must resolve to a whole MiB")
        options = parse_options(
            spec, 2, {"algorithm", "priority"}, "--swap-zram"
        )
        algorithm = options.get("algorithm", "auto")
        if algorithm != "auto" and not _SWAP_ALGORITHM_PATTERN.fullmatch(algorithm):
            raise ValueError("--swap-zram algorithm contains unsupported characters")

    initialize = getattr(config, "swap_initialize", None) or []
    if len(initialize) != len(set(initialize)):
        raise ValueError("--swap-initialize cannot repeat the same NAME")
    unknown_initialize = set(initialize) - device_names
    if unknown_initialize:
        raise ValueError(
            "--swap-initialize references unknown swap area(s): "
            + ", ".join(sorted(unknown_initialize))
        )

    resume = getattr(config, "swap_resume", None)
    if resume and resume not in device_names:
        raise ValueError("--swap-resume must name a declared --swap-device")

    swappiness = getattr(config, "swappiness", None)
    if swappiness is not None and (
        isinstance(swappiness, bool)
        or not isinstance(swappiness, int)
        or not 0 <= swappiness <= 200
    ):
        raise ValueError("--swappiness must be an integer between 0 and 200")
    zswap = getattr(config, "zswap", None)
    zswap_pool = getattr(config, "zswap_max_pool_percent", None)
    if zswap_pool is not None and (
        isinstance(zswap_pool, bool)
        or not isinstance(zswap_pool, int)
        or not 1 <= zswap_pool <= 50
    ):
        raise ValueError("--zswap-max-pool-percent must be between 1 and 50")
    if zswap_pool is not None and zswap is not True:
        raise ValueError("--zswap-max-pool-percent requires --zswap")
    if zram_specs and zswap is True:
        raise ValueError("Managed zram and zswap cannot both be enabled")

    if explicit_areas and getattr(config, "machine_type", None) in {
        "unprivileged",
        "privileged",
        "oci",
    }:
        raise ValueError("Explicit swap areas are not supported inside containers")
    if (
        getattr(config, "system_type", None) == "server_proxmox"
        and swappiness not in {None, 10}
    ):
        raise ValueError("Proxmox hosts require vm.swappiness=10")


def validate_proxmox_balloon_settings(config: Any) -> None:
    """Validate host target and per-VM balloon priority settings."""
    target = getattr(config, "proxmox_balloon_target", None)
    if target is not None:
        if isinstance(target, bool) or not isinstance(target, int):
            raise ValueError("--proxmox-balloon-target must be an integer")
        if not 1 <= target <= 95:
            raise ValueError("--proxmox-balloon-target must be between 1 and 95")
        if getattr(config, "system_type", None) != "server_proxmox":
            raise ValueError(
                "--proxmox-balloon-target requires setup type server_proxmox"
            )

    shares = getattr(config, "vm_balloon_shares", 1000)
    if isinstance(shares, bool) or not isinstance(shares, int):
        raise ValueError("--balloon-shares must be an integer")
    if not 1 <= shares <= 50000:
        raise ValueError("--balloon-shares must be between 1 and 50000")


def validate_guest_lifecycle_settings(
    config: Any, *, require_provisioning: bool = True,
) -> None:
    """Validate typed Proxmox startup and deletion-protection settings."""
    for field, flag in (
        ("guest_autostart", "--autostart/--no-autostart"),
        ("guest_protection", "--protection/--no-protection"),
        ("guest_start_order", "--start-order"),
        ("guest_start_delay", "--start-delay"),
        ("guest_shutdown_timeout", "--shutdown-timeout"),
    ):
        value = getattr(config, field, None)
        if value is None:
            continue
        if field in {"guest_autostart", "guest_protection"}:
            if type(value) is not bool:
                raise ValueError(f"{flag} must be boolean")
        elif type(value) is not int or value < 0:
            raise ValueError(f"{flag} must be a non-negative integer")
        if require_provisioning and not getattr(config, "hosted_node", None):
            raise ValueError(f"{flag} requires --provision-on")


def validate_hosted_flags(config: Any) -> None:
    """Validate Proxmox guest options used with ``--provision-on``.

    Args:
        config: SetupConfig instance

    Raises:
        ValueError: If required flags are missing or invalid
    """
    validate_guest_lifecycle_settings(config)
    validate_proxmox_balloon_settings(config)
    validate_swap_settings(config)
    balloon_min = getattr(config, "vm_balloon_min", None)
    balloon_shares = getattr(config, "vm_balloon_shares", 1000)
    allow_memory_overcommit = getattr(config, "allow_memory_overcommit", False)
    image_storage = getattr(config, "vm_image_storage", None)
    image_sha512 = getattr(config, "vm_image_sha512", None)
    validate_vm_storage_settings(config, require_provisioning=True)
    if not config.hosted_node:
        if balloon_min:
            raise ValueError("--balloon-min requires --provision-on")
        if balloon_shares != 1000:
            raise ValueError("--balloon-shares requires --provision-on")
        if allow_memory_overcommit:
            raise ValueError("--allow-memory-overcommit requires --provision-on")
        if image_storage:
            raise ValueError("--image-storage requires --provision-on")
        if image_sha512:
            raise ValueError("--image-sha512 requires --provision-on")
        return
    if not validate_host(config.hosted_node):
        raise ValueError(f"Invalid Proxmox node host: {config.hosted_node}")

    if not config.container_memory:
        raise ValueError("--memory is required with --provision-on")

    if not config.container_storage:
        raise ValueError("--storage is required with --provision-on")

    storage_specs: list[list[str]] = []
    if config.container_storage:
        raw_specs = cast(list[object], config.container_storage)
        if raw_specs and isinstance(raw_specs[0], str):
            storage_specs = [cast(list[str], raw_specs)]
        else:
            storage_specs = [cast(list[str], spec) for spec in raw_specs]

    root_seen = False
    seen_types: set[str] = set()

    for spec in storage_specs:
        if len(spec) < 2:
            raise ValueError(
                "--storage requires at least TYPE and POOL"
            )

        storage_type = spec[0]
        if storage_type in seen_types:
            raise ValueError(f"Duplicate --storage NAME '{storage_type}'")
        seen_types.add(storage_type)

        if storage_type == "root":
            if len(spec) != 3:
                raise ValueError(
                    "--storage root requires TYPE POOL AMOUNT"
                )
            root_seen = True
        elif storage_type == "template":
            if len(spec) != 2:
                raise ValueError(
                    "--storage template requires TYPE POOL"
                )
        else:
            if len(spec) != 3:
                raise ValueError(
                    f"--storage {storage_type} requires NAME POOL AMOUNT"
                )

        validate_proxmox_storage_name(spec[1], f"--storage {storage_type}")

    if not root_seen:
        raise ValueError("--storage root [POOL] AMOUNT is required with --provision-on")

    memory_mib = parse_memory_mib(config.container_memory, "--memory")

    for spec in storage_specs:
        if spec[0] == "template":
            continue
        amount = spec[2]
        memory_string_kib(amount, f"--storage {spec[0]} AMOUNT")

    if config.container_cores < 1:
        raise ValueError("--cores must be at least 1")

    hosted_bridge = getattr(config, "hosted_bridge", None)
    if hosted_bridge:
        validate_network_interface_name(hosted_bridge)

    machine_type = getattr(config, "machine_type", None)
    vm_image = getattr(config, "vm_image", None)
    if machine_type == "vm":
        if image_storage:
            validate_proxmox_storage_name(image_storage)
        if balloon_min:
            balloon_mib = parse_memory_mib(balloon_min, "--balloon-min")
            if balloon_mib > memory_mib:
                raise ValueError("--balloon-min cannot exceed --memory")
        ssh_key = getattr(config, "ssh_key", None)
        if not ssh_key:
            raise ValueError(
                "VM provisioning requires an SSH identity with a matching .pub file; "
                "use --key PATH when no default identity is available"
            )
        expanded_ssh_key = os.path.abspath(os.path.expanduser(str(ssh_key)))
        try:
            private_key_valid = (
                os.path.isfile(expanded_ssh_key)
                and os.access(expanded_ssh_key, os.R_OK)
                and os.path.getsize(expanded_ssh_key) > 0
            )
        except OSError:
            private_key_valid = False
        if not private_key_valid:
            raise ValueError(
                f"VM provisioning requires a readable SSH private key: {expanded_ssh_key}"
            )
        pubkey_path = f"{expanded_ssh_key}.pub"
        try:
            public_key_valid = (
                os.path.isfile(pubkey_path)
                and os.access(pubkey_path, os.R_OK)
                and os.path.getsize(pubkey_path) > 0
            )
        except OSError:
            public_key_valid = False
        if not public_key_valid:
            raise ValueError(
                f"VM provisioning requires a readable SSH public key: {pubkey_path}"
            )
        config.ssh_key = expanded_ssh_key
        if getattr(config, "hosted_key", None):
            config.hosted_key = os.path.abspath(
                os.path.expanduser(str(config.hosted_key))
            )

        if not getattr(config, "static_ipv4", None):
            try:
                target_ip = ipaddress.ip_address(str(getattr(config, "host", "")))
            except ValueError as exc:
                raise ValueError(
                    "VM provisioning requires a literal IPv4 target"
                ) from exc
            if target_ip.version != 4:
                raise ValueError(
                    "VM provisioning currently requires an IPv4 target for the SSH handoff"
                )

        from lib.cloud_images import parse_image_argument, resolve_cloud_image
        for spec in storage_specs:
            if spec[0] == "template":
                raise ValueError(
                    "--storage template is not used for VMs; use --image instead"
                )
        if vm_image:
            _image_url, image_storage_ref = parse_image_argument(vm_image)
            if _image_url:
                if not image_sha512:
                    raise ValueError(
                        "Custom VM image URLs require --image-sha512 for integrity verification"
                    )
                if not re.fullmatch(r"[0-9A-Fa-f]{128}", str(image_sha512)):
                    raise ValueError("--image-sha512 must be exactly 128 hexadecimal characters")
            elif image_sha512:
                raise ValueError(
                    "--image-sha512 applies only to downloaded VM image URLs"
                )
            if image_storage and image_storage_ref:
                raise ValueError(
                    "--image-storage applies to downloaded VM images; omit it "
                    "when --image is already a Proxmox storage reference"
                )
        else:
            if image_sha512:
                raise ValueError("--image-sha512 requires --image")
            base = getattr(config, "container_base", None) or "debian"
            resolve_cloud_image(base)
    else:
        if balloon_min:
            raise ValueError("--balloon-min requires --machine vm")
        if balloon_shares != 1000:
            raise ValueError("--balloon-shares requires --machine vm")
        if allow_memory_overcommit:
            raise ValueError("--allow-memory-overcommit requires --machine vm")
        if vm_image:
            raise ValueError("--image requires --machine vm")
        if image_storage:
            raise ValueError("--image-storage requires --machine vm")
