"""Common setup steps for all system types."""

from __future__ import annotations

import json
import os
import platform
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Optional, Sequence

from lib.atomic_io import write_bytes_atomic, write_text_atomic
from lib.maintenance_systemd import configure_maintenance_timer
from lib.kernel_restart import newer_installed_kernel
from lib.node_toolchain import is_supported_node, resolve_node_release
from lib.apt_sources import ensure_debian_package_sources
from lib.setup_directories import directory_fd
from lib.config import SetupConfig
from lib.software_requests import AV_TOOL_PACKAGES, GL_TOOL_PACKAGES, JUPYTERLAB_PACKAGES
from lib.maintenance_defaults import APT_LOCK_OPTIONS, APT_UPDATE_OPTIONS, APT_UPGRADE_SAFETY_OPTIONS
from lib.machine_state import can_manage_time_sync, can_modify_kernel
from lib.package_update_errors import (
    PackageUpdateFailure,
    classify_apt_failure,
    classify_upstream_tool_failure,
    format_deferred_update_warning,
    record_deferred_update,
)
from lib.remote_utils import (
    CommandExecutionError,
    CommandTimeoutError,
    DEFAULT_COMMAND_TIMEOUT_SECONDS,
    USER_SHELL_ENV_OPTIONS,
    file_contains,
    install_package,
    is_dry_run,
    is_package_installed,
    missing_packages,
    get_user_home,
    run,
)
from lib.update_policy import ECOSYSTEM_AUTO_UPGRADE_ENV, npm_freshness_args
from lib.validation import validate_filesystem_path, validate_package_name
from lib.validators import validate_username
from lib.vendor_installer import MAX_INSTALLER_BYTES, installer_command, record_installer


_GO_ARCH_BY_MACHINE = {
    "x86_64": "amd64",
    "amd64": "amd64",
    "aarch64": "arm64",
    "arm64": "arm64",
    "armv6l": "armv6l",
    "armv7l": "armv6l",
    "ppc64le": "ppc64le",
    "s390x": "s390x",
    "riscv64": "riscv64",
    "loongarch64": "loong64",
}

# Let the target login profile select its own GitHub credential and config.
_LOGIN_USER_ENV_OPTIONS = (
    *USER_SHELL_ENV_OPTIONS,
    "-u", "GH_TOKEN", "-u", "GITHUB_TOKEN", "-u", "GH_CONFIG_DIR",
)
_APT_DPKG_NONINTERACTIVE_OPTIONS = (
    "-o Dpkg::Options::=--force-confdef "
    "-o Dpkg::Options::=--force-confold"
)
_APT_GET = f"apt-get {shlex.join(APT_LOCK_OPTIONS)}"
_USER_COMMAND_SYSTEM_PATH = (
    "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
)
_USER_TOOL_SHELL_ENV_RELATIVE_PATH = (
    ".local",
    "share",
    "basaltwater",
    "shell-env.sh",
)
_USER_TOOL_SHELL_MARKER = "# basaltwater user tool environment"
_PYTHON_ALIAS_PATH = "/usr/local/bin/python"
_VIM_CONFIG_DIR = Path("/etc/vim")
_ROOT_SSH_DIRECTORY = "/root/.ssh"
_AUTHORIZED_KEYS_LIMIT = 1024 * 1024
# pnpm 12 replaces a shell fallback with its native executable during install.
# npm 12 requires explicit approval of that package's lifecycle scripts.
_PNPM_INSTALL_COMMAND = "npm install -g pnpm --ignore-scripts=false --allow-scripts=pnpm"
_USER_TOOL_SHELL_ENV = '''# Managed by basaltwater for interactive and agent shells.
case ":$PATH:" in
    *":$HOME/.opencode/bin:"*) ;;
    *) PATH="$HOME/.opencode/bin:$PATH" ;;
esac
case ":$PATH:" in
    *":$HOME/.local/bin:"*) ;;
    *) PATH="$HOME/.local/bin:$PATH" ;;
esac
export PATH

export NVM_DIR="${NVM_DIR:-$HOME/.nvm}"
if [ -s "$NVM_DIR/nvm.sh" ] && ! command -v nvm >/dev/null 2>&1; then
    . "$NVM_DIR/nvm.sh"
fi
'''
PACKAGE_UPDATE_MARKER = "/var/lib/basaltwater/state/package-update-complete"
VM_SETUP_SUDOERS_DIR = "/etc/sudoers.d"
CLI_TOOL_PACKAGES = (
    "bc",
    "btop",
    "curl",
    "file",
    "git",
    "jq",
    "less",
    "make",
    "patch",
    "ripgrep",
    "rsync",
    "sqlite3",
    "tmux",
    "tree",
    "unzip",
    "vim",
    "wget",
    "zip",
)
DATA_ANALYSIS_PACKAGES = (
    "csvkit",
    "python3-matplotlib",
    "python3-numpy",
    "python3-pandas",
    "python3-scipy",
)


def _go_release_arch(machine: Optional[str] = None) -> Optional[str]:
    """Return the Go download architecture for a Linux machine name."""
    machine_name = (machine or platform.machine()).strip().lower()
    return _GO_ARCH_BY_MACHINE.get(machine_name)


def _select_go_download(
    payload: object,
    architecture: str,
    requested_version: Optional[str],
) -> tuple[str, str, str]:
    """Return (version, archive, sha256) from the official Go release feed."""
    if not isinstance(payload, list):
        raise RuntimeError("Go release feed did not return an array")
    requested_parts = None
    if requested_version:
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", requested_version):
            raise RuntimeError(f"Invalid requested Go version: {requested_version}")
        requested_parts = tuple(int(part) for part in requested_version.split("."))

    # Go has no LTS. Only the newest stable release is a managed candidate;
    # go.mod directives and BASALTWATER_GO_VERSION specify a minimum, not a line.
    releases = []
    for release in payload:
        if not isinstance(release, dict) or release.get("stable") is not True:
            continue
        version = release.get("version")
        if not isinstance(version, str) or not re.fullmatch(r"go[0-9]+\.[0-9]+\.[0-9]+", version):
            continue
        releases.append((tuple(int(part) for part in version[2:].split(".")), release))
    latest = max((parts for parts, _release in releases), default=None)
    candidates: list[tuple[tuple[int, int, int], str, str, str]] = []
    for version_parts, release in releases:
        if version_parts != latest or (requested_parts and version_parts < requested_parts):
            continue
        version = release["version"]
        for file_info in release.get("files", []):
            if not isinstance(file_info, dict):
                continue
            if (
                file_info.get("os") == "linux"
                and file_info.get("arch") == architecture
                and file_info.get("kind") == "archive"
                and isinstance(file_info.get("filename"), str)
                and isinstance(file_info.get("sha256"), str)
            ):
                filename = file_info["filename"]
                checksum = file_info["sha256"].lower()
                if os.path.basename(filename) != filename:
                    continue
                if len(checksum) != 64 or any(
                    character not in "0123456789abcdef" for character in checksum
                ):
                    continue
                candidates.append(
                    (version_parts, version, filename, checksum)
                )
    if not candidates:
        requested = f" for Go {requested_version}" if requested_version else ""
        raise RuntimeError(f"No supported Linux/{architecture} Go archive found{requested}")
    _parts, version, filename, checksum = max(candidates)
    return version, filename, checksum


def set_user_password(username: str, password: str) -> bool:
    process = run(
        "chpasswd",
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        input_data=f"{username}:{password}\n",
    )
    if process.returncode != 0:
        print(f"  Warning: Failed to set password (exit code {process.returncode}). Check the account and password policy.")
        return False
    return True


