"""Kernel restart markers and conservative Debian-family update advisories."""

from __future__ import annotations

import os
from pathlib import Path
import re
import stat
import subprocess

from lib.atomic_io import read_regular_file, write_text_atomic
from lib.validation import validate_filesystem_path

KERNEL_HOOK = "/etc/kernel/postinst.d/basaltwater-reboot-required"
_KERNEL_RELEASE = re.compile(
    r"([0-9]+(?:[.+~-][0-9a-z]+)*?)-([a-z][a-z0-9]*(?:-[a-z][a-z0-9]*)*)"
)

# Keep this hook independent of /opt, Python imports, and unattended-upgrades:
# package configuration must also work while basaltwater is being replaced.
KERNEL_HOOK_CONTENT = """#!/bin/sh
# Managed by basaltwater. Kernel package post-install hook.
set -eu
case "${1:-}" in
    ''|*[!a-zA-Z0-9.+_-]*) exit 0 ;;
esac
case "${DPKG_MAINTSCRIPT_PACKAGE:-}" in
    ''|*[!a-zA-Z0-9.+:-]*) package="kernel-$1" ;;
    *) package="$DPKG_MAINTSCRIPT_PACKAGE" ;;
esac
if [ "$1" = "$(uname -r)" ]; then
    # A newer image package can replace the running kernel without changing
    # its release string. Require a real upgrade, excluding reconfiguration.
    [ "${DPKG_MAINTSCRIPT_NAME:-}" = postinst ] || exit 0
    case "$package" in
        "linux-image-$1"|"linux-image-unsigned-$1"|"proxmox-kernel-$1"|"proxmox-kernel-$1-signed"|"pve-kernel-$1") ;;
        *) exit 0 ;;
    esac
    case "${DEB_MAINT_PARAMS:-}" in
        "configure "*) previous=${DEB_MAINT_PARAMS#configure } ;;
        *) exit 0 ;;
    esac
    dpkg --validate-version "$previous" 2>/dev/null || exit 0
    current=$(dpkg-query -W -f='${Version}' "$package" 2>/dev/null) || exit 0
    dpkg --compare-versions "$current" gt "$previous" || exit 0
fi
touch /run/reboot-required
if ! grep -Fqx -- "$package" /run/reboot-required.pkgs 2>/dev/null; then
    printf '%s\\n' "$package" >> /run/reboot-required.pkgs
fi
"""


def install_kernel_restart_hook() -> None:
    """Repair the executable marker hook without rewriting a healthy copy."""
    validate_filesystem_path(KERNEL_HOOK, must_exist=False)
    expected = KERNEL_HOOK_CONTENT.encode("utf-8")
    try:
        info = os.lstat(KERNEL_HOOK)
        if (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) == 0o755 and info.st_size == len(expected)
                and read_regular_file(KERNEL_HOOK, max_bytes=len(expected)) == expected):
            return
    except FileNotFoundError:
        pass
    write_text_atomic(KERNEL_HOOK, KERNEL_HOOK_CONTENT, mode=0o755)


def newer_installed_kernel() -> str | None:
    """Find a newer configured kernel of the running flavour with a boot image.

    This is advisory evidence only: package presence does not establish what
    GRUB or proxmox-boot-tool will boot, especially with a deliberate pin.
    Query failures are raised so callers cannot report a false all-clear.
    """
    running_release = os.uname().release
    running = _KERNEL_RELEASE.fullmatch(running_release)
    if running is None:
        return None
    result = subprocess.run(
        ["dpkg-query", "-W", "-f=${db:Status-Status} ${Package}\\n"],
        check=True, capture_output=True, text=True, timeout=30,
    )
    newest = running_release
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) != 2 or fields[0] != "installed":
            continue
        package = fields[1]
        for prefix in ("proxmox-kernel-", "pve-kernel-", "linux-image-unsigned-", "linux-image-"):
            if not package.startswith(prefix):
                continue
            release = package[len(prefix):].removesuffix("-signed")
            match = _KERNEL_RELEASE.fullmatch(release)
            if match is None or match.group(2) != running.group(2):
                continue
            image = f"/boot/vmlinuz-{release}"
            validate_filesystem_path(image, must_exist=False)
            if not Path(image).is_file():
                continue
            comparison = subprocess.run(
                ["dpkg", "--compare-versions", release, "gt", newest],
                check=False, capture_output=True, text=True, timeout=30,
            )
            if comparison.returncode not in (0, 1):
                raise RuntimeError("Could not compare installed kernel versions")
            if comparison.returncode == 0:
                newest = release
    return newest if newest != running_release else None
