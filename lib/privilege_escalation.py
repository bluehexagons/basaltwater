"""Detect ways an account can already become root without the broker."""

from __future__ import annotations

from collections.abc import Callable
import grp
import os
import pwd
import re
import subprocess

ROOT_EQUIVALENT_GROUPS = frozenset({
    "admin", "disk", "docker", "incus", "incus-admin", "kvm", "kmem", "libvirt", "libvirt-qemu", "lxd", "microk8s",
    "podman", "root", "shadow", "staff", "sudo", "vboxusers", "wheel",
})


def has_sudo_grants(username: str, run: Callable) -> bool:
    """Return whether sudo explicitly reports a grant; run must behave like lib.remote_utils.run."""
    sudo = run(["sudo", "-n", "-l", "-U", username], capture_output=True, check=False)
    output = "\n".join(part for part in (sudo.stdout, sudo.stderr) if part)
    denial = rf"User\s+{re.escape(username)}\s+is not allowed to run sudo(?:\s|$)"
    if re.search(denial, output):
        return False
    if sudo.returncode == 0:
        return True
    raise RuntimeError("Could not determine whether the brokered account has sudoers grants")


def root_path(uid: int, run: Callable) -> str | None:
    """Explain how an account reaches root, or return None when it cannot."""
    account = pwd.getpwuid(uid)
    names = set()
    for gid in os.getgrouplist(account.pw_name, account.pw_gid):
        try:
            names.add(grp.getgrgid(gid).gr_name)
        except KeyError:
            continue
    if groups := sorted(names & ROOT_EQUIVALENT_GROUPS):
        return f"{account.pw_name} belongs to the {groups[0]} group"
    if not os.path.exists("/usr/bin/sudo"):
        return None
    try:
        return f"{account.pw_name} can use sudo" if has_sudo_grants(account.pw_name, run) else None
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return f"whether {account.pw_name} can use sudo is unknown"