def update_and_upgrade_packages(config: SetupConfig) -> None:
    check_debian_package_sources(config)
    already_reconciled = os.path.exists(PACKAGE_UPDATE_MARKER)
    if not config.refresh_packages and already_reconciled:
        print(
            "  ✓ System packages already reconciled; skipping APT update/upgrade "
            "(use --refresh-packages to force it)"
        )
        return

    step_name = "Updating and upgrading packages"
    print("  Updating package lists (APT may wait for another package operation)...")
    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    try:
        update_result = run(
            f"{_APT_GET} {shlex.join(APT_UPDATE_OPTIONS)} -o Dpkg::Use-Pty=0 update -q",
            check=False,
            tee_output=True,
        )
    except CommandTimeoutError as exc:
        failure = PackageUpdateFailure(
            manager="apt",
            category="mirror_network",
            upstream=True,
            recoverable=True,
            summary="APT package list update timed out waiting for mirrors or network",
            guidance="Check DNS, network connectivity, and configured APT mirrors, then rerun apt-get update && apt-get upgrade.",
        )
        if already_reconciled:
            record_deferred_update(config, scope="system_packages", step=step_name, failure=failure)
            warning, guidance = format_deferred_update_warning(
                failure,
                continuing_detail="Continuing setup with existing system packages; other updates will still run.",
            )
            print(warning, flush=True)
            print(guidance, flush=True)
            return
        raise RuntimeError(f"APT package list update failed: {failure.summary}") from exc
    update_rc = getattr(update_result, "returncode", 0)
    if isinstance(update_rc, int) and update_rc != 0:
        stderr_text = getattr(update_result, "stderr", "") or ""
        stdout_text = getattr(update_result, "stdout", "") or ""
        combined = "\n".join(part for part in (str(stderr_text), str(stdout_text)) if part)
        failure = classify_apt_failure(combined, update_rc)
        if already_reconciled and failure.recoverable:
            record_deferred_update(config, scope="system_packages", step=step_name, failure=failure)
            warning, guidance = format_deferred_update_warning(
                failure,
                continuing_detail="Continuing setup with existing system packages; other updates will still run.",
            )
            print(warning, flush=True)
            print(guidance, flush=True)
            return
        details = str(stderr_text).strip() or "check network connectivity and APT sources"
        raise RuntimeError(f"APT package list update failed ({failure.summary}): {details[:300]}")
    print("  Upgrading packages...")
    try:
        upgrade_result = run(
            f"{_APT_GET} upgrade -y -q --with-new-pkgs {shlex.join(APT_UPGRADE_SAFETY_OPTIONS)} "
            f"{_APT_DPKG_NONINTERACTIVE_OPTIONS}",
            check=False,
            tee_output=True,
        )
    except CommandTimeoutError as exc:
        failure = PackageUpdateFailure(
            manager="apt",
            category="mirror_network",
            upstream=True,
            recoverable=True,
            summary="APT package upgrade timed out waiting for mirrors or network",
            guidance="Check DNS, network connectivity, and configured APT mirrors, then rerun apt-get upgrade.",
        )
        if already_reconciled:
            record_deferred_update(config, scope="system_packages", step=step_name, failure=failure)
            warning, guidance = format_deferred_update_warning(
                failure,
                continuing_detail="Continuing setup with existing system packages; other updates will still run.",
            )
            print(warning, flush=True)
            print(guidance, flush=True)
            return
        raise RuntimeError(f"{failure.summary}. {failure.guidance}") from exc
    upgrade_rc = getattr(upgrade_result, "returncode", 0)
    if isinstance(upgrade_rc, int) and upgrade_rc != 0:
        stderr_text = getattr(upgrade_result, "stderr", "") or ""
        stdout_text = getattr(upgrade_result, "stdout", "") or ""
        combined = "\n".join(part for part in (str(stderr_text), str(stdout_text)) if part)
        failure = classify_apt_failure(combined, upgrade_rc)
        if already_reconciled and failure.recoverable:
            record_deferred_update(config, scope="system_packages", step=step_name, failure=failure)
            warning, guidance = format_deferred_update_warning(
                failure,
                continuing_detail="Continuing setup with existing system packages; other updates will still run.",
            )
            print(warning, flush=True)
            print(guidance, flush=True)
            return
        raise RuntimeError(f"{failure.summary}. {failure.guidance}")
    run(f"{_APT_GET} autoremove -y -qq {_APT_DPKG_NONINTERACTIVE_OPTIONS}")

    try:
        marker_parent = os.path.dirname(PACKAGE_UPDATE_MARKER)
        os.makedirs(marker_parent, mode=0o755, exist_ok=True)
        with open(PACKAGE_UPDATE_MARKER, "w", encoding="utf-8") as marker:
            marker.write("basaltwater package reconciliation complete\n")
        os.chmod(PACKAGE_UPDATE_MARKER, 0o644)
    except OSError as exc:
        raise RuntimeError(f"Could not record package reconciliation state: {exc}") from exc
    
    print("  ✓ System packages updated and upgraded")


def check_debian_package_sources(config: SetupConfig) -> None:
    """Check and repair Debian APT sources before package operations."""

    del config
    if is_dry_run():
        print("  [DRY-RUN] Would verify Debian APT sources and archive keyring")
        return
    ensure_debian_package_sources()


def ensure_sudo_installed(config: SetupConfig) -> None:
    install_package("sudo", "sudo", f"{_APT_GET} install -y -qq sudo")


def configure_ipv4_preference(config: SetupConfig) -> None:
    """Prefer IPv4 over IPv6 to avoid hangs when IPv6 is present but non-functional."""
    import re
    gai_conf = "/etc/gai.conf"
    marker = "precedence ::ffff:0:0/96  100"

    if is_dry_run():
        print("  [DRY-RUN] Would configure IPv4 preference in /etc/gai.conf")
        return

    if os.path.exists(gai_conf):
        with open(gai_conf, "r") as f:
            content = f.read()
        if re.search(r"^\s*precedence\s+::ffff:0:0/96\s+100", content, re.MULTILINE):
            print("  ✓ IPv4 preference already configured")
            return
        with open(gai_conf, "a") as f:
            f.write(f"\n# Prefer IPv4 to avoid timeouts when IPv6 is non-functional\n{marker}\n")
    else:
        with open(gai_conf, "w") as f:
            f.write(f"# Prefer IPv4 to avoid timeouts when IPv6 is non-functional\n{marker}\n")

    print("  ✓ Configured IPv4 preference in /etc/gai.conf")


def configure_locale(config: SetupConfig) -> None:
    def locale_configured() -> bool:
        return file_contains("/etc/environment", "LANG=en_US.UTF-8")
    
    if locale_configured():
        print("  ✓ UTF-8 locale already configured")
        return

    if is_dry_run():
        print("  [DRY-RUN] Would configure the UTF-8 locale")
        return
    
    install_package("locales", "locales", f"{_APT_GET} install -y -qq locales")
    run("sed -i 's/# en_US.UTF-8 UTF-8/en_US.UTF-8 UTF-8/' /etc/locale.gen")
    run("locale-gen")
    run("update-locale LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8")
    
    os.environ["LANG"] = "en_US.UTF-8"
    os.environ["LC_ALL"] = "en_US.UTF-8"
    
    with open("/etc/environment", "a+") as f:
        f.seek(0)
        existing = f.read()
        if "LANG=en_US.UTF-8" not in existing:
            f.write('LANG=en_US.UTF-8\nLC_ALL=en_US.UTF-8\n')
    
    print("  ✓ UTF-8 locale configured (en_US.UTF-8)")


def setup_user(config: SetupConfig) -> None:
    if not validate_username(config.username):
        raise ValueError("Invalid setup username")
    safe_username = shlex.quote(config.username)
    
    result = run(f"id {safe_username}", check=False)
    user_exists = result.returncode == 0
    
    if not user_exists:
        run(f"useradd -m -s /bin/bash {safe_username}")
        print(f"  Created new user: {config.username}")
        if config.password:
            if not set_user_password(config.username, config.password):
                raise RuntimeError("Requested user password could not be set")
            print("  Password set")
        else:
            print("  No password configured; relying on SSH key authentication")
    else:
        print(f"  User already exists: {config.username}")
        if config.password:
            if not set_user_password(config.username, config.password):
                raise RuntimeError("Requested user password could not be updated")
            print("  Password updated")
    
    current_groups: set[str] | None = None
    if user_exists:
        group_probe = run(["id", "-nG", config.username], capture_output=True, check=False, timeout=15)
        if group_probe.returncode == 0 and isinstance(getattr(group_probe, "stdout", None), str):
            current_groups = set(group_probe.stdout.split())

    if config.harden_agent or config.privilege_broker_port is not None:
        if current_groups is None or "sudo" in current_groups:
            # gpasswd also fails when the user is already absent. Only tolerate a
            # failure after verifying that the requested restriction holds.
            removal = run(f"gpasswd -d {safe_username} sudo", check=False)
            if removal.returncode != 0:
                groups = run(["id", "-nG", config.username], capture_output=True, check=False, timeout=15)
                if groups.returncode != 0 or "sudo" in (groups.stdout or "").split():
                    raise RuntimeError("Could not verify removal of user sudo privileges")
        sudo_message = "without sudo privileges"
    else:
        if current_groups is None or "sudo" not in current_groups:
            run(f"usermod -aG sudo {safe_username}")
        sudo_message = (
            "with passwordless sudo privileges"
            if config.nopasswd and config.machine_type == "vm"
            else "with password-protected sudo privileges"
        )
    
    if current_groups is not None and "remoteusers" in current_groups:
        user_groups_message = (
            f"  ✓ User configured {sudo_message} and remoteusers group"
        )
    else:
        result = run("getent group remoteusers", check=False)
        if result.returncode == 0:
            run(f"usermod -aG remoteusers {safe_username}")
            user_groups_message = (
                f"  ✓ User configured {sudo_message} and remoteusers group"
            )
        else:
            user_groups_message = f"  ✓ User configured {sudo_message}"

    print(user_groups_message)
    _ensure_vm_setup_user_sudoers(config)


