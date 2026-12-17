"""Optional pasta policy for hosts with unusable IPv6 egress."""

from __future__ import annotations

import os

from lib.atomic_io import read_regular_file, write_text_atomic
from lib.config import SetupConfig
from lib.remote_utils import is_dry_run
from lib.setup_directories import directory_fd


PODMAN_CONFIG_DIR = "/etc/containers/containers.conf.d"
PODMAN_IPV4_FILENAME = "90-basaltwater-pasta-ipv4.conf"
PODMAN_IPV4_CONTENT = (
    "# Managed by Basaltwater (--podman-ipv4-only).\n"
    "[network]\n"
    'pasta_options = ["-4", {append = true}]\n'
)


def configure_podman_ipv4(config: SetupConfig) -> None:
    """Reconcile only Basaltwater's own Podman configuration snippet."""
    enabled = config.podman_ipv4_only
    if enabled is None:
        return
    if is_dry_run():
        action = "enable" if enabled else "remove"
        print(f"  [DRY-RUN] Would {action} the Podman pasta IPv4 policy")
        return

    try:
        with directory_fd(PODMAN_CONFIG_DIR, create=enabled, exact_create_mode=True) as fd:
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise ValueError(f"Unsafe Podman configuration directory: {PODMAN_CONFIG_DIR}")
            try:
                current = read_regular_file(PODMAN_IPV4_FILENAME, dir_fd=fd, max_bytes=4096)
            except FileNotFoundError:
                if enabled:
                    target = f"/proc/self/fd/{fd}/{PODMAN_IPV4_FILENAME}"
                    write_text_atomic(target, PODMAN_IPV4_CONTENT, mode=0o644)
                return
            if current != PODMAN_IPV4_CONTENT.encode():
                raise ValueError(f"Refusing to change modified Podman policy: {PODMAN_IPV4_FILENAME}")
            if not enabled:
                os.unlink(PODMAN_IPV4_FILENAME, dir_fd=fd)
                os.fsync(fd)
    except FileNotFoundError:
        if enabled:
            raise
