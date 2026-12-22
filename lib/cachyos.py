"""Explicit support boundary for local, user-owned CachyOS coding desktops."""

from __future__ import annotations

import argparse
import copy
from dataclasses import fields
from functools import lru_cache
import ipaddress
import os
from pathlib import Path
import platform
import pwd
import shutil
import subprocess

from lib.config import SetupConfig
from lib.validation import (
    validate_agent_repositories,
    validate_filesystem_path,
    validate_network_ip_or_cidr,
)
from lib.validators import validate_host, validate_username


PROFILE = "agent_cachyos"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
_LAN_NETWORKS = tuple(ipaddress.ip_network(value) for value in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
))
_OPTIONS = {
    "host", "username", "system_type", "dry_run", "machine_type",
    "agent_tools", "no_agent_tools", "install_node", "install_python",
    "install_go", "install_git_lfs", "install_av_tools", "install_gl_tools", "install_audio_tools",
    "install_node_versions", "update_nvm_npm", "install_game_dev",
    "install_godot", "install_sunshine", "install_moonlight", "install_gaming",
    "install_obs", "install_blender", "install_kdenlive", "install_krita",
    "install_inkscape", "install_scribus", "install_audacity", "install_ardour",
    "install_musescore",
    "install_lmms", "install_freecad", "install_kicad", "install_shotcut",
    "install_gimp", "install_remmina", "install_sysadmin_tools",
    "install_material_maker", "install_etcher", "install_butler", "install_steamcmd",
    "agent_workspace", "agent_repos", "web_interfaces",
    "web_interface_host", "web_interface_port", "t3code_desktop",
    "lan_access", "access_sources", "clear_access_sources",
    "install_ssh", "ssh_password_auth", "ssh_password_window",
    "notify_specs", "notification_level", "notification_strict_https", "notification_ca_file",
}
_CONTROLLER_OPTIONS = {"restart_if_needed", "wait_for_restart"}
_CONFIG_OPTIONS = (_OPTIONS - {"no_agent_tools"}) | {
    "agent_tools_removed", "install_gh", "install_codex", "install_claude",
    "install_opencode", "install_antigravity",
    "clear_lan_access",
    # Shared config metadata from older snapshots; this profile never applies it.
    "timezone",
}


def is_cachyos() -> bool:
    try:
        return platform.freedesktop_os_release().get("ID") == "cachyos"
    except OSError:
        return False


@lru_cache(maxsize=2)
def _default_arg_items(for_remote: bool) -> tuple[tuple[str, object], ...]:
    from lib.arg_parser import add_setup_arguments

    parser = argparse.ArgumentParser(add_help=False)
    add_setup_arguments(parser, for_remote=for_remote, allow_steps=True,
                        include_system_type=not for_remote)
    parsed = parser.parse_args(
        ["--system-type", PROFILE] if for_remote else [PROFILE, "localhost"]
    )
    return tuple(vars(parsed).items())


def _default_args(*, for_remote: bool = False) -> argparse.Namespace:
    return argparse.Namespace(**{
        name: copy.deepcopy(value) if isinstance(value, (list, dict, set)) else value
        for name, value in _default_arg_items(for_remote)
    })


def cachyos_config_from_args(
    args: argparse.Namespace, *, for_remote: bool = False,
) -> SetupConfig:
    """Reject unrelated setup features before config normalization or side effects."""
    defaults = vars(_default_args(for_remote=for_remote))
    for name, value in vars(args).items():
        if name in _OPTIONS or name in _CONTROLLER_OPTIONS or name == "command":
            continue
        if value != defaults.get(name) and value is not None and value is not False:
            raise ValueError(f"agent_cachyos does not support setup option {name!r}")
    copied = _default_args() if for_remote else argparse.Namespace(**defaults)
    for name in _OPTIONS:
        if hasattr(args, name) and (
            name in {"install_ssh", "ssh_password_auth", "ssh_password_window"}
            or getattr(args, name) != defaults.get(name)
        ):
            setattr(copied, name, getattr(args, name))
    copied.host = getattr(args, "host", "localhost")
    copied.username = getattr(args, "username", None) or pwd.getpwuid(os.getuid()).pw_name
    # Preserve the workstation's timezone without probing the controller/target.
    copied.timezone = "UTC"
    # Server profiles infer a wildcard bind from access flags. Desktop access
    # policy must not widen the listener: require an explicit private bind.
    if copied.web_interfaces and copied.web_interface_host is None:
        copied.web_interface_host = "127.0.0.1"
    config = SetupConfig.from_args(copied, PROFILE)
    validate_cachyos_config(config)
    # Invocation context is deliberately not part of saved setup policy. Resolve
    # fresh defaults only on the target, preserving explicit/replayed booleans.
    config._cachyos_remote_setup = for_remote
    return config