def _ensure_vm_setup_user_sudoers(config: SetupConfig) -> None:
    """Reconcile the VM setup user's optional passwordless sudo rule.

    ``--nopasswd`` enables the managed passwordless sudo rule for non-root VM
    setup users. The rule uses a Basaltwater-owned filename so root-driven setup
    reruns can add, repair, or remove it without changing other policy.
    """
    if config.username == "root":
        return
    if not validate_username(config.username):
        raise ValueError(f"Invalid setup username: {config.username}")
    sudoers_path = os.path.join(
        VM_SETUP_SUDOERS_DIR,
        f"basaltwater-{config.username}",
    )
    sudoers_content = f"{config.username} ALL=(ALL) NOPASSWD:ALL\n"

    if not config.nopasswd or config.machine_type != "vm":
        if is_dry_run():
            print("  [DRY-RUN] Would remove the managed passwordless sudo rule")
            return
        if not os.path.lexists(sudoers_path):
            print("  ✓ Passwordless sudo is not enabled")
            return
        if os.path.islink(sudoers_path) or not os.path.isfile(sudoers_path):
            raise RuntimeError(
                f"Refusing unsafe managed sudoers path: {sudoers_path}"
            )
        with open(sudoers_path, "r", encoding="utf-8") as file_obj:
            if file_obj.read() != sudoers_content:
                raise RuntimeError(
                    f"Refusing to remove modified sudoers policy: {sudoers_path}"
                )
        os.unlink(sudoers_path)
        print("  ✓ Removed managed passwordless sudo rule")
        return

    if is_dry_run():
        print(
            "  [DRY-RUN] Would ensure VM setup sudoers drop-in has mode 0440"
        )
        return

    try:
        existing = os.stat(sudoers_path, follow_symlinks=False)
        if (
            stat.S_ISREG(existing.st_mode)
            and stat.S_IMODE(existing.st_mode) == 0o440
            and existing.st_uid == 0
            and existing.st_gid == 0
        ):
            with open(sudoers_path, "r", encoding="utf-8") as file_obj:
                if file_obj.read() == sudoers_content:
                    print("  ✓ VM setup sudoers already configured (0440)")
                    return
    except (FileNotFoundError, OSError):
        pass

    os.makedirs(VM_SETUP_SUDOERS_DIR, mode=0o755, exist_ok=True)
    descriptor, temporary_path = tempfile.mkstemp(
        dir=VM_SETUP_SUDOERS_DIR,
        prefix=f".basaltwater-{config.username}-",
        text=True,
    )
    descriptor_open = True
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file_obj:
            descriptor_open = False
            file_obj.write(sudoers_content)
            file_obj.flush()
            os.fsync(file_obj.fileno())
        os.chown(temporary_path, 0, 0)
        os.chmod(temporary_path, 0o440)

        validation = run(
            f"visudo -cf {shlex.quote(temporary_path)}",
            check=False,
        )
        if validation.returncode != 0:
            raise RuntimeError(
                f"Generated VM setup sudoers file failed validation: {sudoers_path}"
            )

        os.replace(temporary_path, sudoers_path)
        os.chown(sudoers_path, 0, 0)
        os.chmod(sudoers_path, 0o440)
        print("  ✓ VM setup sudoers configured (root:root, mode 0440)")
    finally:
        if descriptor_open:
            os.close(descriptor)
        try:
            os.unlink(temporary_path)
        except FileNotFoundError:
            pass


def generate_ssh_key(config: SetupConfig) -> None:
    """Generate SSH key pair for user using default algorithm."""
    if is_dry_run():
        print("  [DRY-RUN] Would generate the user's SSH key")
        return
    if not validate_username(config.username):
        raise ValueError("Invalid SSH key username")
    user_home = get_user_home(config.username)
    ssh_dir = f"{user_home}/.ssh"
    private_key = f"{ssh_dir}/id_ed25519"
    public_key = f"{private_key}.pub"

    if os.path.lexists(ssh_dir) and (os.path.islink(ssh_dir) or not os.path.isdir(ssh_dir)):
        raise RuntimeError(f"Refusing non-directory SSH path: {ssh_dir}")
    
    if os.path.exists(private_key):
        print(f"  ✓ SSH key already exists for {config.username}")
        return
    
    safe_private_key = shlex.quote(private_key)
    safe_comment = shlex.quote(f"{config.username}@workstation")
    # Create the directory as its owner before generating keys. Root-created
    # mode-0700 directories prevent a fresh account from writing its key pair.
    _run_as_login_user(
        config.username,
        user_home,
        f"umask 077 && mkdir -p {shlex.quote(ssh_dir)} && "
        f"chmod 700 {shlex.quote(ssh_dir)} && "
        f"ssh-keygen -t ed25519 -f {safe_private_key} -N '' -C {safe_comment} && "
        f"chmod 600 {safe_private_key} && chmod 644 {shlex.quote(public_key)}",
    )
    
    print(f"  ✓ SSH key generated for {config.username} (~/.ssh/id_ed25519)")


def _read_authorized_keys(ssh_fd: int, uid: int, *, root_login: bool = False) -> list[str]:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        descriptor = os.open("authorized_keys", flags, dir_fd=ssh_fd)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise RuntimeError("Could not open a regular authorized_keys file without following links") from exc
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid not in {0, uid} or info.st_nlink != 1:
            raise RuntimeError("Refusing unsafe authorized_keys file ownership or type")
        content = stream.read(_AUTHORIZED_KEYS_LIMIT + 1)
        if len(content) > _AUTHORIZED_KEYS_LIMIT:
            raise RuntimeError("authorized_keys exceeds the setup size limit")
        lines = content.decode("utf-8").splitlines()
        if root_login:
            os.fchmod(stream.fileno(), 0o600)
            os.fchmod(ssh_fd, 0o700)
        return lines


def copy_ssh_keys_to_user(config: SetupConfig) -> None:
    if is_dry_run():
        print("  [DRY-RUN] Would merge root SSH keys into the user's authorized_keys")
        return
    if not validate_username(config.username):
        raise ValueError("Invalid SSH key username")
    account = pwd.getpwnam(config.username)
    if account.pw_uid == 0 and config.username != "root":
        raise ValueError("Refusing to copy SSH keys to a non-root account with UID 0")
    root_login = account.pw_uid == 0
    try:
        with directory_fd(_ROOT_SSH_DIRECTORY) as root_ssh_fd:
            root_info = os.fstat(root_ssh_fd)
            if root_info.st_uid != 0 or root_info.st_mode & 0o022:
                raise RuntimeError("Root SSH directory is not controlled by root")
            root_lines = _read_authorized_keys(root_ssh_fd, 0, root_login=root_login)
    except FileNotFoundError:
        print("  ℹ No SSH keys found in /root/.ssh/authorized_keys to copy")
        return
    if root_login:
        print("  ✓ Root SSH keys already available")
        return

    with directory_fd(account.pw_dir) as home_fd:
        home = os.fstat(home_fd)
        if home.st_uid != account.pw_uid or home.st_mode & 0o022:
            raise RuntimeError("User home must be owned by the login user and protected from other writers")
        try:
            os.mkdir(".ssh", mode=0o700, dir_fd=home_fd)
        except FileExistsError:
            pass
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        ssh_fd = os.open(".ssh", flags, dir_fd=home_fd)
        try:
            info = os.fstat(ssh_fd)
            if info.st_uid not in {0, account.pw_uid} or info.st_mode & 0o022:
                raise RuntimeError("User SSH directory has unsafe ownership or write permissions")
            try:
                user_lines = _read_authorized_keys(ssh_fd, account.pw_uid)
            except FileNotFoundError:
                user_lines = []
            merged = dict.fromkeys([*user_lines, *root_lines])
            temporary = f".authorized_keys-{os.urandom(16).hex()}"
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
            descriptor = os.open(temporary, flags, 0o600, dir_fd=ssh_fd)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    stream.writelines(line + "\n" for line in merged)
                    stream.flush()
                    os.fchown(stream.fileno(), account.pw_uid, account.pw_gid)
                    os.fchmod(stream.fileno(), 0o600)
                    os.fsync(stream.fileno())
                    published = os.fstat(stream.fileno())
                os.replace(temporary, "authorized_keys", src_dir_fd=ssh_fd, dst_dir_fd=ssh_fd)
            finally:
                try:
                    os.unlink(temporary, dir_fd=ssh_fd)
                except FileNotFoundError:
                    pass
            os.fchown(ssh_fd, account.pw_uid, account.pw_gid)
            os.fchmod(ssh_fd, 0o700)
            os.fsync(ssh_fd)
            os.fsync(home_fd)
            with directory_fd(os.path.join(account.pw_dir, ".ssh")) as current_fd:
                current = os.fstat(current_fd)
                keys = os.stat("authorized_keys", dir_fd=current_fd, follow_symlinks=False)
                if (
                    (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)
                    or (keys.st_dev, keys.st_ino) != (published.st_dev, published.st_ino)
                    or (current.st_uid, current.st_gid) != (account.pw_uid, account.pw_gid)
                    or (keys.st_uid, keys.st_gid) != (account.pw_uid, account.pw_gid)
                    or stat.S_IMODE(current.st_mode) != 0o700 or stat.S_IMODE(keys.st_mode) != 0o600
                    or keys.st_nlink != 1
                ):
                    raise RuntimeError("SSH directory or authorized_keys changed during setup")
        finally:
            os.close(ssh_fd)
    print(f"  ✓ SSH keys merged for {config.username}")


