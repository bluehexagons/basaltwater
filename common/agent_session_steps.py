"""Debian session services for terminal agents and the T3 background service."""

from __future__ import annotations

import json
import os
from pathlib import Path
import pwd
import re
import stat
import tempfile

from lib.atomic_io import read_regular_file
from lib.config import DESKTOP_SYSTEMS, SetupConfig
from lib.machine_state import resolve_machine_type
from lib.remote_utils import is_dry_run, missing_packages, run
from lib.setup_directories import directory_fd
from lib.validation import validate_filesystem_path
from lib.validators import validate_username


_POLICY_DIR = Path("/etc/t3code")
_POWER_POLICY = (json.dumps({
    "schemaVersion": 1,
    "organization": "Basaltwater",
    "settings": {"keepAwakeWhileAgentsWork": {"value": False, "locked": False}},
}, indent=2) + "\n").encode()
_SECRET_NAME = "org.freedesktop.secrets"
_KEYRING_PACKAGES = ("gnome-keyring", "libpam-gnome-keyring", "dbus-user-session")


def _user_command(config: SetupConfig, *command: str) -> list[str]:
    if not validate_username(config.username):
        raise ValueError("Invalid agent username")
    account = pwd.getpwnam(config.username)
    validate_filesystem_path(account.pw_dir)
    return [
        "runuser", "-u", config.username, "--", "env", "-i",
        f"HOME={account.pw_dir}", f"XDG_RUNTIME_DIR=/run/user/{account.pw_uid}",
        "PATH=/usr/local/bin:/usr/bin:/bin", *command,
    ]


def _disable_keep_awake(machine: str) -> bool | None:
    """Containers cannot manage host sleep. Respect a VM's actual idle action."""
    if machine in {"privileged", "unprivileged", "oci"}:
        return True
    if machine != "vm":
        return False
    try:
        result = run([
            "busctl", "--system", "get-property", "org.freedesktop.login1",
            "/org/freedesktop/login1", "org.freedesktop.login1.Manager", "IdleAction",
        ], check=False, capture_output=True, timeout=5)
    except OSError:
        return None
    if result.returncode or not re.fullmatch(r's "[a-z-]+"', result.stdout.strip()):
        return None
    return result.stdout.strip() == 's "ignore"'


def _install_power_policy(config: SetupConfig, directory: int) -> None:
    # T3 rejects invalid policy at startup. Have the selected runtime validate
    # the exact bytes as the service user before publishing without clobbering.
    launcher = Path(pwd.getpwnam(config.username).pw_dir) / ".local/bin/basaltwater-t3code-pairing-provider"
    with tempfile.NamedTemporaryFile(dir=_POLICY_DIR, suffix=".json") as candidate:
        candidate.write(_POWER_POLICY)
        candidate.flush()
        os.fchmod(candidate.fileno(), 0o644)
        os.fsync(candidate.fileno())
        try:
            result = run(_user_command(config, str(launcher), "policy", "check", candidate.name),
                         check=False, capture_output=True, timeout=30)
        except OSError:
            print("  ! Cannot check T3 power policy. Keeping native defaults.")
            return
        if result.returncode:
            print("  ! T3 did not accept the power policy. Keeping native defaults.")
            return
        try:
            os.link(candidate.name, "policy.json", dst_dir_fd=directory)
        except FileExistsError:
            print("  Preserving T3 administrator policy created during validation.")
            return
        os.fsync(directory)
    print("  T3 keep-awake defaults to off after restart. Users can override it in Maintenance.")


def configure_t3_power(config: SetupConfig) -> None:
    """Own only an unchanged, single-setting default. Never edit administrator policy."""
    if config.dry_run or is_dry_run():
        print("  [DRY-RUN] Would reconcile T3 keep-awake with the target's sleep policy")
        return
    disable = False if config.disable_web_interface else _disable_keep_awake(
        resolve_machine_type(config.machine_type)
    )
    if disable is None:
        print("  ! Cannot determine VM idle action. Preserving T3 power settings.")
        return
    try:
        info = _POLICY_DIR.lstat()
    except FileNotFoundError:
        if not disable:
            return
    else:
        if not stat.S_ISDIR(info.st_mode):
            print("  ! Preserving nonstandard T3 policy path. Check the directory.")
            return
    with directory_fd(str(_POLICY_DIR), create=disable, exact_create_mode=disable) as directory:
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022 or not info.st_mode & 0o001:
            print("  ! Preserving nonstandard T3 policy directory. Check ownership and access.")
            return
        try:
            current = read_regular_file("policy.json", max_bytes=len(_POWER_POLICY), dir_fd=directory)
        except FileNotFoundError:
            if disable:
                _install_power_policy(config, directory)
            return
        except (OSError, ValueError):
            current = None
        if current != _POWER_POLICY:
            print("  Preserving existing T3 administrator policy.")
        elif not disable:
            os.unlink("policy.json", dir_fd=directory)
            os.fsync(directory)
            print("  Restored T3's native keep-awake default for the next start.")


def _secret_provider_present(config: SetupConfig) -> bool | None:
    account = pwd.getpwnam(config.username)
    validate_filesystem_path(account.pw_dir)
    home = Path(account.pw_dir)
    # A fresh target may have no user bus yet. Check activation files as well
    # as names advertised by the session bus without starting any provider.
    for root in (home / ".local/share", Path("/usr/local/share"), Path("/usr/share")):
        if os.path.lexists(root / "dbus-1/services" / f"{_SECRET_NAME}.service"):
            return True
    if not os.path.lexists(f"/run/user/{account.pw_uid}/bus"):
        return False
    try:
        result = run(_user_command(config, "busctl", "--user", "--no-legend", "--no-pager", "list"),
                     check=False, capture_output=True, timeout=5)
    except OSError:
        return None
    if result.returncode:
        return None
    return any(
        line.split(maxsplit=1)[:1] == [_SECRET_NAME] for line in result.stdout.splitlines()
    )


def configure_secret_service(config: SetupConfig) -> None:
    """Use Debian's login hooks without managing passwords, tokens or session unlock."""
    if not config.install_antigravity or not config.antigravity_keyring:
        return
    if config.dry_run or is_dry_run():
        print("  [DRY-RUN] Would check Secret Service and desktop login support for Antigravity")
        return
    if not (config.include_desktop or config.enable_rdp or config.system_type in DESKTOP_SYSTEMS):
        print("  Headless setup leaves secret storage to the user. Check agy login --status for file fallback.")
        return
    missing = missing_packages(_KEYRING_PACKAGES)
    if "gnome-keyring" in missing:
        provider = _secret_provider_present(config)
        if provider is None:
            print("  ! Cannot inspect the existing user bus. Check Secret Service before agy login.")
            return
        if provider:
            print("  Preserving existing Secret Service provider. Verify it is unlocked before agy login.")
            return
    if missing:
        run(["apt-get", "install", "-y", "-qq", "--no-remove", "--no-install-recommends", *missing],
            env={**os.environ, "DEBIAN_FRONTEND": "noninteractive"})
    print("  GNOME Keyring needs a password desktop login to unlock. Check agy login --status in that session.")
