"""Best-effort upstream release notices for setup completion."""

from __future__ import annotations

import re
import subprocess
from http.client import HTTPException
from urllib.request import urlopen

from lib.remote_utils import read_os_release


def _fetch(url: str) -> str:
    with urlopen(url, timeout=5) as response:
        content = response.read(1048577)
    if len(content) > 1048576:
        raise ValueError("Release metadata is too large")
    return content.decode("utf-8", errors="strict")


def _version(value: str) -> tuple[int, ...] | None:
    if not re.fullmatch(r"\d+(?:\.\d+)*", value):
        return None
    parts = [int(part) for part in value.split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def release_notices() -> list[str]:
    """Compare installed releases with official published stable metadata."""
    try:
        if read_os_release().get("ID") != "debian":
            return []
    except (OSError, ValueError):
        return []

    notices = []
    try:
        with open("/etc/debian_version", encoding="utf-8") as stream:
            installed = stream.read(128).strip()
        metadata = _fetch("https://deb.debian.org/debian/dists/stable/Release")
        match = re.search(r"^Version: (\d+(?:\.\d+)*)$", metadata, re.MULTILINE)
        if match and _version(installed) and _version(match[1]) > _version(installed):
            notices.append(f"Debian {match[1]} is available (installed {installed}). "
                           "Review the Debian release notes before upgrading.")
    except (OSError, HTTPException, UnicodeError, ValueError):
        pass

    try:
        result = subprocess.run(["pveversion"], capture_output=True, text=True,
                                check=False, timeout=5)
        installed_match = re.match(r"pve-manager/(\d+\.\d+)\.", result.stdout)
        if result.returncode == 0 and installed_match:
            page = _fetch("https://enterprise.proxmox.com/iso/")
            releases = [_version(value) for value in re.findall(
                r"proxmox-ve_(\d+\.\d+)-\d+\.iso", page)]
            latest = max((value for value in releases if value), default=None)
            if latest and latest > _version(installed_match[1]):
                available = ".".join(map(str, latest))
                notices.append(f"Proxmox VE {available} is available (installed {installed_match[1]}). "
                               "Review the Proxmox upgrade guidance.")
    except (OSError, HTTPException, subprocess.SubprocessError, UnicodeError, ValueError):
        pass
    return notices