def configure_time_sync(config: SetupConfig) -> None:
    tz = config.timezone if config.timezone else "UTC"

    if not can_manage_time_sync(config.machine_type):
        # Guest clock management is optional when the host owns the clock.
        failed = False
        for package, service in (
            ("chrony", "chrony"),
            ("systemd-timesyncd", "systemd-timesyncd"),
        ):
            if is_package_installed(package):
                result = run(f"systemctl disable --now {service}", check=False)
                failed = failed or result.returncode != 0
        result = run(f"timedatectl set-timezone {shlex.quote(tz)}", check=False)
        failed = failed or result.returncode != 0
        if failed:
            print("  ⚠ Guest time settings could not be fully applied; clock remains host-managed")
            return
        print(
            "  ✓ Time synchronization managed by container host "
            f"(guest daemons disabled, timezone: {tz})"
        )
        return

    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    
    if is_package_installed("systemd-timesyncd"):
        print("  Migrating from systemd-timesyncd to chrony...")
        run("systemctl stop systemd-timesyncd")
        run("systemctl disable systemd-timesyncd")
        # Replace systemd-timesyncd and install chrony in one APT transaction.
        run(f"{_APT_GET} install -y -qq chrony systemd-timesyncd-")
        print("  ✓ systemd-timesyncd replaced with chrony")
    else:
        install_package("chrony", "chrony", f"{_APT_GET} install -y -qq chrony")
    
    enabled_check = run("systemctl is-enabled chrony", check=False, capture_output=True)
    if enabled_check.returncode != 0 or (getattr(enabled_check, "stdout", None) or "").strip() != "enabled":
        run("systemctl enable chrony")
    active_check = run("systemctl is-active chrony", check=False, capture_output=True)
    if active_check.returncode != 0 or (getattr(active_check, "stdout", None) or "").strip() != "active":
        run("systemctl start chrony")
    
    tz_matches = (
        os.path.islink("/etc/localtime")
        and os.path.realpath("/etc/localtime") == f"/usr/share/zoneinfo/{tz}"
    )
    if not tz_matches:
        run(f"timedatectl set-timezone {shlex.quote(tz)}")
    print(f"  ✓ Time synchronization configured (chrony, timezone: {tz})")


def _install_tool_packages(packages: Sequence[str], label: str, *, recommends: bool = True) -> None:
    """Share bundle installation while observing fresh state on each side of APT."""
    if is_dry_run():
        print(f"  [DRY-RUN] Would install {label} tools: {', '.join(packages)}")
        return
    missing = missing_packages(packages)
    if not missing:
        print(f"  ✓ {label} tools already installed")
        return

    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    package_args = " ".join(shlex.quote(package) for package in missing)
    options = "" if recommends else "--no-install-recommends "
    result = run(f"{_APT_GET} install -y -qq {options}{package_args}", check=False)
    remaining = missing_packages(missing)
    if result.returncode != 0 or remaining:
        failed = ", ".join(remaining or missing)
        raise RuntimeError(f"{label} tool installation failed: {failed}")

    print(f"  ✓ Installed {label} tools: {', '.join(missing)}")


def _configure_vim() -> None:
    """Install the shared defaults and use Debian's site vimrc hook if available."""
    if is_dry_run():
        print("  [DRY-RUN] Would install Basaltwater Vim defaults")
        return

    defaults = _VIM_CONFIG_DIR / "basaltwater.vim"
    content = (Path(__file__).parent / "config" / defaults.name).read_bytes()
    try:
        info = defaults.lstat()
    except FileNotFoundError:
        info = None
    if info and not stat.S_ISREG(info.st_mode):
        raise RuntimeError(f"Expected a regular file at {defaults}")
    if (
        info is None
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o644
        or info.st_size != len(content)
        or defaults.read_bytes() != content
    ):
        write_bytes_atomic(str(defaults), content, mode=0o644)

    site_vimrc = _VIM_CONFIG_DIR / "vimrc.local"
    if not os.path.lexists(site_vimrc):
        # Publish a complete, editable starter only if the site hook is still free.
        with tempfile.TemporaryDirectory(dir=_VIM_CONFIG_DIR) as staging:
            starter = Path(staging) / site_vimrc.name
            write_text_atomic(str(starter), f"source {defaults}\n", mode=0o644)
            try:
                os.link(starter, site_vimrc)
            except FileExistsError:
                pass
    print(f"  Vim defaults available at {defaults}. Site configuration: {site_vimrc}")


def install_cli_tools(config: SetupConfig) -> None:
    """Install the small command-line baseline shared by development profiles."""
    packages = CLI_TOOL_PACKAGES
    if config.system_type in {"agent_vm", "agent_vm_lite", "agent_code_vm", "agent_workstation",
                               "server_dev", "workstation_dev", "pc_dev"}:
        packages = (*packages, "shellcheck")
    _install_tool_packages(packages, "CLI")
    _configure_vim()


def ensure_python_alias(config: SetupConfig) -> str | None:
    """Expose ``python3`` as ``python`` when the conventional alias is absent."""
    del config
    if is_dry_run():
        print("  [DRY-RUN] Would ensure the python command alias")
        return None

    python3_path = shutil.which("python3")
    if not python3_path:
        print("  ℹ python3 is unavailable; skipping the python command alias")
        return None

    python_path = shutil.which("python")
    if python_path:
        print("  ✓ python command already available")
        return python3_path

    alias_path = _PYTHON_ALIAS_PATH
    if not os.path.isfile(python3_path):
        raise RuntimeError(f"python3 path is not a regular file: {python3_path}")
    if os.path.lexists(alias_path):
        if os.path.islink(alias_path):
            try:
                already_matches = os.path.samefile(alias_path, python3_path)
            except OSError:
                already_matches = False
            if already_matches:
                print("  ✓ python command already points to python3")
                return python3_path
        raise RuntimeError(
            f"Cannot create python alias; an unmanaged path already exists: {alias_path}"
        )

    run(f"ln -s {shlex.quote(python3_path)} {shlex.quote(alias_path)}")
    if not os.path.isfile(alias_path):
        raise RuntimeError("python alias could not be verified after creation")
    print("  ✓ Added python alias to python3")
    return python3_path


def install_data_analysis_tools(config: SetupConfig) -> None:
    """Install the opt-in Python data-analysis bundle."""
    _install_tool_packages(DATA_ANALYSIS_PACKAGES, "Data-analysis")


def install_jupyterlab(config: SetupConfig) -> None:
    """Install the notebook interface with a usable local Python kernel."""
    _install_tool_packages(JUPYTERLAB_PACKAGES, "JupyterLab", recommends=False)


def install_av_tools(config: SetupConfig) -> None:
    """Install the opt-in image, audio, and video processing bundle."""
    _install_tool_packages(AV_TOOL_PACKAGES, "AV")


def install_gl_tools(config: SetupConfig) -> None:
    """Install the opt-in OpenGL inspection and debugging bundle."""
    _install_tool_packages(GL_TOOL_PACKAGES, "OpenGL")


CONTROL_PLANE_PACKAGES = (
    "acl",
    "bash-completion",
    "bc",
    "btop",
    "ca-certificates",
    "bind9-dnsutils",
    "fd-find",
    "file",
    "findutils",
    "fzf",
    "git-lfs",
    "iproute2",
    "iputils-ping",
    "jq",
    "less",
    "lsof",
    "netcat-openbsd",
    "openssh-client",
    "procps",
    "psmisc",
    "ripgrep",
    "rsync",
    "shellcheck",
    "tmux",
    "tree",
    "unzip",
    "vim",
    "wget",
    "zip",
)