def validate_cachyos_config(config: SetupConfig) -> None:
    """Fail closed when generic callers select features outside this composition."""
    config._validate_ssh_settings()
    baseline_args = _default_args()
    # This comparison baseline must not discover the controller's account.
    baseline_args.username = "basaltwater"
    baseline_args.timezone = "UTC"
    baseline = SetupConfig.from_args(baseline_args, PROFILE)
    for field in fields(config):
        if field.name not in _CONFIG_OPTIONS and (
            getattr(config, field.name) != getattr(baseline, field.name)
        ):
            raise ValueError(f"agent_cachyos does not support {field.name!r}")
    if config.system_type != PROFILE:
        raise ValueError("Expected agent_cachyos profile")
    if not validate_host(config.host) or config.host not in LOCAL_HOSTS:
        raise ValueError("agent_cachyos supports local setup only; use localhost")
    if config.machine_type not in {"auto", "hardware"}:
        raise ValueError("agent_cachyos supports existing bare-metal workstations only")
    if not validate_username(config.username) or config.username == "root":
        raise ValueError("Run agent_cachyos as your existing non-root desktop user")
    from lib.notifications import (
        normalize_notification_ca_file, normalize_notification_level, normalize_notification_strict_https,
        validate_notification_args,
    )

    validate_notification_args(config.notify_specs)
    if any(kind not in ("webhook", "web-panel") for kind, _ in config.notify_specs or []):
        raise ValueError("agent_cachyos supports webhook notifications only; mailbox is unsupported")
    normalize_notification_level(config.notification_level)
    normalize_notification_ca_file(
        config.notification_ca_file,
        normalize_notification_strict_https(config.notification_strict_https, config.notification_ca_file),
    )
    if config.web_interfaces:
        host = config.web_interface_host if config.web_interface_host is not None else "127.0.0.1"
        if not isinstance(host, str) or not host:
            raise ValueError(
                "CachyOS T3 Code bind must be 127.0.0.1 or a private IPv4 address"
            )
        if host == "localhost":
            host = "127.0.0.1"
        try:
            normalized_host = validate_network_ip_or_cidr(
                host, "CachyOS T3 Code bind address"
            )
            bind_address = ipaddress.ip_address(normalized_host)
        except ValueError as exc:
            raise ValueError(
                "CachyOS T3 Code bind must be 127.0.0.1 or a private IPv4 address"
            ) from exc
        if host != "127.0.0.1" and not any(bind_address in network for network in _LAN_NETWORKS):
            raise ValueError(
                "CachyOS T3 Code bind must be 127.0.0.1 or a private IPv4 address"
            )
        config.web_interface_host = str(bind_address)
    elif config.web_interface_host is not None:
        raise ValueError("--web-interface-host requires --web-interface t3code")
    elif config.web_interface_port != 3773:
        raise ValueError("--web-interface-port requires --web-interface t3code")
    if config.web_interfaces and (
        (config.install_ssh is not None and config.web_interface_port == 22)
        or (config.ssh_password_window is not None and config.web_interface_port == 2222)
    ):
        raise ValueError("Choose a T3 port outside the managed SSH ports (22 and password-window port 2222)")
    if config.web_interfaces and (
        type(config.web_interface_port) is not int or not 1024 <= config.web_interface_port <= 65535
    ):
        raise ValueError("CachyOS T3 Code requires an unprivileged port (1024-65535)")
    validate_agent_repositories(config.agent_repos)
    from common.cachyos_firewall import firewall_requested, validate_sources

    validate_sources(config.access_sources or [])
    if firewall_requested(config) and config.web_interfaces and (
        config.web_interface_port in (3389, 48010)
        or 47984 <= config.web_interface_port <= 47990
    ):
        raise ValueError("Choose a T3 port outside the protected RDP/Sunshine ports for managed firewall access")
    if config.agent_workspace:
        validate_filesystem_path(config.agent_workspace)
        if not os.path.isabs(config.agent_workspace):
            raise ValueError("--agent-workspace must be an absolute path")


def _no_new_privs() -> bool:
    """Detect the inherited Linux flag that keeps sudo from elevating."""
    try:
        with open("/proc/self/status", "rb") as status:
            return any(line.partition(b":")[2].strip() == b"1"
                       for line in status if line.startswith(b"NoNewPrivs:"))
    except OSError:
        return False


