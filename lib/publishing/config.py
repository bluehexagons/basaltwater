"""Non-secret setup selection for engine-independent publishing."""

from __future__ import annotations

from typing import TYPE_CHECKING

from lib.validation import validate_package_name, validate_vm_storage_name
from lib.validators import validate_username
from lib.vm_storage import storage_mounts

if TYPE_CHECKING:
    from lib.config import SetupConfig

PUBLISHING_TOOLS = ("butler", "steamcmd")


def validate_publishing_tools(value: object) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("publishing_tools must be a list")
    result = []
    for tool in value:
        validate_package_name(tool)
        if tool not in PUBLISHING_TOOLS:
            raise ValueError("Publishing tools are butler and steamcmd")
        if tool not in result:
            result.append(tool)
    return result


def publishing_archive_mount(config: SetupConfig) -> str | None:
    """Resolve a storage split after merging the complete VM declaration."""
    disk = config.publishing_storage
    if disk is None:
        return None
    if (not validate_username(config.username) or config.username == "root"
            or config.system_type in {"server_proxmox", "server_wsl", "agent_cachyos",
                                      "custom_steps", "server_github_runner"}):
        raise ValueError("Publishing storage settings require a managed Debian server or workstation with a non-root user")
    if disk == "":
        return None
    validate_vm_storage_name(disk)
    if config.machine_type != "vm":
        raise ValueError("--publishing-storage requires a managed Debian VM")
    for mount in storage_mounts(config):
        if mount.name == disk:
            if mount.path == "/home":
                raise ValueError("--publishing-storage requires a data mount separate from /home")
            return mount.path
    raise ValueError(f"--publishing-storage {disk} requires a matching --storage-mount")