def install_control_plane_tools(config: SetupConfig) -> None:
    """Install common Debian administrator and Linux control-plane tools."""
    _install_tool_packages(CONTROL_PLANE_PACKAGES, "Control-plane")
    _configure_vim()


def check_restart_required(config: SetupConfig) -> None:
    if is_dry_run():
        print("  [DRY-RUN] Would inspect restart markers and installed kernels")
        return

    if os.path.exists("/var/run/reboot-required"):
        print("  ⚠ System restart recommended (kernel/system updates)")
        print("  Run 'sudo reboot' when convenient")
        return
    pending_kernel = newer_installed_kernel() if can_modify_kernel() else None
    if pending_kernel:
        print(
            f"  ⚠ Newer kernel installed: {pending_kernel}; "
            "review boot selection and kernel pins, then schedule a restart"
        )
        return
    print("  ✓ No restart requirement detected")


def _run_as_login_user(
    username: str,
    user_home: str,
    command: str,
    *,
    check: bool = True,
    capture_output: bool = False,
    timeout: Optional[float] = DEFAULT_COMMAND_TIMEOUT_SECONDS,
    command_stdout_only: bool = False,
    login_shell: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run a shell command in the target user's home and systemd session."""
    if not validate_username(username):
        raise ValueError("Invalid user command username")
    validate_filesystem_path(user_home)
    if not os.path.isabs(user_home):
        raise ValueError("User command home must be absolute")
    safe_username = shlex.quote(username)
    safe_home = shlex.quote(user_home)
    safe_path = shlex.quote(
        os.pathsep.join(
            (
                os.path.join(user_home, ".local", "bin"),
                os.path.join(user_home, ".opencode", "bin"),
                _USER_COMMAND_SYSTEM_PATH,
            )
        )
    )
    shell_script = (
        'export XDG_RUNTIME_DIR="/run/user/$(id -u)" '
        'DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$(id -u)/bus" && '
        f"cd {safe_home} && {command}"
    )
    bash_flags = "-lc" if login_shell else "-c"
    shell_command = shlex.join(("bash", bash_flags, shell_script))
    if command_stdout_only:
        # Send login startup output to stderr and give the command the original stdout.
        shell_command = shlex.join((
            "bash", "-c", f'exec 3>&1 >&2; exec bash {bash_flags} "$1"',
            "bash", f"{{\n{shell_script}\n}} >&3 3>&-",
        ))
    env_options = USER_SHELL_ENV_OPTIONS if username == "root" else _LOGIN_USER_ENV_OPTIONS
    return run(
        f"runuser -u {safe_username} -- env {shlex.join(env_options)} "
        f"HOME={safe_home} USER={safe_username} LOGNAME={safe_username} "
        f"PATH={safe_path} {shell_command}",
        check=check,
        capture_output=capture_output,
        timeout=timeout,
    )


def _chown_existing_paths(username: str, paths: list[str]) -> None:
    """Ensure existing user-tool paths belong to the target login user."""
    safe_username = shlex.quote(username)
    existing_paths = [path for path in paths if os.path.exists(path)]
    for path in existing_paths:
        run(f"chown -R {safe_username}:{safe_username} {shlex.quote(path)}")


def _user_tool_paths(user_home: str) -> list[str]:
    """Return per-user tool paths that should never be root-owned."""
    return [
        os.path.join(user_home, ".nvm"),
        os.path.join(user_home, ".npm"),
        os.path.join(user_home, ".cache"),
        os.path.join(user_home, ".config"),
        os.path.join(user_home, ".local"),
    ]


def _user_tool_shell_env_path(user_home: str) -> str:
    """Return the managed environment file used by target-user Bash shells."""
    return os.path.join(user_home, *_USER_TOOL_SHELL_ENV_RELATIVE_PATH)


def _ensure_directory_chain(user_home: str, directory: str) -> list[str]:
    """Create a home-relative directory without traversing symlinked components."""
    relative = os.path.relpath(directory, user_home)
    if relative == os.pardir or relative.startswith(f"{os.pardir}{os.path.sep}"):
        raise RuntimeError(f"User tool environment is outside the user home: {directory}")

    current = user_home
    directories = []
    for component in relative.split(os.path.sep):
        current = os.path.join(current, component)
        directories.append(current)
        if os.path.lexists(current):
            if os.path.islink(current) or not os.path.isdir(current):
                raise RuntimeError(f"Refusing unsafe user tool directory: {current}")
            continue
        os.mkdir(current, mode=0o755)
    return directories


def _shell_startup_content(path: str) -> tuple[str, int]:
    """Read one regular shell startup file and retain its permissions."""
    if os.path.lexists(path):
        if os.path.islink(path) or not os.path.isfile(path):
            raise RuntimeError(f"Refusing unsafe shell startup file: {path}")
        with open(path, "r", encoding="utf-8") as file_obj:
            return file_obj.read(), stat.S_IMODE(os.stat(path).st_mode)

    skeleton = os.path.join("/etc/skel", os.path.basename(path))
    if os.path.isfile(skeleton) and not os.path.islink(skeleton):
        with open(skeleton, "r", encoding="utf-8") as file_obj:
            return file_obj.read(), stat.S_IMODE(os.stat(skeleton).st_mode)
    return "", 0o644


def _ensure_shell_startup_block(path: str, *, prepend: bool) -> bool:
    """Source the managed user-tool environment from one Bash startup file."""
    content, mode = _shell_startup_content(path)
    if _USER_TOOL_SHELL_MARKER in content:
        return False

    block = (
        f"{_USER_TOOL_SHELL_MARKER}\n"
        'export BASH_ENV="$HOME/.local/share/basaltwater/shell-env.sh"\n'
        '[ -r "$BASH_ENV" ] && . "$BASH_ENV"\n'
    )
    if prepend:
        updated = block + ("\n" if content else "") + content
    else:
        updated = content
        if updated and not updated.endswith("\n"):
            updated += "\n"
        if updated:
            updated += "\n"
        updated += block
    write_text_atomic(path, updated, mode=mode)
    return True


def _ensure_user_tool_shell_environment(username: str, user_home: str) -> None:
    """Expose user-scoped developer tools to interactive and agent Bash shells."""
    if not validate_username(username):
        raise ValueError(f"Invalid shell environment username: {username}")
    validate_filesystem_path(user_home, must_exist=True)
    if is_dry_run():
        print("  [DRY-RUN] Would update the user's tool shell environment")
        return

    environment_path = _user_tool_shell_env_path(user_home)
    environment_dir = os.path.dirname(environment_path)
    environment_dirs = _ensure_directory_chain(user_home, environment_dir)
    if os.path.lexists(environment_path) and (
        os.path.islink(environment_path) or not os.path.isfile(environment_path)
    ):
        raise RuntimeError(f"Refusing unsafe user tool environment: {environment_path}")
    existing_environment = ""
    if os.path.exists(environment_path):
        with open(environment_path, "r", encoding="utf-8") as file_obj:
            existing_environment = file_obj.read()
    if existing_environment != _USER_TOOL_SHELL_ENV:
        write_text_atomic(environment_path, _USER_TOOL_SHELL_ENV, mode=0o644)
    else:
        os.chmod(environment_path, 0o644)

    bashrc_path = os.path.join(user_home, ".bashrc")
    _ensure_shell_startup_block(bashrc_path, prepend=True)

    login_path = os.path.join(user_home, ".profile")
    for name in (".bash_profile", ".bash_login"):
        candidate = os.path.join(user_home, name)
        if os.path.lexists(candidate):
            login_path = candidate
            break
    _ensure_shell_startup_block(login_path, prepend=False)

    safe_username = shlex.quote(username)
    owned_paths = (*environment_dirs, environment_path, bashrc_path, login_path)
    needs_chown = True
    try:
        account = pwd.getpwnam(username)
        needs_chown = any(
            (info := os.lstat(path)).st_uid != account.pw_uid or info.st_gid != account.pw_gid
            for path in owned_paths
        )
    except (KeyError, OSError):
        needs_chown = True
    if needs_chown:
        run(
            f"chown {safe_username}:{safe_username} "
            + " ".join(shlex.quote(path) for path in owned_paths)
        )


def _ensure_nvm_shell_init(username: str, user_home: str) -> None:
    """Make nvm available to interactive, login, and non-interactive Bash."""
    _ensure_user_tool_shell_environment(username, user_home)


def install_go(config: SetupConfig) -> None:
    if is_dry_run():
        print("  [DRY-RUN] Would install Go")
        return

    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    if missing_packages(("curl", "wget")):
        run(f"{_APT_GET} install -y -qq curl wget")
    requested_version = os.environ.get("BASALTWATER_GO_VERSION") or None
    go_binary = "/usr/local/go/bin/go"
    if not os.path.exists(go_binary):
        found_go = shutil.which("go")
        if found_go:
            go_binary = found_go

    go_arch = _go_release_arch()
    if go_arch is None:
        raise RuntimeError(f"Unsupported Go architecture: {platform.machine()}")

    def _existing_go_version() -> Optional[str]:
        if not os.path.exists(go_binary):
            return None
        installed_result = run(f"{shlex.quote(go_binary)} version", check=False, capture_output=True)
        if installed_result.returncode != 0:
            return None
        version_parts = (installed_result.stdout or "").strip().split()
        candidate = version_parts[2] if len(version_parts) >= 3 else ""
        if not re.fullmatch(r"go[0-9]+\.[0-9]+(?:\.[0-9]+)?", candidate):
            return None
        if requested_version and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", requested_version):
            installed_nums = tuple(int(part) for part in candidate[2:].split("."))
            if len(installed_nums) == 2:
                installed_nums = (*installed_nums, 0)
            requested_nums = tuple(int(part) for part in requested_version.split("."))
            if installed_nums < requested_nums:
                return None
        return candidate

    try:
        result = run(
            "curl -fsSL 'https://go.dev/dl/?mode=json'",
            check=False,
            capture_output=True,
        )
    except CommandTimeoutError:
        existing_go = _existing_go_version()
        if existing_go is not None:
            failure = PackageUpdateFailure(
                manager="tool",
                category="upstream_network",
                upstream=True,
                recoverable=True,
                summary="Upstream Go release check timed out",
                guidance=f"Existing Go installation ({existing_go}) was kept. Rerun setup once go.dev is reachable.",
            )
            record_deferred_update(config, scope="go", step="Installing Go (latest version)", failure=failure)
            warning, guidance = format_deferred_update_warning(
                failure,
                continuing_detail=f"Continuing setup with existing Go ({existing_go}).",
            )
            print(warning, flush=True)
            print(guidance, flush=True)
            return
        raise
    if result.returncode != 0 or not result.stdout.strip():
        existing_go = _existing_go_version()
        if existing_go is not None:
            failure = PackageUpdateFailure(
                manager="tool",
                category="upstream_network",
                upstream=True,
                recoverable=True,
                summary="Failed to reach the official Go release feed",
                guidance=f"Existing Go installation ({existing_go}) was kept. Rerun setup once go.dev is reachable.",
            )
            record_deferred_update(config, scope="go", step="Installing Go (latest version)", failure=failure)
            warning, guidance = format_deferred_update_warning(
                failure,
                continuing_detail=f"Continuing setup with existing Go ({existing_go}).",
            )
            print(warning, flush=True)
            print(guidance, flush=True)
            return
        raise RuntimeError("Failed to retrieve the official Go release feed")
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Official Go release feed returned invalid JSON") from exc
    go_version, go_archive, expected_checksum = _select_go_download(
        payload,
        go_arch,
        requested_version,
    )

    installed_existing_go: Optional[str] = None
    if os.path.exists(go_binary):
        installed_result = run(f"{shlex.quote(go_binary)} version", check=False, capture_output=True)
        if installed_result.returncode == 0:
            version_parts = installed_result.stdout.strip().split()
            installed_version = version_parts[2] if len(version_parts) >= 3 else "unknown"
            if installed_version == go_version:
                print(f"  ✓ Go already up to date ({go_version})")
                return
            if re.fullmatch(r"go[0-9]+\.[0-9]+(?:\.[0-9]+)?", installed_version):
                installed_existing_go = installed_version
            print(f"  Updating Go from {installed_version} to {go_version}...")
        else:
            print("  ⚠ Existing Go binary could not report a version; reinstalling")
    
    download_url = f"https://go.dev/dl/{go_archive}"
    with tempfile.TemporaryDirectory(prefix="basaltwater-go-release-") as temporary_dir:
        archive_path = os.path.join(temporary_dir, go_archive)
        try:
            run(
                f"wget -q --https-only {shlex.quote(download_url)} "
                f"-O {shlex.quote(archive_path)}"
            )
        except (CommandExecutionError, CommandTimeoutError) as exc:
            if installed_existing_go is not None:
                timed_out = isinstance(exc, CommandTimeoutError)
                output = exc.stderr or ""
                failure = classify_upstream_tool_failure(
                    "tool",
                    "Go",
                    output,
                    None if timed_out else exc.returncode,
                    timed_out=timed_out,
                ) or PackageUpdateFailure(
                    manager="tool",
                    category="upstream_network",
                    upstream=True,
                    recoverable=True,
                    summary=f"Upstream Go archive download failed ({go_version})",
                    guidance=f"Existing Go installation ({installed_existing_go}) was kept. Rerun setup once go.dev is reachable.",
                )
                record_deferred_update(config, scope="go", step="Installing Go (latest version)", failure=failure)
                warning, guidance = format_deferred_update_warning(
                    failure,
                    continuing_detail=f"Continuing setup with existing Go ({installed_existing_go}).",
                )
                print(warning, flush=True)
                print(guidance, flush=True)
                return
            raise
        checksum_result = run(
            f"sha256sum {shlex.quote(archive_path)}",
            check=False,
            capture_output=True,
        )
        actual_checksum = (
            checksum_result.stdout.strip().split()[0]
            if checksum_result.returncode == 0
            else ""
        )
        if actual_checksum != expected_checksum:
            raise RuntimeError(f"Checksum verification failed for {go_archive}")
        run("rm -rf /usr/local/go")
        run(f"tar -C /usr/local -xzf {shlex.quote(archive_path)}")
    
    profile_d_path = "/etc/profile.d/go.sh"
    with open(profile_d_path, "w") as f:
        f.write('export PATH=$PATH:/usr/local/go/bin\n')
    run(f"chmod +x {profile_d_path}")
    
    print(f"  ✓ Go {go_version} installed")


def _node_baseline_is_usable(
    username: str,
    user_home: str,
    nvm_env: str,
) -> bool:
    """Require a maintained nvm default and directly executable npm/pnpm."""
    nvm_default_env = f"{nvm_env} && nvm use default >/dev/null"
    pnpm_probe = shlex.quote(
        "import subprocess; subprocess.run(['pnpm', '--version'], check=True)"
    )
    result = _run_as_login_user(
        username,
        user_home,
        f"{nvm_default_env} && node --version && "
        "npm --version >/dev/null 2>&1 && "
        f"python3 -c {pnpm_probe} >/dev/null 2>&1",
        check=False,
        capture_output=True,
        command_stdout_only=True,
        login_shell=False,
    )
    return result.returncode == 0 and is_supported_node((result.stdout or "").strip())


def install_node_for_user(
    username: str,
    user_home: str,
    *,
    refresh: bool = False,
    config: Optional[SetupConfig] = None,
) -> None:
    """Install nvm-managed Node.js for a specific login/build user."""
    if is_dry_run():
        print("  [DRY-RUN] Would install Node.js for the setup user")
        return

    nvm_dir = f"{user_home}/.nvm"
    safe_nvm_dir = shlex.quote(nvm_dir)
    nvm_sh = os.path.join(nvm_dir, "nvm.sh")
    node_installer = shlex.quote(os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib", "node_install.py",
    ))
    install_binary = f"python3 -I {node_installer} {safe_nvm_dir}"
    apt_env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}

    _chown_existing_paths(username, _user_tool_paths(user_home))
    
    if os.path.exists(nvm_sh):
        _ensure_nvm_shell_init(username, user_home)
        nvm_env = (
            f"export NVM_DIR={safe_nvm_dir} && "
            '[ -s "$NVM_DIR/nvm.sh" ] && . "$NVM_DIR/nvm.sh" --no-use'
        )
        verify_result = _run_as_login_user(
            username,
            user_home,
            f"{nvm_env} && nvm --version",
            check=False,
            login_shell=False,
        )
        if verify_result.returncode == 0:
            print("  ✓ nvm already installed")
        else:
            raise RuntimeError("Existing nvm installation could not be loaded for user")

        if not refresh:
            if _node_baseline_is_usable(username, user_home, nvm_env):
                return

            print("  Repairing Node.js LTS, npm, and pnpm baseline")
            target = resolve_node_release("lts/*")
            if missing_packages(("libstdc++6", "libatomic1")):
                run(f"{_APT_GET} install -y -qq libstdc++6 libatomic1", env=apt_env)
            nvm_target_env = f"{nvm_env} && nvm use {shlex.quote(target)}"
            _run_as_login_user(
                username,
                user_home,
                f'{nvm_env} && {install_binary} {target} && nvm use {target} && '
                f'[ "$(node --version)" = {shlex.quote(target)} ] && nvm alias default {target}',
            )
            npm_freshness = shlex.join(npm_freshness_args())
            npm_freshness_suffix = f" {npm_freshness}" if npm_freshness else ""
            _run_as_login_user(
                username,
                user_home,
                f"{nvm_target_env} && {_PNPM_INSTALL_COMMAND}{npm_freshness_suffix}",
            )
            _chown_existing_paths(username, _user_tool_paths(user_home))
            if not _node_baseline_is_usable(username, user_home, nvm_env):
                raise RuntimeError(
                    "Node.js setup could not restore the node, npm, and pnpm baseline"
                )
            print("  ✓ Node.js LTS + NPM + PNPM baseline repaired for user")
            return
        print("  Refreshing Node.js LTS, npm, and pnpm")
        existing_usable = _node_baseline_is_usable(username, user_home, nvm_env)
        try:
            target = resolve_node_release("lts/*")
            if missing_packages(("libstdc++6", "libatomic1")):
                run(f"{_APT_GET} install -y -qq libstdc++6 libatomic1", env=apt_env)
            nvm_target_env = f"{nvm_env} && nvm use {shlex.quote(target)}"
            _run_as_login_user(
                username,
                user_home,
                f'{nvm_env} && {install_binary} {target} && nvm use {target} && '
                f'[ "$(node --version)" = {shlex.quote(target)} ] && nvm alias default {target}',
            )
            npm_freshness = shlex.join(npm_freshness_args())
            npm_freshness_suffix = f" {npm_freshness}" if npm_freshness else ""
            _run_as_login_user(
                username,
                user_home,
                f"{nvm_target_env} && npm install -g npm@latest{npm_freshness_suffix}",
            )
            _run_as_login_user(
                username,
                user_home,
                f"{nvm_target_env} && {_PNPM_INSTALL_COMMAND}{npm_freshness_suffix}",
            )
        except (CommandExecutionError, CommandTimeoutError, OSError, RuntimeError) as exc:
            timed_out = isinstance(exc, CommandTimeoutError)
            detail = (getattr(exc, "stderr", None) or "") + "\n" + str(exc)
            failure = classify_upstream_tool_failure(
                "tool",
                "Node.js/npm/pnpm",
                detail,
                getattr(exc, "returncode", None) if not timed_out else None,
                timed_out=timed_out,
            )
            if failure is None and isinstance(exc, OSError) and not isinstance(exc, (PermissionError, FileNotFoundError)):
                failure = PackageUpdateFailure(
                    manager="tool",
                    category="upstream_network",
                    upstream=True,
                    recoverable=True,
                    summary="Upstream Node.js/npm/pnpm refresh failed due to a network error",
                    guidance="Existing Node.js, npm, and pnpm baseline was kept. Rerun refresh once upstream registries recover.",
                )
            _chown_existing_paths(username, _user_tool_paths(user_home))
            if existing_usable and failure is not None and _node_baseline_is_usable(username, user_home, nvm_env):
                record_deferred_update(
                    config,
                    scope="node",
                    step="Installing Node.js (nvm + latest LTS + PNPM)",
                    failure=failure,
                )
                warning, guidance = format_deferred_update_warning(
                    failure,
                    continuing_detail="Continuing setup with existing Node.js, npm, and pnpm baseline.",
                )
                print(warning, flush=True)
                print(guidance, flush=True)
                return
            raise
        _chown_existing_paths(username, _user_tool_paths(user_home))
        if not _node_baseline_is_usable(username, user_home, nvm_env):
            raise RuntimeError(
                "Node.js setup could not verify the refreshed node, npm, and pnpm baseline"
            )
        print("  ✓ Node.js LTS + NPM (latest) + PNPM refreshed for user")
        return
    
    target = resolve_node_release("lts/*")
    if missing_packages(("curl", "libstdc++6", "libatomic1")):
        run(f"{_APT_GET} install -y -qq curl libstdc++6 libatomic1", env=apt_env)

    # Install nvm as the user, explicitly setting NVM_DIR to avoid picking up
    # any system-wide NVM_DIR (e.g. /opt/nvm) from the environment
    result = _run_as_login_user(
        username,
        user_home,
        f"export NVM_DIR={safe_nvm_dir} && "
        + installer_command("nvm"),
        check=False
    )
    _chown_existing_paths(username, _user_tool_paths(user_home))
    if result.returncode != 0 or not os.path.exists(nvm_sh):
        raise RuntimeError("nvm installation failed")
    
    # Install Node.js LTS
    nvm_env = f"export NVM_DIR={safe_nvm_dir} && [ -s \"$NVM_DIR/nvm.sh\" ] && . \"$NVM_DIR/nvm.sh\" --no-use"
    nvm_target_env = f"{nvm_env} && nvm use {shlex.quote(target)}"
    _run_as_login_user(
        username,
        user_home,
        f'{nvm_env} && {install_binary} {target} && nvm use {target} && '
        f'[ "$(node --version)" = {shlex.quote(target)} ] && nvm alias default {target}',
    )
    
    # Update npm and install pnpm
    npm_freshness = shlex.join(npm_freshness_args())
    npm_freshness_suffix = f" {npm_freshness}" if npm_freshness else ""
    _run_as_login_user(
        username,
        user_home,
        f"{nvm_target_env} && npm install -g npm@latest{npm_freshness_suffix}",
    )
    _run_as_login_user(
        username,
        user_home,
        f"{nvm_target_env} && {_PNPM_INSTALL_COMMAND}{npm_freshness_suffix}",
    )
    
    _ensure_nvm_shell_init(username, user_home)
    _chown_existing_paths(username, _user_tool_paths(user_home))
    if not _node_baseline_is_usable(username, user_home, nvm_env):
        raise RuntimeError(
            "Node.js setup could not verify the installed node, npm, and pnpm baseline"
        )
    
    print("  ✓ nvm + Node.js LTS + NPM (latest) + PNPM installed for user")


