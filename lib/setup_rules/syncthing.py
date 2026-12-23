"""Setup rules for managed Syncthing."""

from __future__ import annotations

import os
from typing import Any

from lib.validation import MOUNT_PATH_PATTERN, validate_filesystem_path
from lib.validators import validate_username


def validate_syncthing_root(
    storage_root: object, *, allow_reserved: bool = False,
) -> None:
    """Refuse a storage root that is unsafe to hand to Syncthing."""

    if storage_root is None:
        return
    if not isinstance(storage_root, str):
        raise ValueError("--syncthing-root must be a filesystem path")
    validate_filesystem_path(storage_root, must_exist=False)
    if not os.path.isabs(storage_root) or os.path.normpath(storage_root) != storage_root:
        raise ValueError("--syncthing-root must be an absolute, normalized path")
    if not MOUNT_PATH_PATTERN.fullmatch(storage_root):
        raise ValueError(
            "--syncthing-root components may contain only letters, numbers, "
            "'.', '_', or '-'"
        )
    allowed = storage_root == "/data" or storage_root.startswith(
        ("/data/", "/mnt/", "/srv/", "/var/lib/")
    )
    if not allowed:
        raise ValueError(
            "--syncthing-root must be /data or below /data, /mnt, /srv, or /var/lib"
        )
    # Reject whole system trees, including empty or not-yet-created children.
    # Emptiness and ownership cannot make package-manager state safe to share.
    reserved_trees = (
        "/var/lib/apt", "/var/lib/dpkg", "/var/lib/rpm", "/var/lib/pacman",
        "/var/lib/dnf", "/var/lib/yum", "/var/lib/ucf", "/var/lib/dkms",
        "/var/lib/systemd", "/var/lib/dbus", "/var/lib/polkit-1",
        "/var/lib/private", "/var/lib/sudo", "/var/lib/AccountsService",
        "/var/lib/NetworkManager", "/var/lib/initramfs-tools",
    )
    if not allow_reserved and any(
        storage_root == root or storage_root.startswith(root + os.sep)
        for root in reserved_trees
    ):
        raise ValueError(
            "--syncthing-root must use a dedicated directory outside reserved "
            f"system trees: {storage_root}"
        )
    state_root = "/var/lib/basaltwater/syncthing"
    if (
        storage_root == state_root
        or storage_root.startswith(f"{state_root}{os.sep}")
        or state_root.startswith(f"{storage_root}{os.sep}")
    ):
        raise ValueError(
            "--syncthing-root must not overlap Syncthing's managed state directory"
        )


def validate_syncthing_settings(
    config: Any, *, loading_saved_config: bool = False,
) -> None:
    """Validate managed Syncthing service and administrator boundaries."""

    enabled = bool(getattr(config, "enable_syncthing", False))
    disabled = bool(getattr(config, "disable_syncthing", False))
    admin = getattr(config, "syncthing_admin", None)
    storage_root = getattr(config, "syncthing_root", None)
    # Old versions accepted reserved trees. Keep those settings readable for
    # correction/removal, but enforce the policy on every activation. All other
    # path checks still apply, even to saved or disabled settings.
    validate_syncthing_root(
        storage_root, allow_reserved=loading_saved_config or not enabled,
    )

    if disabled:
        if enabled or admin:
            raise ValueError(
                "--no-syncthing cannot be combined with Syncthing setup options"
            )
        return
    if not enabled:
        if admin:
            raise ValueError("--syncthing-admin requires --syncthing")
        return

    username = str(getattr(config, "username", "")).strip()
    if username == "root":
        raise ValueError("--syncthing requires a non-root setup user")
    if getattr(config, "system_type", None) == "server_proxmox":
        raise ValueError("--syncthing is not supported on a Proxmox host")
    if getattr(config, "machine_type", None) == "oci":
        raise ValueError("--syncthing is not supported for OCI setup targets")
    if not isinstance(admin, str) or not validate_username(admin):
        raise ValueError("--syncthing-admin must be a valid username")
