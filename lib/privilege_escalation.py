"""Check account restrictions at setup and eligibility for protected grants."""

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


def _sudo_listing(username: str, run: Callable) -> str | None:
    """Ask sudo for the account's policy. Only a clean denial means no rules."""
    sudo = run(["sudo", "-n", "-l", "-U", username], capture_output=True, check=False)
    output = "\n".join(part for part in (sudo.stdout, sudo.stderr) if part).strip()
    if re.fullmatch(rf"User {re.escape(username)} is not allowed to run sudo on \S+\.", output):
        return None
    if sudo.returncode == 0 and not sudo.stderr:
        return output
    raise RuntimeError("Could not determine whether the brokered account has sudoers grants")


def has_sudo_grants(username: str, run: Callable) -> bool:
    """Restricted VM setup rejects even grants that require authentication."""
    return _sudo_listing(username, run) is not None


def _sudo_blocker(username: str, run: Callable) -> str | None:
    """Interpret the C-locale sudoers listing produced by the root broker."""
    listing = _sudo_listing(username, run)
    if listing is None:
        return None

    # Inspect every command and the matching defaults. Even a single
    # passwordless exception disqualifies an otherwise ordinary sudo user.
    if re.search(r"\bNOPASSWD\b|!\s*authenticate\b", listing, re.IGNORECASE):
        return f"{username} can use sudo without a password"
    if re.search(r"\bexempt_group\s*=", listing):
        return f"{username}'s sudo policy lists an authentication exemption"
    if re.search(r'!\s*tty_tickets\b|\btimestamp_type\s*=\s*"?global\b', listing):
        return f"{username}'s sudo policy shares authentication across sessions"

    # A successful exit by itself says nothing about password requirements.
    # Require the expected account and a complete, recognizable rule list.
    *defaults, commands = listing.split("\n\n")
    header, _, rules = commands.partition("\n")
    match = re.fullmatch(rf"User {re.escape(username)} may run the following commands on (\S+):", header)
    if not match or not rules or not all(re.fullmatch(r"\s*\([^)]+\)\s+\S.*", line) for line in rules.splitlines()):
        raise RuntimeError("Unrecognized sudoers listing")
    allowed_headers = {f"Matching Defaults entries for {username} on {match[1]}:",
                       f"Runas and Command-specific defaults for {username}:"}
    for section in defaults:
        title, _, settings = section.partition("\n")
        if (title not in allowed_headers or not settings.strip()
                or not all(line.startswith((" ", "\t")) for line in settings.splitlines())):
            raise RuntimeError("Unrecognized sudoers defaults")
    return None


def root_path(uid: int, run: Callable) -> str | None:
    """Explain why a protected grant is unsafe under the operator-held password policy."""
    if uid == 0:
        return "the requester is root"
    account = pwd.getpwuid(uid)
    names = set()
    for gid in os.getgrouplist(account.pw_name, account.pw_gid):
        try:
            names.add(grp.getgrgid(gid).gr_name)
        except KeyError:
            continue
    # The normal Debian sudo group is governed by the sudoers check below.
    if groups := sorted(names & (ROOT_EQUIVALENT_GROUPS - {"sudo"})):
        return f"{account.pw_name} belongs to the {groups[0]} group"
    if not os.path.exists("/usr/bin/sudo"):
        return "sudo policy is unknown" if "sudo" in names else None
    try:
        return _sudo_blocker(account.pw_name, run)
    except (OSError, RuntimeError, UnicodeError, subprocess.SubprocessError):
        return f"the sudo policy for {account.pw_name} is unknown"