def install_node(config: SetupConfig) -> None:
    install_node_for_user(
        config.username,
        get_user_home(config.username),
        refresh=config.refresh_packages,
        config=config,
    )


def _validate_uv_install_script(script_path: str) -> bool:
    """Basic validation for uv installer script content before execution."""
    try:
        with open(script_path, "r", encoding="utf-8") as f:
            content = f.read()
    except OSError:
        return False

    stripped_content = content.lstrip()
    if not stripped_content.startswith("#!/bin/sh") and not stripped_content.startswith("#!/usr/bin/env sh"):
        return False
    if "astral.sh/uv" not in content and "github.com/astral-sh/uv" not in content:
        return False
    if "uv" not in content:
        return False
    suspicious_patterns = ["rm -rf /", "chmod -R 777 /", "mkfs.", "dd if="]
    if any(pattern in content for pattern in suspicious_patterns):
        return False
    return True


def install_or_update_uv(
    user_home: str,
    username: Optional[str] = None,
    *,
    update: bool = True,
) -> bool:
    """Install or update uv; success requires an executable that reports its version."""
    validate_filesystem_path(user_home)
    if not os.path.isabs(user_home):
        raise ValueError("User tool home must be absolute")
    if username and not validate_username(username):
        raise ValueError("Invalid uv installation username")
    uv_path = os.path.join(user_home, ".local", "bin", "uv")
    safe_home = shlex.quote(user_home)
    if is_dry_run():
        print("  [DRY-RUN] Skipping uv install/update")
        return True

    uv_tool_paths = [
        os.path.join(user_home, ".local"),
        os.path.join(user_home, ".cache"),
    ]
    if username:
        _chown_existing_paths(username, uv_tool_paths)
    safe_uv_path = shlex.quote(uv_path)

    def usable() -> bool:
        if not os.path.isfile(uv_path) or not os.access(uv_path, os.X_OK):
            return False
        try:
            if username:
                result = _run_as_login_user(
                    username, user_home, f"{safe_uv_path} --version",
                    check=False, capture_output=True, timeout=10,
                    login_shell=False,
                )
            else:
                result = run(
                    f"env HOME={safe_home} {safe_uv_path} --version",
                    check=False, capture_output=True, timeout=10,
                )
        except OSError:
            # Includes run()'s CommandTimeoutError (a TimeoutError subclass).
            return False
        return result.returncode == 0 and re.fullmatch(
            r"uv [0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?(?: \([^\r\n()]+\))?",
            (result.stdout or "").strip(),
        ) is not None

    freshly_installed = False
    if not usable():
        if os.path.lexists(uv_path) and not (
            os.path.isfile(uv_path) or os.path.islink(uv_path)
        ):
            print(f"  ✗ Refusing to replace non-file uv path: {uv_path}")
            return False
        fd, installer_path = tempfile.mkstemp(prefix="basaltwater_uv_install_", suffix=".sh")
        os.close(fd)
        safe_installer = shlex.quote(installer_path)

        try:
            download_result = run(
                [
                    "/usr/bin/prlimit",
                    f"--fsize={MAX_INSTALLER_BYTES}",
                    "--",
                    "curl",
                    "-fsSL",
                    "--proto",
                    "=https",
                    "--proto-redir",
                    "=https",
                    "--tlsv1.2",
                    "--max-time",
                    "120",
                    "--max-filesize",
                    str(MAX_INSTALLER_BYTES),
                    "https://astral.sh/uv/install.sh",
                    "-o",
                    installer_path,
                ],
                check=False
            )
            if download_result.returncode != 0:
                return False

            file_mode = os.stat(installer_path).st_mode & 0o777
            if (file_mode & 0o033) != 0:
                print("  ✗ Downloaded uv installer file permissions are too broad")
                return False

            if not _validate_uv_install_script(installer_path):
                print("  ✗ Downloaded uv installer failed validation")
                return False

            record_installer("uv", installer_path)

            # mkstemp creates a root-only file. The validated installer must
            # be readable by the unprivileged account that executes it.
            if username:
                os.chmod(installer_path, 0o644)

            # Remove only the invalid entry, never a symlink's target or a directory.
            if os.path.lexists(uv_path):
                os.unlink(uv_path)

            if username:
                install_result = _run_as_login_user(
                    username,
                    user_home,
                    f"sh {safe_installer}",
                    check=False,
                    login_shell=False,
                )
            else:
                install_result = run(f"env HOME={safe_home} sh {safe_installer}", check=False)

            if install_result.returncode != 0 or not usable():
                print("  ✗ uv installation did not produce a usable executable")
                return False
            freshly_installed = True
        finally:
            try:
                os.unlink(installer_path)
            except OSError:
                pass

    if freshly_installed or not update:
        if not freshly_installed:
            print("  ✓ uv available; skipping update")
        return True

    if username:
        update_result = _run_as_login_user(
            username,
            user_home,
            f"{safe_uv_path} self update",
            check=False,
            login_shell=False,
        )
        _chown_existing_paths(username, uv_tool_paths)
    else:
        update_result = run(f"env HOME={safe_home} {safe_uv_path} self update", check=False)

    if not usable():
        print("  ✗ uv is unusable after update")
        return False
    if update_result.returncode == 0:
        print("  ✓ uv updated")
    else:
        print("  ⚠ uv update failed")

    return True