def preflight_cachyos(config: SetupConfig, *, requires_sudo: bool = True) -> None:
    """Read-only checks; dry-run plans can also be generated on the CI host."""
    validate_cachyos_config(config)
    config.validate_agent_provider_selection()
    from lib.cachyos_refresh import saved_setup_record
    from lib.cachyos_ssh_policy import resolve_ssh_policy

    target_is_cachyos = is_cachyos()
    if config.dry_run:
        resolve_ssh_policy(config, target_is_cachyos=target_is_cachyos)
        validate_cachyos_config(config)
        saved_setup_record(config)
        return
    if not target_is_cachyos or platform.machine() != "x86_64":
        raise ValueError("agent_cachyos requires CachyOS on x86_64")
    try:
        account = pwd.getpwnam(config.username)
    except KeyError as exc:
        raise ValueError(f"Existing desktop account not found: {config.username}") from exc
    if os.geteuid() == 0 or os.geteuid() != account.pw_uid:
        raise ValueError("Run setup from a terminal as the existing desktop user, without sudo")
    from lib.machine_state import detect_machine_type

    if detect_machine_type() != "hardware":
        raise ValueError("agent_cachyos requires an existing bare-metal workstation")
    if not shutil.which("pacman") or not shutil.which("plasmashell"):
        raise ValueError("CachyOS with KDE Plasma must already be installed")
    validate_filesystem_path(account.pw_dir, must_exist=True, check_writable=True)
    if os.path.realpath(os.path.expanduser("~")) != os.path.realpath(account.pw_dir):
        raise ValueError("HOME must belong to the invoking desktop user")
    if config.install_codex and os.environ.get("CODEX_HOME"):
        codex_home = os.environ["CODEX_HOME"]
        validate_filesystem_path(codex_home)
        if os.path.realpath(codex_home) != os.path.realpath(os.path.join(account.pw_dir, ".codex")):
            raise ValueError("agent_cachyos manages Codex in ~/.codex; a custom CODEX_HOME is not supported. "
                             "Use --no-agent-tool codex to leave that installation unmanaged.")
    if requires_sudo and _no_new_privs():
        raise ValueError(
            "This session has NoNewPrivs=1, so sudo cannot run the required Pacman upgrade. "
            "Open Konsole from KDE outside T3 Code and rerun the same command as the desktop user, without sudo."
        )
    if config.install_node_versions:
        from common.cachyos_development import nvm_script

        nvm_script(Path(account.pw_dir))
    if config.update_nvm_npm:
        from common.cachyos_development import nvm_npm_runtime

        nvm_npm_runtime(Path(account.pw_dir), config.update_nvm_npm)
    if config.install_sunshine:
        from common.cachyos_sunshine import preflight as preflight_sunshine

        preflight_sunshine(config)
    if config.web_interfaces or config.t3code_desktop:
        from lib.remote_utils import run

        result = run(["systemctl", "--user", "show-environment"],
                     capture_output=True, check=False)
        if result.returncode:
            raise ValueError("T3 Code requires an active systemd user session; log into KDE first")
        from common.cachyos_t3 import preflight

        preflight(config)
    resolve_ssh_policy(config, target_is_cachyos=target_is_cachyos)
    validate_cachyos_config(config)
    saved_setup_record(config)
    from common.cachyos_ssh import preflight as preflight_ssh

    preflight_ssh(config)
    from common.cachyos_firewall import firewall_requested, preflight_firewall

    if firewall_requested(config):
        preflight_firewall(config)
    from lib.cachyos_ssh_policy import check_ssh_source

    check_ssh_source(config)
    from common.cachyos_software import preflight_software

    preflight_software(config)


def run_cachyos_command(args: argparse.Namespace) -> int:
    try:
        config = cachyos_config_from_args(args)
        # Keep target mutations inside the target-side setup boundary. This
        # profile needs neither SSH staging nor controller credential copying.
        from remote_setup import run_cachyos_setup

        return run_cachyos_setup(config)
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Error: {exc}")
        return 1


def bootstrap_cachyos(
    script_path: str, shell: str, requested_user: str | None, *,
    skip_system_packages: bool, install_qemu_guest_agent: bool,
) -> int:
    """Install the user launcher without Debian Python aliases or host policies."""
    from common.cachyos_steps import configure_cachyos_shell, install_missing_packages
    from lib.orchestrator_bootstrap import install_launcher, resolve_bootstrap_user

    try:
        username, home = resolve_bootstrap_user(requested_user)
        if os.geteuid() == 0 or pwd.getpwnam(username).pw_uid != os.geteuid():
            raise ValueError("Run the CachyOS installer as your desktop user, without sudo")
        if install_qemu_guest_agent:
            raise ValueError("CachyOS bootstrap does not support --qemu-guest-agent")
        if not skip_system_packages:
            install_missing_packages(["python", "git", "curl", "openssh", "rsync", "tar"])
        configure_cachyos_shell(home, shell)
        launcher = install_launcher(script_path, target_dir=os.path.join(home, ".local", "bin"))
        print(f"Installed CachyOS user launcher: {launcher}")
        return 0
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Error: {exc}")
        return 1