def install_python(config: SetupConfig) -> None:
    """Install Python tooling (aliases and uv)."""
    if is_dry_run():
        print("  [DRY-RUN] Would install Python tooling")
        return

    user_home = get_user_home(config.username)

    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    if missing_packages(("python3", "python3-venv", "curl")):
        run(f"{_APT_GET} install -y -qq python3 python3-venv curl")

    python3_path = ensure_python_alias(config)
    if python3_path:
        print("  ✓ python3 command already available")
    else:
        raise RuntimeError("python3 command unavailable after package installation")

    uv_preexisting = os.path.exists(f"{user_home}/.local/bin/uv")
    if install_or_update_uv(
        user_home=user_home,
        username=config.username,
        update=config.refresh_packages,
    ):
        if uv_preexisting:
            print("  ✓ uv already installed")
        else:
            print("  ✓ uv installed")
    else:
        raise RuntimeError("uv installation failed")

    print("  ℹ Remote systems skip shell autocompletion setup")


def configure_auto_update_uv(config: SetupConfig) -> None:
    """Configure automatic updates for uv."""
    user_home = get_user_home(config.username)
    uv_path = f"{user_home}/.local/bin/uv"

    configured = configure_maintenance_timer(
        service_name="auto-update-uv",
        service_desc="Auto-update uv package manager",
        timer_desc="Auto-update uv weekly",
        script_path="/opt/basaltwater/common/service_tools/auto_update_uv.py",
        schedule="Sun *-*-* 05:00:00",
        check_path=uv_path,
        check_name="uv",
        user=config.username,
        environment={ECOSYSTEM_AUTO_UPGRADE_ENV: "0"},
        purpose="auto-update",
    )
    if not configured:
        raise RuntimeError("uv auto-update timer failed verification")


def configure_auto_update_gogs(config: SetupConfig) -> None:
    """Configure automatic updates for Gogs."""
    configured = configure_maintenance_timer(
        service_name="auto-update-gogs",
        service_desc="Auto-update Gogs service",
        timer_desc="Auto-update Gogs weekly",
        script_path="/opt/basaltwater/common/service_tools/auto_update_gogs.py",
        schedule="Sun *-*-* 05:30:00",
        check_path="/usr/local/bin/gogs",
        check_name="Gogs",
        purpose="auto-update",
    )
    if not configured:
        raise RuntimeError("Gogs auto-update timer failed verification")


def configure_auto_update_homebox(config: SetupConfig) -> None:
    """Configure automatic HomeBox updates after a successful service setup."""
    del config
    configured = configure_maintenance_timer(
        service_name="auto-update-homebox",
        service_desc="Auto-update HomeBox inventory service",
        timer_desc="Auto-update HomeBox weekly",
        script_path="/opt/basaltwater/common/service_tools/auto_update_homebox.py",
        schedule="Sun *-*-* 06:00:00",
        check_path="/opt/homebox/current/homebox",
        check_name="HomeBox",
        purpose="auto-update",
    )
    if not configured:
        raise RuntimeError("HomeBox auto-update timer failed verification")


def install_mail_utils(config: SetupConfig) -> None:
    """Install mail utilities for email notifications."""
    # Only install if mailbox notifications are configured
    if not config.notify_specs:
        return
    
    has_mailbox = any(spec[0] == 'mailbox' for spec in config.notify_specs)
    if not has_mailbox:
        print("  ℹ No mailbox notifications configured, skipping mail utilities")
        return
    
    if is_package_installed("bsd-mailx"):
        print("  ✓ Mail utilities already installed")
        return
    
    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    run(f"{_APT_GET} install -y -qq bsd-mailx")
    
    print("  ✓ Mail utilities installed")


def install_apt_packages(config: SetupConfig) -> None:
    """Install additional packages via apt."""
    if not config.apt_packages:
        return
    
    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    print("  Installing custom apt packages...")
    packages = list(dict.fromkeys(validate_package_name(package) for package in config.apt_packages))
    missing = missing_packages(packages)
    missing_set = set(missing)
    for package in packages:
        if package not in missing_set:
            print(f"  ✓ {package} already installed")
    if not missing:
        return

    architecture = None
    selectors: list[str] = []
    for package in missing:
        selector = package
        if "." in package or "+" in package or package.endswith("-"):
            # APT also uses punctuation for actions and fallback matches.
            # Replay names such as g++ literally for the native architecture.
            if architecture is None:
                architecture = validate_package_name(
                    run(["dpkg", "--print-architecture"], capture_output=True).stdout.strip()
                )
            selector = f"?and(?exact-name({package}),?architecture({architecture}))"
        selectors.append(shlex.quote(selector))

    print(f"  Installing {', '.join(missing)}...")
    run(f"{_APT_GET} install -y -qq {' '.join(selectors)}")
    remaining = missing_packages(missing)
    if remaining:
        raise RuntimeError(f"Requested package was not installed: {remaining[0]}")
    for package in missing:
        print(f"  ✓ {package} installed")


def install_flatpak_packages(config: SetupConfig) -> None:
    """Install additional packages via flatpak."""
    if not config.flatpak_packages:
        return
    
    from lib.machine_state import is_container
    from desktop.apps_steps import (
        FLATPAK_REMOTE,
        install_flatpak_if_needed,
        is_flatpak_app_installed,
        update_system_flatpak,
    )
    
    # In containers, flatpak often doesn't work
    if is_container():
        print("  ⚠ Container detected: skipping flatpak package installation")
        return
    
    # Ensure flatpak is installed
    if not install_flatpak_if_needed():
        raise RuntimeError("Flatpak is unavailable or its system Flathub remote could not be configured")
    
    print("  Installing custom flatpak packages...")
    for package in config.flatpak_packages:
        if is_flatpak_app_installed(package, system=True):
            if config.refresh_packages:
                update_system_flatpak(package, config=config)
            else:
                print(f"  ✓ {package} already installed")
        else:
            print(f"  Installing {package}...")
            run(["flatpak", "install", "--system", "-y", "--", FLATPAK_REMOTE, package])
            # Verify installation
            if is_flatpak_app_installed(package, system=True):
                print(f"  ✓ {package} installed")
            else:
                raise RuntimeError(f"Requested Flatpak package was not installed: {package}")
