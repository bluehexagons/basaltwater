#!/usr/bin/env python3
# PYTHON_ARGCOMPLETE_OK
"""
basaltwater - Unified entry point for infrastructure setup and management.

This script provides a unified interface to all basaltwater functionality,
combining setup and patch operations into a single command-line tool.

Usage:
    basaltw setup <system_type> <host> [options]
    basaltw patch <host> [options]
    basaltw --help

Run `basaltw setup --help` for the current system types and their descriptions.
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable
    import getpass
    import ipaddress
    import json
    import subprocess
    import time
    from typing import Optional, Tuple, cast
    from lib.types import Deployments, JSONDict, JSONList, NestedStrList, StrList
else:
    def cast(_typ, value):
        return value

_ARGCOMPLETE_UNSET = object()
argcomplete = _ARGCOMPLETE_UNSET
LAUNCHER_NAME = "basaltw"

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _direct_desktop_command(argv: list[str]) -> str | None:
    """Recognize frequent controller calls with no preceding root options."""
    match argv:
        case ["desktop", "--native", "map-point" | "input" | "screenshot", *_]:
            return argv[2]
        case ["desktop", "--native", "evidence", "records", "view", *_]:
            return "evidence"
        case ["desktop", "evidence", "records", "view", *_]:
            return "evidence"
    return None


# Keep completion and diagnostics for unrecognized arguments on the full tree.
if __name__ == "__main__" and "_ARGCOMPLETE" not in os.environ and (direct := _direct_desktop_command(sys.argv[1:])):
    from lib.batch import track_command
    from lib.desktop_cli import add_desktop_subparser, run_desktop_command

    desktop_parser = argparse.ArgumentParser(prog=LAUNCHER_NAME)
    desktop_parser.set_defaults(workspace=None)
    add_desktop_subparser(desktop_parser.add_subparsers(dest="command"), direct_command=direct)
    desktop_args, extra = desktop_parser.parse_known_args()
    if not extra:
        sys.exit(track_command(desktop_args, lambda: run_desktop_command(desktop_args)))

_LAZY_IMPORTS: dict[str, tuple[str, str | None]] = {
    "getpass": ("getpass", None),
    "ipaddress": ("ipaddress", None),
    "json": ("json", None),
    "subprocess": ("subprocess", None),
    "time": ("time", None),
    "add_setup_arguments": ("lib.arg_parser", "add_setup_arguments"),
    "add_batch_subparser": ("lib.batch", "add_batch_subparser"),
    "run_batch_command": ("lib.batch", "run_batch_command"),
    "track_command": ("lib.batch", "track_command"),
    "add_agent_subparser": ("lib.agent_cli", "add_agent_subparser"),
    "run_agent_command": ("lib.agent_cli", "run_agent_command"),
    "add_gogs_subparser": ("lib.gogs_cli", "add_gogs_subparser"),
    "run_gogs_command": ("lib.gogs_cli", "run_gogs_command"),
    "add_homebox_subparser": ("lib.homebox_cli", "add_homebox_subparser"),
    "run_homebox_command": ("lib.homebox_cli", "run_homebox_command"),
    "add_headscale_parser": ("lib.headscale_cli", "add_headscale_parser"),
    "run_headscale_command": ("lib.headscale_cli", "run_headscale_command"),
    "resolve_cli_selection": ("lib.headscale_selection", "resolve_cli_selection"),
    "validate_final_selection": ("lib.headscale_selection", "validate_final_selection"),
    "add_headscale_admin_parser": ("lib.headscale_admin_cli", "add_headscale_admin_parser"),
    "run_headscale_admin_command": ("lib.headscale_admin_cli", "run_headscale_admin_command"),
    "add_headscale_client_parser": ("lib.headscale_client_cli", "add_headscale_client_parser"),
    "run_headscale_client_command": ("lib.headscale_client_cli", "run_headscale_client_command"),
    "add_headscale_management_parser": ("lib.headscale_management_cli", "add_headscale_management_parser"),
    "run_headscale_management_command": ("lib.headscale_management_cli", "run_headscale_management_command"),
    "add_headscale_dns_parser": ("lib.headscale_dns_cli", "add_headscale_dns_parser"),
    "run_headscale_dns_command": ("lib.headscale_dns_cli", "run_headscale_dns_command"),
    "add_headscale_maintenance_parser": ("lib.headscale_maintenance_cli", "add_headscale_maintenance_parser"),
    "run_headscale_maintenance_command": ("lib.headscale_maintenance_cli", "run_headscale_maintenance_command"),
    "ResourceBusyError": ("lib.concurrency", "ResourceBusyError"),
    "ResourceLockSafetyError": ("lib.concurrency", "ResourceLockSafetyError"),
    "require_no_pending_build_setup": ("lib.build_setup_state", "require_no_pending_build_setup"),
    "add_scrub_subparser": ("lib.scrub_cli", "add_scrub_subparser"),
    "run_scrub_command": ("lib.scrub_cli", "run_scrub_command"),
    "validate_homebox_settings": ("lib.homebox_config", "validate_homebox_settings"),
    "validate_kiosk_settings": ("lib.kiosk_config", "validate_kiosk_settings"),
    "add_kiosk_subparser": ("lib.kiosk_cli", "add_kiosk_subparser"),
    "run_kiosk_command": ("lib.kiosk_cli", "run_kiosk_command"),
    "load_all_setup_cache_records": ("lib.cache", "load_all_setup_cache_records"),
    "load_setup_command": ("lib.cache", "load_setup_command"),
    "merge_setup_configs": ("lib.cache", "merge_setup_configs"),
    "remove_setup_command": ("lib.cache", "remove_setup_command"),
    "save_setup_command": ("lib.cache", "save_setup_command"),
    "redacted_git_url": ("lib.command_display", "redacted_git_url"),
    "redacted_saved_args": ("lib.command_display", "redacted_saved_args"),
    "ChannelError": ("lib.channel_manager", "ChannelError"),
    "get_channel_info": ("lib.channel_manager", "get_channel_info"),
    "managed_repository_path": ("lib.channel_manager", "managed_repository_path"),
    "switch_channel": ("lib.channel_manager", "switch_channel"),
    "upgrade_channel": ("lib.channel_manager", "upgrade_channel"),
    "add_project_manifest_subparser": ("lib.manifest_init", "add_project_manifest_subparser"),
    "run_project_manifest_command": ("lib.manifest_init", "run_project_manifest_command"),
    "add_node_subparser": ("lib.node_toolchain", "add_node_subparser"),
    "run_node_command": ("lib.node_toolchain", "run_node_command"),
    "add_publishing_subparser": ("lib.publishing_cli", "add_publishing_subparser"),
    "run_publishing_command": ("lib.publishing_cli", "run_publishing_command"),
    "run_completion_setup": ("lib.completions", "run_completion_setup"),
    "run_cleanup": ("lib.config_cleanup", "run_cleanup"),
    "WEB_PANEL_DEFAULT_PORT_SENTINEL": ("lib.config", "WEB_PANEL_DEFAULT_PORT_SENTINEL"),
    "SetupConfig": ("lib.config", "SetupConfig"),
    "CREDENTIAL_SERVICES": ("lib.credentials", "CREDENTIAL_SERVICES"),
    "list_workspace_credentials": ("lib.credentials", "list_workspace_credentials"),
    "migrate_workspace_credential": ("lib.credentials", "migrate_workspace_credential"),
    "prepare_runtime_config": ("lib.credentials", "prepare_runtime_config"),
    "remove_workspace_credential": ("lib.credentials", "remove_workspace_credential"),
    "set_workspace_credential": ("lib.credentials", "set_workspace_credential"),
    "store_cli_credentials": ("lib.credentials", "store_cli_credentials"),
    "add_firmware_subparser": ("lib.firmware_cli", "add_firmware_subparser"),
    "run_firmware_command": ("lib.firmware_cli", "run_firmware_command"),
    "add_maintenance_subparser": ("lib.github_maintenance", "add_maintenance_subparser"),
    "run_maintenance_command": ("lib.github_maintenance", "run_maintenance_command"),
    "print_name_and_tags": ("lib.display", "print_name_and_tags"),
    "print_service_access_summary": ("lib.display", "print_service_access_summary"),
    "print_setup_summary": ("lib.display", "print_setup_summary"),
    "run_interactive_shell": ("lib.interactive_shell", "run_interactive_shell"),
    "validate_notification_args": ("lib.notifications", "validate_notification_args"),
    "add_notify_subparser": ("lib.notification_cli", "add_notify_subparser"),
    "run_notify_command": ("lib.notification_cli", "run_notify_command"),
    "run_orchestrator_bootstrap": ("lib.orchestrator_bootstrap", "run_orchestrator_bootstrap"),
    "format_system_type_help": ("lib.plugin_registry", "format_system_type_help"),
    "add_network_subparser": ("lib.network_cli", "add_network_subparser"),
    "run_network_command": ("lib.network_cli", "run_network_command"),
    "add_local_subparser": ("lib.local_cli", "add_local_subparser"),
    "run_local_command": ("lib.local_cli", "run_local_command"),
    "add_desktop_subparser": ("lib.desktop_cli", "add_desktop_subparser"),
    "run_desktop_command": ("lib.desktop_cli", "run_desktop_command"),
    "ProvisionError": ("lib.proxmox_guest", "ProvisionError"),
    "_build_guest_hostname": ("lib.proxmox_guest", "_build_guest_hostname"),
    "ensure_guest_ipv4_route": ("lib.proxmox_guest", "ensure_guest_ipv4_route"),
    "refresh_managed_guest_host_keys": ("lib.proxmox_guest", "refresh_managed_guest_host_keys"),
    "find_proxmox_host": ("lib.proxmox_hosts", "find_proxmox_host"),
    "LIFECYCLE_FIELD_FLAGS": ("lib.proxmox_lifecycle", "LIFECYCLE_FIELD_FLAGS"),
    "resolve_approval_panel_args": ("lib.privilege_setup", "resolve_approval_panel_args"),
    "add_proxmox_subparser": ("lib.proxmox_cli", "add_proxmox_subparser"),
    "run_proxmox_command": ("lib.proxmox_cli", "run_proxmox_command"),
    "add_vm_subparser": ("lib.vm_cli", "add_vm_subparser"),
    "run_vm_command": ("lib.vm_cli", "run_vm_command"),
    "SysadminArgumentParser": ("lib.sysadmin_cli", "SysadminArgumentParser"),
    "add_sysadmin_subparsers": ("lib.sysadmin_cli", "add_sysadmin_subparsers"),
    "run_sysadmin_command": ("lib.sysadmin_cli", "run_sysadmin_command"),
    "run_local_python_setup": ("lib.python_setup", "run_local_python_setup"),
    "run_recall_command": ("lib.recall", "run_recall_command"),
    "run_reconstruct_command": ("lib.reconstruct", "run_reconstruct_command"),
    "confirm_unsupported_environment": ("lib.remote_utils", "confirm_unsupported_environment"),
    "REMOTE_SCRIPT_PATH": ("lib.setup_common", "REMOTE_SCRIPT_PATH"),
    "_apply_hosted_proxmox_defaults": ("lib.setup_common", "_apply_hosted_proxmox_defaults"),
    "_normalize_provisioned_target": ("lib.setup_common", "_normalize_provisioned_target"),
    "adopt_verified_network_host": ("lib.setup_common", "adopt_verified_network_host"),
    "get_last_remote_access_details": ("lib.setup_common", "get_last_remote_access_details"),
    "register_proxmox_setup_host": ("lib.setup_common", "register_proxmox_setup_host"),
    "remove_replaced_setup_cache": ("lib.setup_common", "remove_replaced_setup_cache"),
    "run_remote_setup": ("lib.setup_common", "run_remote_setup"),
    "restart_after_setup": ("lib.setup_reboot", "restart_after_setup"),
    "shutdown_after_setup": ("lib.setup_reboot", "shutdown_after_setup"),
    "workspace_pinned_ssh": ("lib.ssh_utils", "workspace_pinned_ssh"),
    "StateReadError": ("lib.state_read", "StateReadError"),
    "validate_configured_storage_specs": ("lib.storage_routines", "validate_configured_storage_specs"),
    "prompt_for_missing_passwords": ("lib.interactive_setup", "prompt_for_missing_passwords"),
    "prompt_for_web_panel_password": ("lib.interactive_setup", "prompt_for_web_panel_password"),
    "prompt_for_webhook_targets": ("lib.interactive_setup", "prompt_for_webhook_targets"),
    "run_interactive_setup": ("lib.interactive_setup", "run_interactive_setup"),
    "get_current_username": ("lib.system_utils", "get_current_username"),
    "validate_host": ("lib.validators", "validate_host"),
    "validate_username": ("lib.validators", "validate_username"),
    "validate_apt_packages": ("lib.validation", "validate_apt_packages"),
    "validate_agent_repositories": ("lib.validation", "validate_agent_repositories"),
    "validate_antistatic_settings": ("lib.validation", "validate_antistatic_settings"),
    "validate_deploy_specs": ("lib.validation", "validate_deploy_specs"),
    "validate_gogs_settings": ("lib.validation", "validate_gogs_settings"),
    "validate_hosted_flags": ("lib.validation", "validate_hosted_flags"),
    "validate_network_setup_settings": ("lib.validation", "validate_network_setup_settings"),
    "validate_rdp_settings": ("lib.validation", "validate_rdp_settings"),
    "validate_samba_settings": ("lib.validation", "validate_samba_settings"),
    "validate_samba_share_credentials": ("lib.validation", "validate_samba_share_credentials"),
    "validate_samba_share_name": ("lib.validation", "validate_samba_share_name"),
    "validate_samba_share_specs": ("lib.validation", "validate_samba_share_specs"),
    "validate_smb_mount_specs": ("lib.validation", "validate_smb_mount_specs"),
    "validate_scrub_specs": ("lib.validation", "validate_scrub_specs"),
    "validate_web_interface_settings": ("lib.validation", "validate_web_interface_settings"),
    "validate_ssl_email": ("lib.validation", "validate_ssl_email"),
    "validate_timezone_name": ("lib.validation", "validate_timezone_name"),
    "validate_workspace_dir": ("lib.validation", "validate_workspace_dir"),
    "get_workspace_dir": ("lib.workspace", "get_workspace_dir"),
    "set_workspace_dir": ("lib.workspace", "set_workspace_dir"),
}


def __getattr__(name: str):
    target = _LAZY_IMPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    from importlib import import_module

    module = import_module(module_name)
    value = module if attr_name is None else getattr(module, attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_IMPORTS))


def _ensure_imports(*names: str) -> None:
    """Populate requested lazy imports without overwriting active monkeypatches."""
    namespace = globals()
    for name in names:
        if name not in namespace:
            __getattr__(name)


def _resolve_attr(name: str):
    namespace = globals()
    if name in namespace:
        return namespace[name]
    return __getattr__(name)


def _get_argcomplete():
    global argcomplete
    if argcomplete is not _ARGCOMPLETE_UNSET:
        return argcomplete
    if "_ARGCOMPLETE" not in os.environ:
        return None
    try:
        import argcomplete as module
    except ImportError:
        argcomplete = None
        return None
    argcomplete = module
    return module


def _build_basaltwater_epilog() -> str:
    _ensure_imports("format_system_type_help")
    return f"""Available Commands:
    setup <type> <host> [args]   Run initial setup for a system type
    patch <host> [args]          Patch/update an existing system
    shares <host> [args]         Reconcile Samba shares without full setup
    scrub <action> <host>       Inspect, verify, repair, restore, or accept individual files
    list [pattern]              List saved configurations
    info [pattern]              Show saved configuration details
    cmd [pattern]               Show reconstructed setup commands
    rm <pattern>                Remove saved configurations
    cleanup [host] [options]   Remove obsolete local configuration state
    deploy <pattern>            Redeploy saved configurations
    recall <host> [username]    Fetch or reconstruct a remote setup command
    reconstruct                 Analyze this host and emit a setup summary
    completions                 Install shell completion for basaltw
    python-tools                Install local Python aliases, uv, and completion
    bootstrap                   Install packages, launcher, and completions (alias: self-setup)
    channel [CHANNEL]           Show or switch the installed source channel
    upgrade                     Upgrade the installed source on its selected channel
    refresh                     Upgrade basaltwater and repeat this machine's last successful setup
    agent doctor|update|auth   Check, update, or rotate agent credentials
    maintenance github ...      Audit/prune GitHub releases, artifacts, and caches
    network [subcommand]        Manage generic network inventory profiles
    local [subcommand]          Maintain this local Debian system
    notify [subcommand]         Manage local notifications, delivery and trust
    firmware audit|update       Audit or deliberately update local firmware
    kiosk status|doctor|start|stop|restart Inspect or control the local Proxmox kiosk
    proxmox [subcommand]        Manage Proxmox hosts and containers (interactive shell with no args)
    vm [subcommand]             Manage guests through a provider-neutral command surface
    shell                       Interactive REPL for managing saved configurations
    credentials                 Manage workspace credentials
    manifest init|check|ci      Prepare project builds, run local CI and check release mappings
    node status|env|exec|install Select a project-specific Node runtime
    publish status|prepare|upload Manage VM publishing and reviewed release writing
    headscale add|list|show|rename|remove|onboarding Manage saved Headscale references
    headscale-admin ...          Root local native Headscale administration
    headscale-client ...         Root local native client enrollment and recovery
    headscale-manage ...         Explicit SSH management and tagged enrollment
    headscale-dns ...            Root local DNS publication and recovery
    headscale-maintenance ...    Root local backup, restore and upgrade

Sysadmin Shortcuts:
    mount <host:path> <local>   Mount a remote directory via sshfs
    umount <local|host>         Unmount an sshfs mount
    health <host>               Show uptime, disk, memory, failed units, pending upgrades
    ssh <host> [options] [-- cmd] Open SSH session using saved config
    push <local> <host:path>    Rsync a local path to a remote host
    pull <host:path> [local]    Rsync a remote path to local
    key push <host>             Install local public key on a remote host
    df <host> [<host2> ...]     Multi-host disk usage table (>85% highlighted)
    fan <host> [..] -- <cmd>    Run a command on multiple hosts in parallel
    svc <host> <unit> [action]  Manage a systemd service (status/restart/start/stop/…)
    logs <host> <unit>          Show or follow journalctl output for a service
    upgrade <host> [<host2>…]   Run apt upgrade in parallel; report reboot-required
    rolling-update <target>…    Update Debian and Proxmox targets one at a time
    reachable [hosts|pattern]   Check which saved hosts are reachable via SSH
    user rename <host> <new>    Rename the configured remote target user
    ssh-key enroll <host>       Enroll and verify a workspace SSH host key

System Types for setup:
{format_system_type_help()}

Examples:
  basaltw setup server_web 192.168.1.100 admin --ssl
  basaltw patch 192.168.1.100 --deploy api.example.com https://github.com/user/api.git
  basaltw shares 192.168.1.100 --share write media /srv/media alice,bob
  basaltw list prod
  basaltw deploy prod --yes
  basaltw recall example.com admin
  basaltw completions --shell zsh
  sudo basaltw self-setup --user admin [--qemu-guest-agent]
  basaltw list prod    # after self-setup, the launcher is on PATH
 """


def _current_command_name() -> str:
    return LAUNCHER_NAME


def _is_local_host(host: str) -> bool:
    """Return whether a command targets this orchestration host."""

    return host in {"localhost", "127.0.0.1", "::1"}


def _managed_repository() -> str:
    _ensure_imports("managed_repository_path")
    return managed_repository_path(__file__)


def run_channel_command(args: argparse.Namespace) -> int:
    """Show or switch the channel selected for the installed worktree."""
    _ensure_imports("ChannelError", "get_channel_info", "switch_channel")

    try:
        repository = _managed_repository()
        if args.channel_name is None:
            info = get_channel_info(repository)
            if info.get("managed"):
                print(f"Channel: {info['channel']}")
            else:
                print("Channel: unmanaged checkout")
            print(f"Commit: {str(info['commit'])[:12]}")
            if info.get("branch"):
                print(f"Branch: {info['branch']}")
            if info.get("version"):
                print(f"Version: {info['version']}")
            if info.get("dirty") is True:
                print("Source state: dirty when deployed")
            return 0

        info = switch_channel(repository, args.channel_name)
        print(f"Switched to channel {info['channel']} at {str(info['commit'])[:12]}")
        return 0
    except (ChannelError, ValueError, OSError) as exc:
        print(f"Error: {exc}")
        return 1


def run_tool_upgrade_command(args: argparse.Namespace | None = None) -> int:
    """Upgrade the installed source to the latest commit on its channel."""

    del args
    _ensure_imports("ChannelError", "upgrade_channel")
    try:
        info = upgrade_channel(_managed_repository())
        if info.get("updated"):
            print(f"Upgraded {info['channel']} to {str(info['commit'])[:12]}")
        else:
            print(f"basaltw is already up to date on {info['channel']} ({str(info['commit'])[:12]})")
        return 0
    except (ChannelError, ValueError, OSError) as exc:
        print(f"Error: {exc}")
        return 1


_VALIDATION_FORMATTER = argparse.HelpFormatter(prog="", width=80)
_UNLOADED_SUBPARSER = object()
_SYSADMIN_PARSER_CLASS: type[argparse.ArgumentParser] | None = None


def _sysadmin_parser_class() -> type[argparse.ArgumentParser]:
    global _SYSADMIN_PARSER_CLASS
    if _SYSADMIN_PARSER_CLASS is None:
        base = _resolve_attr("SysadminArgumentParser")

        class _SysadminCommandParser(_CommandArgumentParser, base):  # type: ignore[valid-type, misc]
            """Combine inherited-workspace handling with sysadmin remote argv splitting."""

        _SYSADMIN_PARSER_CLASS = _SysadminCommandParser
    return _SYSADMIN_PARSER_CLASS


class _FastArgumentParser(argparse.ArgumentParser):
    """Avoid instantiating a terminal-probing formatter on every add_argument check."""

    _checking_argument = False

    def add_argument(self, *args: str, **kwargs) -> argparse.Action:
        self._checking_argument = True
        try:
            return super().add_argument(*args, **kwargs)
        finally:
            self._checking_argument = False

    def _get_formatter(self) -> argparse.HelpFormatter:
        if self._checking_argument and self.formatter_class._format_args is argparse.HelpFormatter._format_args:
            return _VALIDATION_FORMATTER
        return super()._get_formatter()


class _CommandArgumentParser(_FastArgumentParser):
    """Keep an inherited workspace unless this command explicitly replaces it."""

    def add_argument(self, *args: str, **kwargs) -> argparse.Action:
        if "--workspace" in args:
            # argparse copies subparser defaults over the parent namespace.
            # Omitted command-local options must leave the root value intact.
            kwargs["default"] = argparse.SUPPRESS
        return super().add_argument(*args, **kwargs)


class _LazySubParsersProxy:
    """Register deferred subparsers into the owning action's map without duplicating help entries."""

    def __init__(
        self,
        action: _LazySubParsersAction,
        parser_class: type[argparse.ArgumentParser],
    ) -> None:
        self._action = action
        self._parser_class = parser_class

    def register_parser(
        self,
        name: str,
        parser: argparse.ArgumentParser,
        *,
        aliases=(),
        deprecated: bool = False,
    ) -> argparse.ArgumentParser:
        mapping = self._action._name_parser_map
        dict.__setitem__(mapping, name, parser)
        for alias in aliases:
            dict.__setitem__(mapping, alias, parser)
        if deprecated:
            self._action._deprecated.add(name)
            self._action._deprecated.update(aliases)
        return parser

    def add_parser(self, name: str, *, deprecated: bool = False, **kwargs) -> argparse.ArgumentParser:
        if kwargs.get("prog") is None:
            kwargs["prog"] = f"{self._action._prog_prefix} {name}"
        aliases = kwargs.pop("aliases", ())
        kwargs.pop("help", None)
        parser = self._parser_class(**kwargs)
        return self.register_parser(name, parser, aliases=aliases, deprecated=deprecated)


class _LazyParserMap(dict):
    """Preserve all root command keys while materializing subparsers on first lookup."""

    def __init__(self, action: _LazySubParsersAction) -> None:
        super().__init__()
        self._action = action
        self._loaders: dict[str, str | Callable[[_LazySubParsersProxy], None]] = {}

    def _load(self, key: str) -> None:
        loader = self._loaders.get(key)
        if loader is None:
            return
        parser_class = (
            _sysadmin_parser_class()
            if loader == "add_sysadmin_subparsers"
            else self._action._parser_class
        )
        builder = _resolve_attr(loader) if isinstance(loader, str) else loader
        builder(_LazySubParsersProxy(self._action, parser_class))
        if dict.__getitem__(self, key) is _UNLOADED_SUBPARSER:
            raise RuntimeError(f"Lazy subparser loader did not register command {key!r}")
        for name in [name for name, registered in self._loaders.items() if registered == loader]:
            if dict.__getitem__(self, name) is not _UNLOADED_SUBPARSER:
                del self._loaders[name]

    def _load_all(self) -> None:
        while self._loaders:
            self._load(next(iter(self._loaders)))

    def __getitem__(self, key: str):
        value = super().__getitem__(key)
        if value is _UNLOADED_SUBPARSER:
            self._load(key)
            value = super().__getitem__(key)
        return value

    def get(self, key: str, default=None):
        if key in self:
            return self[key]
        return default

    def values(self):
        self._load_all()
        return super().values()

    def items(self):
        self._load_all()
        return super().items()

    def copy(self):
        self._load_all()
        return dict(self)

    def __eq__(self, other: object) -> bool:
        self._load_all()
        return super().__eq__(other)

    def __repr__(self) -> str:
        self._load_all()
        return super().__repr__()


class _LazySubParsersAction(argparse._SubParsersAction):
    """Defer subparser tree construction until a specific command is inspected or parsed."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._name_parser_map = _LazyParserMap(self)
        self.choices = self._name_parser_map

    def add_parser(self, name: str, *, deprecated: bool = False, _loader=None, **kwargs):
        if _loader is None:
            return super().add_parser(name, deprecated=deprecated, **kwargs)
        aliases = kwargs.pop("aliases", ())
        mapping = self._name_parser_map
        if name in mapping:
            raise argparse.ArgumentError(self, f"conflicting subparser: {name}")
        for alias in aliases:
            if alias in mapping:
                raise argparse.ArgumentError(self, f"conflicting subparser alias: {alias}")
        if "help" in kwargs:
            self._choices_actions.append(self._ChoicesPseudoAction(name, aliases, kwargs.pop("help")))
        dict.__setitem__(mapping, name, _UNLOADED_SUBPARSER)
        mapping._loaders[name] = _loader
        for alias in aliases:
            dict.__setitem__(mapping, alias, _UNLOADED_SUBPARSER)
            mapping._loaders[alias] = _loader
        if deprecated:
            self._deprecated.add(name)
            self._deprecated.update(aliases)
        return None


class _RootArgumentParser(_FastArgumentParser):
    def format_help(self) -> str:
        if self.epilog is None:
            self.epilog = _build_basaltwater_epilog()
        return super().format_help()


class _VersionAction(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None) -> None:
        from lib.installation_info import installation_version

        print(f"{parser.prog} {installation_version(os.path.dirname(os.path.abspath(__file__)))}")
        parser.exit()


def _complete_tailscale_server(prefix: str, parsed_args: argparse.Namespace, **kwargs):
    from lib.headscale_cli import _complete_server_names

    return _complete_server_names(prefix, parsed_args, **kwargs)


def _attach_tailscale_completer(command_parser: argparse.ArgumentParser) -> None:
    for action in command_parser._actions:
        if action.dest == "tailscale_server":
            action.completer = _complete_tailscale_server  # type: ignore[attr-defined]


def _populate_setup_parser(setup_parser: argparse.ArgumentParser) -> None:
    _resolve_attr("add_setup_arguments")(setup_parser, allow_steps=True, include_system_type=True)
    setup_parser.add_argument(
        "--ssh-key", dest="ssh_key", default=argparse.SUPPRESS,
        help="Controller SSH private key path (alias for --key)",
    )
    setup_parser.add_argument(
        "--restart-if-needed",
        action="store_true",
        help="After successful setup, restart the target if a reboot is required",
    )
    setup_parser.add_argument(
        "--wait-for-restart",
        action="store_true",
        help=(
            "With --restart-if-needed, wait for a remote target to boot again "
            "and run health checks"
        ),
    )
    setup_parser.add_argument(
        "--shutdown",
        action="store_true",
        help=(
            "After successful setup, gracefully shut down a provisioned Proxmox "
            "VM; takes precedence over restart options"
        ),
    )
    setup_parser.add_argument(
        "--verify-provider",
        action="store_true",
        help=(
            "Verify a cached provisioned guest against Proxmox and reconcile "
            "supported provider-side settings"
        ),
    )
    build_recovery = setup_parser.add_mutually_exclusive_group()
    build_recovery.add_argument(
        "--resume-build-bootstrap", action="store_true",
        help="Continue a retained --build-on setup that stopped before target enrollment and delivery",
    )
    build_recovery.add_argument(
        "--retry-build-setup", action="store_true",
        help=("Resume a retained --build-on build, download, verification, or stage, or retry after a verified terminal failure or "
              "unadmitted submission before activation"),
    )
    _attach_tailscale_completer(setup_parser)


def _populate_patch_parser(patch_parser: argparse.ArgumentParser) -> None:
    patch_parser.add_argument(
        "host",
        help="IP address or hostname of the remote host"
    )
    patch_parser.add_argument(
        "username",
        nargs="?",
        default=None,
        help="Username (defaults to current user)"
    )
    _resolve_attr("add_setup_arguments")(patch_parser, allow_steps=True, include_host=False)
    patch_parser.add_argument(
        "--notification-panel-ca-sha256", nargs=2, metavar=("PANEL_HOST", "HASH"),
        help="Pin the independently verified CA file hash for one saved panel without replacing other targets.",
    )
    _attach_tailscale_completer(patch_parser)


def _add_migrate_parser(subparsers) -> None:
    migration_parser = subparsers.add_parser("migrate", help="One-time migration from recent infra-tools installations")
    migration_parser.add_argument("--system", action="store_true", help="Migrate this host's system installation")
    migration_parser.add_argument("--installation", help="Explicit recent source directory when installed at a custom path")
    migration_action = migration_parser.add_mutually_exclusive_group()
    migration_action.add_argument("--apply", action="store_true", help="Apply the cutover; default is preview")
    migration_action.add_argument("--recover", action="store_true", help="Recover an interrupted migration")


def _add_shares_parser(subparsers) -> None:
    shares_parser = subparsers.add_parser(
        "shares",
        help="Quickly reconcile Samba shares on an existing system",
    )
    shares_parser.add_argument("host", help="Host with a saved setup configuration")
    shares_parser.add_argument("username", nargs="?", default=None)
    shares_parser.add_argument("-k", "--key", dest="ssh_key", help="SSH private key path")
    shares_parser.add_argument(
        "--share",
        dest="samba_shares",
        action="append",
        nargs=4,
        metavar=("ACCESS_TYPE", "SHARE_NAME", "PATH", "USERS"),
        help=(
            "Add or replace a share; USERS may be usernames or username:password "
            "pairs. Prefer saved workspace credentials; inline passwords may "
            "appear in shell history and process arguments. Repeat as needed"
        ),
    )
    shares_parser.add_argument(
        "--remove-share",
        action="append",
        default=[],
        metavar="SHARE_NAME",
        help="Remove a managed share by name; repeat as needed",
    )
    shares_parser.add_argument(
        "--credential",
        dest="share_credentials",
        action="append",
        nargs=2,
        metavar=("USERNAME", "PASSWORD"),
        help=(
            "Save or update a share credential. Passing PASSWORD may expose it "
            "in shell history and process arguments; use basaltw credentials "
            "set USERNAME --service samba --destination HOST for hidden entry. Repeat as needed"
        ),
    )
    shares_parser.add_argument("--dry-run", action="store_true")
    shares_parser.add_argument(
        "--workspace",
        help="Workspace root for saved setups, credentials, known_hosts, and history",
    )


def _add_list_parser(subparsers) -> None:
    list_parser = subparsers.add_parser(
        "list",
        aliases=["ls"],
        help="List saved configurations",
    )
    list_parser.add_argument("pattern", nargs="?", default=None, help="Optional host, name, or tag filter")
    list_parser.add_argument(
        "--workspace",
        help="Workspace root for saved setups, credentials, known_hosts, and history"
    )
    list_parser.add_argument(
        "--json",
        action="store_true",
        help="Output results as a JSON array for scripting",
    )


def _add_info_parser(subparsers) -> None:
    info_parser = subparsers.add_parser(
        "info",
        help="Show saved configuration details",
    )
    info_parser.add_argument("pattern", nargs="?", default=None, help="Optional host, name, or tag filter")
    info_parser.add_argument(
        "--workspace",
        help="Workspace root for saved setups, credentials, known_hosts, and history"
    )
    info_parser.add_argument(
        "--compact",
        action="store_true",
        help="Show one-line summary per configuration instead of full details",
    )


def _add_cmd_parser(subparsers) -> None:
    cmd_parser = subparsers.add_parser(
        "cmd",
        aliases=["command"],
        help="Show reconstructed setup commands",
    )
    cmd_parser.add_argument("pattern", nargs="?", default=None, help="Optional host, name, or tag filter")
    cmd_parser.add_argument(
        "--workspace",
        help="Workspace root for saved setups, credentials, known_hosts, and history"
    )


def _add_rm_parser(subparsers) -> None:
    remove_parser = subparsers.add_parser(
        "rm",
        aliases=["remove"],
        help="Remove saved configurations",
    )
    remove_parser.add_argument("pattern", help="Host, name, or tag filter to remove")
    remove_parser.add_argument("-y", "--yes", action="store_true", help="Remove without prompting")
    remove_parser.add_argument(
        "--workspace",
        help="Workspace root for saved setups, credentials, known_hosts, and history"
    )


def _add_cleanup_parser(subparsers) -> None:
    cleanup_parser = subparsers.add_parser(
        "cleanup",
        help="Remove obsolete local setup and Proxmox configuration state",
    )
    cleanup_parser.add_argument(
        "host",
        nargs="?",
        help=(
            "Optional setup or Proxmox host to target; with no host, inspect all "
            "selected local state"
        ),
    )
    cleanup_parser.add_argument(
        "--setup-cache",
        action="store_true",
        help="Inspect obsolete setup-cache files",
    )
    cleanup_parser.add_argument(
        "--proxmox-registry",
        action="store_true",
        help="Inspect invalid Proxmox host records",
    )
    cleanup_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show findings without changing files",
    )
    cleanup_parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Apply cleanup without prompting",
    )
    cleanup_parser.add_argument(
        "--workspace",
        default=argparse.SUPPRESS,
        help="Workspace root for saved setups, credentials, known_hosts, and history",
    )


def _add_deploy_parser(subparsers) -> None:
    deploy_parser = subparsers.add_parser(
        "deploy",
        help="Redeploy saved configurations",
    )
    add_deploy_command_arguments(deploy_parser, include_workspace=True)


def _add_recall_parser(subparsers) -> None:
    recall_parser = subparsers.add_parser(
        "recall",
        help="Fetch or reconstruct a remote setup command",
    )
    recall_parser.add_argument("host", help="IP address or hostname of the remote host")
    recall_parser.add_argument(
        "username",
        nargs="?",
        default=None,
        help="Username (defaults to current user)",
    )
    recall_parser.add_argument("-k", "--key", dest="ssh_key", help="SSH private key path")


def _add_reconstruct_parser(subparsers) -> None:
    reconstruct_parser = subparsers.add_parser(
        "reconstruct",
        help="Analyze this host and emit a reconstructed setup summary",
    )
    reconstruct_parser.add_argument(
        "--compact",
        "-c",
        action="store_true",
        help="Output compact JSON (default: pretty-printed)",
    )


def _add_completions_parser(subparsers) -> None:
    completions_parser = subparsers.add_parser(
        "completions",
        help="Install shell completion for basaltw",
    )
    completions_parser.add_argument(
        "--shell",
        choices=["bash", "zsh", "fish", "tcsh", "auto"],
        default="auto",
        help="Shell type (default: auto-detect)",
    )
    completions_parser.add_argument(
        "--global",
        dest="global_install",
        action="store_true",
        help="Install completions system-wide (requires sudo/root)",
    )
    completions_parser.add_argument(
        "--user",
        action="store_true",
        help="Install completions for current user only (default)",
    )


def _add_python_tools_parser(subparsers) -> None:
    python_tools_parser = subparsers.add_parser(
        "python-tools",
        aliases=["admin-python"],
        help="Install local Python aliases, uv, and completion",
    )
    python_tools_parser.add_argument(
        "--shell",
        choices=["bash", "zsh", "fish", "tcsh"],
        default="bash",
        help="Shell to configure for completion (default: bash)",
    )
    python_tools_parser.add_argument(
        "--script-path",
        dest="script_path",
        default=None,
        help="Absolute path to basaltwater.py (used to install the user launcher)",
    )


def _add_bootstrap_parser(subparsers) -> None:
    bootstrap_parser = subparsers.add_parser(
        "bootstrap",
        aliases=["self-setup"],
        help="Install local packages, launcher, and completions for basaltw",
    )
    bootstrap_parser.add_argument(
        "--shell",
        choices=["bash", "zsh", "fish", "tcsh"],
        default="bash",
        help="Shell to configure for completion (default: bash)",
    )
    bootstrap_parser.add_argument(
        "--user",
        dest="bootstrap_user",
        help="Local user to configure (defaults to SUDO_USER or current user)",
    )
    bootstrap_parser.add_argument(
        "--skip-system-packages",
        action="store_true",
        help="Skip local system-package installation and only configure basaltw for the target user",
    )
    bootstrap_parser.add_argument(
        "--qemu-guest-agent",
        action="store_true",
        help="Install, start, and enable Proxmox's qemu-guest-agent (requires root)",
    )


def _add_channel_parser(subparsers) -> None:
    channel_parser = subparsers.add_parser(
        "channel",
        help="Show or switch the installed source channel",
        description=(
            "Select the Git source used by the installed launcher. Channels are "
            "stable, dev, v<version>, branch-<branch>, or commit-<hash>."
        ),
    )
    channel_parser.add_argument(
        "channel_name",
        nargs="?",
        help="Channel to select; omit to show the current channel",
    )


def _add_refresh_parser(subparsers, setup_parser: argparse.ArgumentParser) -> None:
    refresh_parser = subparsers.add_parser(
        "refresh", help="Upgrade basaltwater and repeat the last successful local Debian or CachyOS setup",
        allow_abbrev=False,
    )
    refresh_parser.add_argument(
        "--dry-run", action="store_true", help="Show the saved setup without upgrading or applying it",
    )
    from lib.cachyos_refresh import add_refresh_arguments

    add_refresh_arguments(refresh_parser, setup_parser)


def _add_credentials_parser(subparsers) -> None:
    credential_services = _resolve_attr("CREDENTIAL_SERVICES")
    credentials_parser = subparsers.add_parser(
        "credentials",
        help="Manage workspace credentials",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    credentials_parser.add_argument(
        "--workspace",
        help="Workspace root for saved setups, credentials, known_hosts, and history"
    )
    credentials_subparsers = credentials_parser.add_subparsers(dest="credentials_command", help="Credential commands")

    credentials_set_parser = credentials_subparsers.add_parser("set", help="Save or replace a credential")
    credentials_set_parser.add_argument("username", help="Credential username")
    credentials_set_parser.add_argument(
        "password",
        nargs="?",
        help="Credential password (omit to enter it without exposing it in shell history or process arguments)",
    )

    credentials_subparsers.add_parser("list", help="List saved credential scopes and usernames")

    credentials_remove_parser = credentials_subparsers.add_parser("remove", help="Remove a saved credential")
    credentials_remove_parser.add_argument("username", help="Credential username to remove")
    credentials_migrate_parser = credentials_subparsers.add_parser(
        "migrate", help="Copy a legacy credential to one verified service and destination"
    )
    credentials_migrate_parser.add_argument("username", help="Legacy credential username")
    for credential_parser in (credentials_set_parser, credentials_remove_parser, credentials_migrate_parser):
        migrating = credential_parser is credentials_migrate_parser
        credential_parser.add_argument(
            "--service", choices=credential_services if migrating else (*credential_services, "legacy"),
            default="legacy", required=migrating, help="Credential service (legacy means unbound)",
        )
        credential_parser.add_argument(
            "--destination", required=migrating,
            help="HTTPS origin for Git, //HOST/SHARE for SMB, or setup target for other services",
        )


def _add_shell_parser(subparsers) -> None:
    shell_parser = subparsers.add_parser(
        "shell",
        help="Start the interactive basaltw REPL",
    )
    shell_parser.add_argument(
        "--workspace",
        help="Workspace root for saved setups, credentials, known_hosts, and history",
    )


def create_basaltwater_parser(*, _command: str | None = None) -> Tuple[argparse.ArgumentParser, argparse.ArgumentParser, argparse.ArgumentParser]:
    """Create the main argument parser for basaltwater."""
    parser = _RootArgumentParser(
        prog=LAUNCHER_NAME,
        description="Basaltwater — infrastructure management, from one machine to your whole network",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_build_basaltwater_epilog() if _command is None else None,
    )
    parser.add_argument(
        "--workspace",
        help="Workspace root for saved setups, credentials, known_hosts, and history"
    )
    parser.add_argument(
        "--version",
        action=_VersionAction, nargs=0, dest=argparse.SUPPRESS,
        default=argparse.SUPPRESS, help="show program's version number and exit",
    )

    setup_parser = _CommandArgumentParser(
        prog=f"{LAUNCHER_NAME} setup",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Run 'basaltw setup --help' for full options",
    )
    patch_parser = _CommandArgumentParser(
        prog=f"{LAUNCHER_NAME} patch",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Run 'basaltw patch --help' for full options",
    )
    setup_populated = False
    patch_populated = False

    def _ensure_setup_parser() -> None:
        nonlocal setup_populated
        if not setup_populated:
            _populate_setup_parser(setup_parser)
            setup_populated = True

    def _load_setup(proxy: _LazySubParsersProxy) -> None:
        _ensure_setup_parser()
        proxy.register_parser("setup", setup_parser)

    def _load_patch(proxy: _LazySubParsersProxy) -> None:
        nonlocal patch_populated
        if not patch_populated:
            _populate_patch_parser(patch_parser)
            patch_populated = True
        proxy.register_parser("patch", patch_parser)

    def _load_refresh(proxy: _LazySubParsersProxy) -> None:
        _ensure_setup_parser()
        _add_refresh_parser(proxy, setup_parser)

    if _command is None or _command in {"setup", "refresh"}:
        _ensure_setup_parser()
    if _command is None or _command == "patch":
        _populate_patch_parser(patch_parser)
        patch_populated = True

    subparsers = parser.add_subparsers(
        dest="command", help="Available commands",
        parser_class=_CommandArgumentParser, action=_LazySubParsersAction,
    )
    subparsers.add_parser("migrate", help="One-time migration from recent infra-tools installations", _loader=_add_migrate_parser)
    subparsers.add_parser("setup", help="Run initial setup for a system type", _loader=_load_setup)
    subparsers.add_parser("patch", help="Patch/update an existing system", _loader=_load_patch)
    subparsers.add_parser("shares", help="Quickly reconcile Samba shares on an existing system", _loader=_add_shares_parser)
    subparsers.add_parser("list", aliases=["ls"], help="List saved configurations", _loader=_add_list_parser)
    subparsers.add_parser("info", help="Show saved configuration details", _loader=_add_info_parser)
    subparsers.add_parser("cmd", aliases=["command"], help="Show reconstructed setup commands", _loader=_add_cmd_parser)
    subparsers.add_parser("rm", aliases=["remove"], help="Remove saved configurations", _loader=_add_rm_parser)
    subparsers.add_parser("cleanup", help="Remove obsolete local setup and Proxmox configuration state", _loader=_add_cleanup_parser)
    subparsers.add_parser("deploy", help="Redeploy saved configurations", _loader=_add_deploy_parser)
    subparsers.add_parser("recall", help="Fetch or reconstruct a remote setup command", _loader=_add_recall_parser)
    subparsers.add_parser("reconstruct", help="Analyze this host and emit a reconstructed setup summary", _loader=_add_reconstruct_parser)
    subparsers.add_parser("completions", help="Install shell completion for basaltw", _loader=_add_completions_parser)
    subparsers.add_parser("python-tools", aliases=["admin-python"], help="Install local Python aliases, uv, and completion", _loader=_add_python_tools_parser)
    subparsers.add_parser("bootstrap", aliases=["self-setup"], help="Install local packages, launcher, and completions for basaltw", _loader=_add_bootstrap_parser)
    subparsers.add_parser("channel", help="Show or switch the installed source channel", _loader=_add_channel_parser)
    subparsers.add_parser("refresh", help="Upgrade basaltwater and repeat the last successful local Debian or CachyOS setup", _loader=_load_refresh)
    subparsers.add_parser("credentials", help="Manage workspace credentials", _loader=_add_credentials_parser)
    subparsers.add_parser("network", help="Manage generic network inventory profiles", _loader="add_network_subparser")
    subparsers.add_parser("batch", help="Summarize a sequence of commands", _loader="add_batch_subparser")
    subparsers.add_parser("local", help="Maintain local Debian or inspect CachyOS desktop prerequisites", _loader="add_local_subparser")
    subparsers.add_parser("notify", help="Manage local notification delivery and trust", _loader="add_notify_subparser")
    subparsers.add_parser("desktop", help="Use the shared Debian desktop or opt in to native CachyOS automation", _loader="add_desktop_subparser")
    subparsers.add_parser("firmware", help="Audit and deliberately update local device firmware", _loader="add_firmware_subparser")
    subparsers.add_parser("proxmox", help="Manage Proxmox hosts and the guests running on them", _loader="add_proxmox_subparser")
    subparsers.add_parser("vm", help="Inspect and manage virtual machines through a provider-neutral API", _loader="add_vm_subparser")
    subparsers.add_parser("maintenance", help="Audit and prune GitHub releases, artifacts, and caches", _loader="add_maintenance_subparser")
    subparsers.add_parser("mount", help="Mount a remote directory via sshfs", _loader="add_sysadmin_subparsers")
    subparsers.add_parser("umount", help="Unmount an sshfs mount", _loader="add_sysadmin_subparsers")
    subparsers.add_parser("health", help="Show a health summary for a remote host", _loader="add_sysadmin_subparsers")
    subparsers.add_parser("ssh", help="Open an SSH session using saved config", _loader="add_sysadmin_subparsers")
    subparsers.add_parser("push", help="Push a local path to a remote host via rsync", _loader="add_sysadmin_subparsers")
    subparsers.add_parser("pull", help="Pull a remote path to local via rsync", _loader="add_sysadmin_subparsers")
    subparsers.add_parser("key", help="Manage SSH keys on remote hosts", _loader="add_sysadmin_subparsers")
    subparsers.add_parser("ssh-key", help="Enroll and inspect workspace SSH host keys", _loader="add_sysadmin_subparsers")
    subparsers.add_parser("df", help="Show disk usage across one or more remote hosts", _loader="add_sysadmin_subparsers")
    subparsers.add_parser("fan", help="Run a command on multiple hosts in parallel", _loader="add_sysadmin_subparsers")
    subparsers.add_parser("svc", help="Manage a systemd service on a remote host", _loader="add_sysadmin_subparsers")
    subparsers.add_parser("logs", help="Show or follow journalctl logs for a remote service", _loader="add_sysadmin_subparsers")
    subparsers.add_parser("upgrade", help="Upgrade basaltwater, or run apt upgrade on remote hosts", _loader="add_sysadmin_subparsers")
    subparsers.add_parser("rolling-update", help="Apply point updates to Debian and Proxmox targets one at a time", _loader="add_sysadmin_subparsers")
    subparsers.add_parser("reachable", help="Check which saved hosts are reachable via SSH", _loader="add_sysadmin_subparsers")
    subparsers.add_parser("user", help="Manage the configured login account on a remote host", _loader="add_sysadmin_subparsers")
    subparsers.add_parser("agent", help="Inspect local agentic coding tools", _loader="add_agent_subparser")
    subparsers.add_parser("gogs", help="Inspect Gogs or configure a local GitHub/Gogs repository", _loader="add_gogs_subparser")
    subparsers.add_parser("homebox", help="Inspect, back up, or restore managed HomeBox", _loader="add_homebox_subparser")
    subparsers.add_parser("kiosk", help="Inspect or control this host's console kiosk", _loader="add_kiosk_subparser")
    subparsers.add_parser("scrub", help="Inspect and remediate persistent file integrity findings", _loader="add_scrub_subparser")
    subparsers.add_parser("manifest", help="Prepare a project, run local CI and check publishing mappings", _loader="add_project_manifest_subparser")
    subparsers.add_parser("node", help="Select and run project-specific Node runtimes", _loader="add_node_subparser")
    subparsers.add_parser("publish", help="Manage VM game uploads and reviewed release writing", _loader="add_publishing_subparser")
    subparsers.add_parser("headscale", help="Manage saved Headscale server references", _loader="add_headscale_parser")
    subparsers.add_parser("headscale-admin", help="Root local Headscale recovery", _loader="add_headscale_admin_parser")
    subparsers.add_parser("headscale-client", help="Root local Headscale client lifecycle", _loader="add_headscale_client_parser")
    subparsers.add_parser("headscale-manage", help="Manage saved networks, machine enrollment and DNS hookup", _loader="add_headscale_management_parser")
    subparsers.add_parser("headscale-dns", help="Explicit root DNS publication/recovery", _loader="add_headscale_dns_parser")
    subparsers.add_parser("headscale-maintenance", help="Root local backup and recovery", _loader="add_headscale_maintenance_parser")
    subparsers.add_parser("shell", help="Start the interactive basaltw REPL", _loader=_add_shell_parser)

    return parser, setup_parser, patch_parser

def get_all_configs(pattern: Optional[str] = None) -> Deployments:
    _ensure_imports("load_all_setup_cache_records")
    configs = cast("Deployments", load_all_setup_cache_records(pattern=pattern))
    configs.sort(key=lambda item: item.get("host", ""))
    return configs


def _available_configs(pattern: Optional[str]) -> Optional[Deployments]:
    _ensure_imports("StateReadError")
    try:
        return get_all_configs(pattern)
    except StateReadError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return None


def _public_cache_record(record: JSONDict) -> JSONDict:
    """Expose only recognized metadata and scrubbed setup arguments in JSON."""
    _ensure_imports("SetupConfig", "redacted_saved_args")
    host = cast(str, record["host"])
    system_type = cast(str, record["system_type"])
    args = cast("JSONDict", record["args"])
    config = SetupConfig.from_dict(host, system_type, args)
    public: JSONDict = {
        key: record[key]
        for key in (
            "host", "system_type", "name", "tags",
            "last_start_time", "last_end_time", "last_success",
        )
        if key in record
    }
    public["args"] = redacted_saved_args(config.to_dict())
    return public


def reconstruct_command(config: SetupConfig) -> str:
    """Reconstruct the user-facing setup command from cached configuration."""
    from lib.command_display import redacted_setup_parts

    return " ".join(redacted_setup_parts(config.to_setup_command()))


def list_configurations(
    pattern: Optional[str] = None, *, json_output: bool = False
) -> int:
    from datetime import datetime

    configs = _available_configs(pattern)
    if configs is None:
        return 1
    if not configs:
        if json_output:
            print("[]")
            return 0
        if pattern:
            print(f"No configurations found matching '{pattern}'")
        else:
            print("No saved configurations found.")
        return 1

    if json_output:
        _ensure_imports("json")
        print(json.dumps([_public_cache_record(config) for config in configs], indent=2, default=str))
        return 0

    host_width = 30
    name_width = 20
    type_width = 20
    user_width = 15
    date_width = 20
    status_width = 10
    total_width = host_width + name_width + type_width + user_width + date_width + status_width

    print(
        f"{'HOST':<{host_width}} {'NAME':<{name_width}} {'TYPE':<{type_width}} "
        f"{'USER':<{user_width}} {'LAST RUN':<{date_width}} {'STATUS':<{status_width}}"
    )
    print("-" * total_width)

    for config in configs:
        host = config.get("host", "Unknown")
        name = config.get("name", "")
        system_type = config.get("system_type", "Unknown")
        args = cast("JSONDict", config.get("args", {}))
        username = args.get("username", "Unknown")

        last_start_time = config.get("last_start_time")
        last_end_time = config.get("last_end_time")
        last_success = config.get("last_success")

        if last_start_time and last_end_time:
            start_dt = datetime.fromtimestamp(last_start_time)
            end_dt = datetime.fromtimestamp(last_end_time)
            duration = end_dt - start_dt
            last_run_str = f"{start_dt.strftime('%m/%d %H:%M')} ({duration.total_seconds():.0f}s)"
        elif last_start_time:
            start_dt = datetime.fromtimestamp(last_start_time)
            last_run_str = f"{start_dt.strftime('%m/%d %H:%M')} (running)"
        else:
            last_run_str = "Never"

        if last_success is True:
            status_str = "PASS"
        elif last_success is False:
            status_str = "FAIL"
        else:
            status_str = "UNKNOWN"

        print(
            f"{host:<{host_width}} {name:<{name_width}} {system_type:<{type_width}} "
            f"{username:<{user_width}} {last_run_str:<{date_width}} {status_str:<{status_width}}"
        )

    return 0


def show_info(pattern: Optional[str] = None, *, compact: bool = False) -> int:
    from datetime import datetime

    configs = _available_configs(pattern)
    if configs is None:
        return 1
    if not configs:
        if pattern:
            print(f"No configurations found matching '{pattern}'")
        else:
            print("No saved configurations found.")
        return 1

    for config in configs:
        host = config.get("host", "Unknown")
        name = config.get("name")
        tags = cast("StrList", config.get("tags", []))
        system_type = config.get("system_type", "Unknown")
        args = cast("JSONDict", config.get("args", {}))
        username = args.get("username", "Unknown")

        if compact:
            label = f"{host}"
            if name:
                label += f"/{name}"
            status = "PASS" if config.get("last_success") is True else (
                "FAIL" if config.get("last_success") is False else "UNKNOWN"
            )
            print(f"{label}  {system_type}  {username}  {status}")
            continue

        print("=" * 60)
        print(f"Host: {host}")
        if name:
            print(f"Name: {name}")
        if tags:
            print(f"Tags: {', '.join(tags)}")
        print(f"Type: {system_type}")
        print(f"User: {username}")
        print("-" * 60)

        deploy_specs = cast("JSONList", args.get("deploy_specs", []))
        if deploy_specs:
            _ensure_imports("redacted_git_url")
            print("Deployments:")
            for spec in deploy_specs:
                if isinstance(spec, list):
                    try:
                        git_url = redacted_git_url(str(spec[1]))
                        print(f"  - {git_url} -> {spec[0]}")
                    except Exception:
                        print("  - [invalid deployment record]")
                else:
                    print("  - [invalid deployment record]")
        else:
            print("Deployments: None")

        features: StrList = []
        if args.get("enable_ssl"):
            features.append("SSL")
        if args.get("enable_cloudflare"):
            features.append("Cloudflare")
        if args.get("install_node"):
            features.append("Node")
        if args.get("install_go"):
            features.append("Go")
        if args.get("install_python"):
            features.append("Python")
        if args.get("install_data_analysis_tools"):
            features.append("Data analysis")
        if args.get("install_jupyterlab"):
            features.append("JupyterLab")
        if args.get("install_av_tools"):
            features.append("AV tools")
        if args.get("install_gl_tools"):
            features.append("OpenGL tools")
        if args.get("install_sunshine"):
            features.append("Sunshine")
        if args.get("install_moonlight"):
            features.append("Moonlight")
        if args.get("install_gaming"):
            features.append("CachyOS gaming bundle")
        if args.get("install_obs"):
            features.append("OBS Studio")
        if args.get("install_blender"):
            features.append("Blender")
        if args.get("install_kdenlive"):
            features.append("Kdenlive")
        if args.get("install_krita"):
            features.append("Krita")
        if args.get("install_inkscape"):
            features.append("Inkscape")
        if args.get("install_scribus"):
            features.append("Scribus")
        if args.get("install_audacity"):
            features.append("Audacity")
        if args.get("install_ardour"):
            features.append("Ardour")
        if args.get("install_lmms"):
            features.append("LMMS")
        if args.get("install_freecad"):
            features.append("FreeCAD")
        if args.get("install_kicad"):
            features.append("KiCad")
        if args.get("install_shotcut"):
            features.append("Shotcut")
        if args.get("install_gimp"):
            features.append("GIMP")
        if args.get("install_remmina"):
            features.append("Remmina")
        if args.get("install_sysadmin_tools"):
            features.append("Sysadmin tools")
        # Current records store a list. Older records used per-tool flags.
        selected = args.get("agent_tools") or []
        removed = args.get("agent_tools_removed") or []
        for tool, label in (
            ("gh", "GitHub CLI"),
            ("codex", "Codex CLI"),
            ("claude", "Claude Code"),
            ("opencode", "OpenCode"),
            ("antigravity", "Antigravity CLI"),
        ):
            if tool not in removed and (tool in selected or args.get(f"install_{tool}")):
                features.append(label)
        for interface in args.get("web_interfaces", []) or []:
            features.append(f"Web {interface}")
        for provider in args.get("device_pairing_providers", []) or []:
            features.append(f"Device pairing {provider}")
        if args.get("web_panel_port") is not None:
            features.append("Web panel")
        if args.get("install_office"):
            features.append("Office")
        if args.get("use_flatpak"):
            features.append("Flatpak")
        if args.get("enable_samba"):
            features.append("Samba")
        if args.get("gogs"):
            features.append("Gogs")
        if args.get("homebox"):
            features.append("HomeBox")
        if args.get("enable_syncthing"):
            features.append("Syncthing")
        if args.get("kiosk_mode") in {"cli", "web"}:
            features.append(f"Local kiosk ({args['kiosk_mode']})")
            features.append(f"Kiosk destinations ({len(args.get('kiosk_destinations') or [])})")

        if features:
            print(f"Features: {', '.join(features)}")

        samba_shares = cast("JSONList", args.get("samba_shares", []))
        if samba_shares:
            print("Samba Shares:")
            for share in samba_shares:
                if isinstance(share, list):
                    try:
                        share_list = cast("JSONList", share)
                        print(f"  - {share_list[1]}_{share_list[0]}: {share_list[2]}")
                    except Exception:
                        continue

        last_start_time = config.get("last_start_time")
        last_end_time = config.get("last_end_time")
        last_success = config.get("last_success")

        if last_start_time:
            start_dt = datetime.fromtimestamp(last_start_time)
            print(f"Last Run: {start_dt.strftime('%Y-%m-%d %H:%M:%S')}")
            if last_end_time:
                end_dt = datetime.fromtimestamp(last_end_time)
                duration = end_dt - start_dt
                print(f"Duration: {duration.total_seconds():.1f}s")
                print(f"Status: {'PASS' if last_success else 'FAIL'}")
            else:
                print("Status: In Progress")
        else:
            print("Last Run: Never")

        print()

    return 0


def show_command(pattern: Optional[str] = None) -> int:
    _ensure_imports("SetupConfig")
    configs = _available_configs(pattern)
    if configs is None:
        return 1
    if not configs:
        if pattern:
            print(f"No configurations found matching '{pattern}'")
        else:
            print("No saved configurations found.")
        return 1

    for config_data in configs:
        host = config_data.get("host", "Unknown")
        system_type = config_data.get("system_type", "Unknown")
        args_dict = cast("JSONDict", config_data.get("args", {}))

        print("=" * 60)
        print(f"Host: {host}")
        print(f"System Type: {system_type}")
        print("-" * 60)

        try:
            config = SetupConfig.from_dict(str(host), str(system_type), args_dict)
            print(reconstruct_command(config))
        except Exception as exc:
            print(f"Error reconstructing command: {exc}")
        print()

    return 0


def _batch_configs(pattern: str) -> Optional[Deployments]:
    """An empty shell variable must never mean every saved host."""
    if not pattern or not pattern.strip():
        print("Error: Supply a nonblank host, name, or tag filter.", file=sys.stderr)
        return None
    configs = _available_configs(pattern)
    if configs is None:
        return None
    if not configs:
        print(f"No configurations found matching '{pattern}'")
    hosts = {config["host"].lower().rstrip(".") for config in configs}
    if len(hosts) != len(configs):
        print("Error: Multiple saved profiles match the same host. Review the cache before continuing.", file=sys.stderr)
        return None
    return configs


def remove_configurations(pattern: str, force: bool) -> int:
    _ensure_imports("ResourceBusyError", "ResourceLockSafetyError", "remove_setup_command")
    configs = _batch_configs(pattern)
    if not configs:
        return 1

    print(f"Found {len(configs)} configuration(s) to remove:")
    for config in configs:
        print(f"  - {config.get('host')}")

    if not force:
        response = input("\nAre you sure you want to remove these configurations? [y/N] ")
        if response.lower() != "y":
            print("Aborted.")
            return 0

    count = 0
    for config in configs:
        try:
            remove_setup_command(config)
        except (OSError, ValueError, ResourceBusyError, ResourceLockSafetyError) as exc:
            print(f"Error removing {config['host']}: {exc}", file=sys.stderr)
            continue
        print(f"Removed {config['host']}")
        count += 1

    print(f"\nRemoved {count} configuration(s).")
    return 0 if count == len(configs) else 1


def _execute_patch_config(config: SetupConfig) -> int:
    _ensure_imports(
        "REMOTE_SCRIPT_PATH", "ResourceBusyError", "ResourceLockSafetyError",
        "adopt_verified_network_host", "get_last_remote_access_details",
        "print_name_and_tags", "print_service_access_summary",
        "remove_replaced_setup_cache", "run_remote_setup",
        "save_setup_command", "store_cli_credentials", "time", "validate_username",
    )
    if not validate_username(config.username):
        print(f"Error: Invalid username: {config.username}")
        return 1

    if not os.path.exists(REMOTE_SCRIPT_PATH):
        print(f"Error: Remote setup script not found: {REMOTE_SCRIPT_PATH}")
        return 1

    print("=" * 60)
    print(f"Patching System: {config.system_type}")
    print("=" * 60)
    print(f"Host: {config.host}")
    print(f"User: {config.username}")
    print(f"Timezone: {config.timezone}")
    if config.kiosk_destinations is not None:
        print(f"Kiosk destinations: {len(config.kiosk_destinations)}")
    print("=" * 60)
    print()

    try:
        runtime_config = _prepare_runtime_config_for_cli(config)
    except (ValueError, ResourceBusyError, ResourceLockSafetyError) as exc:
        print(f"Error: {exc}")
        return 1

    previous_host = config.host
    replaced_cache_host: Optional[str] = None
    start_time = time.time()
    returncode = 1
    build_options = {}
    if config.build_on and not config.dry_run:
        build_options["publish_build_profile"] = lambda: save_setup_command(
            config, start_time=start_time, success=True, operation="patch",
        )
    try:
        if not config.dry_run:
            store_cli_credentials(config)
        returncode = run_remote_setup(runtime_config, **build_options)
        if returncode == 0:
            replaced_cache_host = adopt_verified_network_host(
                config,
                runtime_config,
                previous_host,
            )
    except (ResourceBusyError, ResourceLockSafetyError):
        returncode = 1
        print("Error: operation lock busy or unsafe; preserve state and reconcile before retry")
    finally:
        end_time = time.time()
        success = returncode == 0
        if not config.dry_run:
            save_setup_command(config, start_time, end_time, success, operation="patch")

    if replaced_cache_host:
        remove_replaced_setup_cache(replaced_cache_host, config.host)

    if returncode != 0:
        print(f"\n✗ Patch failed (exit code: {returncode})")
        return 1

    print()
    print("=" * 60)
    print("Patch Complete!")
    print("=" * 60)
    print(f"Host: {config.host}")
    print("System has been updated with new configuration")
    print_service_access_summary(
        config,
        remote_access_details=get_last_remote_access_details(),
    )

    if config.friendly_name or config.tags:
        print()
        print_name_and_tags(config)

    print("=" * 60)
    return 0


def _swap_preserve_keys(args: argparse.Namespace) -> set[str]:
    """Preserve omitted swap policy without undoing explicit replacements or clears."""
    preserve_keys: set[str] = set()
    explicit_swap_mode = getattr(args, "swap_mode", None)
    if explicit_swap_mode is None:
        preserve_keys.add("swap_mode")
    if explicit_swap_mode is None:
        for field in ("swap_files", "swap_devices", "swap_zram"):
            if getattr(args, field, None) is None:
                preserve_keys.add(field)
    for field in (
        "swappiness",
        "zswap",
        "zswap_max_pool_percent",
        "swap_resume",
    ):
        if explicit_swap_mode == "none":
            continue
        if field == "swap_resume" and explicit_swap_mode is not None:
            continue
        if (
            field == "zswap_max_pool_percent"
            and getattr(args, "zswap", None) is False
        ):
            continue
        if getattr(args, field, None) is None:
            preserve_keys.add(field)
    return preserve_keys


def _patch_preserve_keys(args: argparse.Namespace) -> set[str]:
    preserve_keys = _swap_preserve_keys(args)
    if getattr(args, "kiosk_mode", None) in {"cli", "web"} and getattr(args, "desktop", None) is None:
        # Enabling a kiosk must still see a saved shared desktop so validation
        # rejects the conflict instead of treating omission as its removal.
        preserve_keys.add("include_desktop")
    for field in ("is_build_server", "enable_github_runner", "enable_webhook_builds"):
        if getattr(args, field, None) is None:
            preserve_keys.add(field)
    if getattr(args, "privilege_broker", None) is None and not getattr(args, "disable_privilege_broker", False):
        preserve_keys.update({"privilege_broker_port", "disable_privilege_broker"})
    if getattr(args, "nopasswd", None) is None:
        preserve_keys.add("nopasswd")
    if getattr(args, "proxmox_balloon_target", None) is None:
        preserve_keys.add("proxmox_balloon_target")
    if getattr(args, "machine_type", None) is None:
        preserve_keys.add("machine_type")
    if getattr(args, "hosted_node", None) is None:
        preserve_keys.update(
            {
                "hosted_node",
                "hosted_user",
                "hosted_key",
                "hosted_bridge",
                "container_memory",
                "vm_balloon_min",
                "vm_balloon_shares",
                "allow_memory_overcommit",
                "container_storage",
                "storage_mounts",
                "storage_caches",
                "container_cores",
                "vm_cpu_type",
                "vm_disk_discard",
                "vm_disk_ssd",
                "vm_disk_backup",
                "vm_disk_settings",
                "container_base",
                "vm_image",
            }
        )
    if getattr(args, "device_pairing_port", None) is None:
        preserve_keys.add("device_pairing_port")
    if getattr(args, "default_web_ports", None) is None:
        preserve_keys.add("default_web_ports")
    if not getattr(args, "agent_tools", None) and not getattr(args, "no_agent_tools", None):
        preserve_keys.update({"agent_tools", "agent_tools_removed", "install_gh"})
    if (
        not getattr(args, "access_sources", None)
        and not getattr(args, "clear_access_sources", False)
    ):
        preserve_keys.update({"access_sources", "clear_access_sources"})
    if getattr(args, "lan_access", None) is None:
        preserve_keys.update({"lan_access", "clear_lan_access"})
    if getattr(args, "enable_mdns", None) is None:
        preserve_keys.update({"enable_mdns", "clear_mdns"})
    if (
        not getattr(args, "web_interfaces", None)
        and not getattr(args, "disable_web_interface", False)
    ):
        preserve_keys.update({"web_interfaces", "disable_web_interface"})
    if (
        not getattr(args, "web_interface_sources", None)
        and not getattr(args, "clear_web_interface_sources", False)
    ):
        preserve_keys.update({"web_interface_sources", "clear_web_interface_sources"})
    if (
        not getattr(args, "rdp_allowed_sources", None)
        and not getattr(args, "clear_rdp_sources", False)
    ):
        preserve_keys.update({"rdp_allowed_sources", "clear_rdp_sources"})
    if (
        not getattr(args, "browser_automation", None)
        and not getattr(args, "disable_browser_automation", False)
    ):
        preserve_keys.update({"browser_automation", "disable_browser_automation"})
    if (
        not getattr(args, "git_auth_source", None)
        and not getattr(args, "git_auth_file", None)
        and not getattr(args, "git_auth_token", None)
    ):
        preserve_keys.update({"git_auth_source", "disable_git_auth"})
    if (
        not getattr(args, "agent_auth_source", None)
        and not getattr(args, "agent_auth_files", None)
    ):
        preserve_keys.update({"agent_auth_source", "disable_agent_auth"})
    if not getattr(args, "device_pairing_providers", None) and not getattr(
        args, "disable_device_pairing", False
    ):
        preserve_keys.update({"device_pairing_providers", "disable_device_pairing"})
    if getattr(args, "web_panel_port", None) is None and not getattr(
        args, "disable_web_panel", False
    ):
        preserve_keys.update({"web_panel_port", "disable_web_panel"})
    return preserve_keys


_BASE_PROVISIONING_CHANGE_ARGS = (
    "machine_type",
    "hosted_bridge",
    "container_memory",
    "vm_balloon_min",
    "vm_balloon_shares",
    "allow_memory_overcommit",
    "container_storage",
    "storage_mounts",
    "storage_caches",
    "container_cores",
    "vm_cpu_type",
    "vm_disk_discard",
    "vm_disk_ssd",
    "vm_disk_backup",
    "vm_disk_settings",
    "container_base",
    "vm_image",
    "vm_image_storage",
)

_RECONCILABLE_VM_PROVISIONING_CHANGES = {
    "container_memory",
    "vm_balloon_min",
    "vm_balloon_shares",
    "allow_memory_overcommit",
    "container_cores",
    "vm_cpu_type",
    "vm_disk_discard",
    "vm_disk_ssd",
    "vm_disk_backup",
    "vm_disk_settings",
}

_PROVIDER_BINDING_FIELDS = {
    "hosted_node",
    "hosted_user",
    "hosted_key",
    "hosted_bridge",
}

_BASE_PROVISIONING_FIELD_FLAGS = {
    "machine_type": "--machine",
    "hosted_bridge": "--bridge",
    "container_memory": "--memory",
    "vm_balloon_min": "--balloon-min",
    "vm_balloon_shares": "--balloon-shares",
    "allow_memory_overcommit": "--allow-memory-overcommit",
    "container_storage": "--storage",
    "storage_mounts": "--storage-mount",
    "storage_caches": "--storage-cache",
    "container_cores": "--cores",
    "vm_cpu_type": "--cpu-type",
    "vm_disk_discard": "--disk-discard",
    "vm_disk_ssd": "--disk-ssd",
    "vm_disk_backup": "--disk-backup",
    "vm_disk_settings": "--disk-ssd/--disk-discard/--disk-backup NAME",
    "container_base": "--base",
    "vm_image": "--image",
    "vm_image_storage": "--image-storage",
}

_PROVISIONING_CHANGE_ARGS: tuple[str, ...] = ()
_CACHED_PROVISIONING_FIELDS: tuple[str, ...] = ()
_PROVISIONING_FIELD_FLAGS: dict[str, str] = {}


def _ensure_provisioning_fields() -> None:
    global _PROVISIONING_CHANGE_ARGS, _CACHED_PROVISIONING_FIELDS, _PROVISIONING_FIELD_FLAGS
    if _PROVISIONING_CHANGE_ARGS:
        return
    lifecycle_flags = _resolve_attr("LIFECYCLE_FIELD_FLAGS")
    _PROVISIONING_CHANGE_ARGS = (*lifecycle_flags, *_BASE_PROVISIONING_CHANGE_ARGS)
    _CACHED_PROVISIONING_FIELDS = (
        *lifecycle_flags,
        "machine_type",
        "hosted_node",
        "hosted_user",
        "hosted_key",
        *_BASE_PROVISIONING_CHANGE_ARGS[1:],
    )
    _PROVISIONING_FIELD_FLAGS = {**lifecycle_flags, **_BASE_PROVISIONING_FIELD_FLAGS}


def _provisioning_changes_requested(
    config: SetupConfig,
    cached_config: SetupConfig,
    args: argparse.Namespace,
) -> bool:
    """Return whether explicit guest-shape arguments differ from local state."""
    _ensure_provisioning_fields()
    return any(
        getattr(args, field, None) is not None
        and getattr(config, field) != getattr(cached_config, field)
        for field in _PROVISIONING_CHANGE_ARGS
    )


def _canonical_provisioning_node(node: object) -> str:
    """Return a stable registered-host address for provider comparisons."""

    _ensure_imports("find_proxmox_host")
    value = str(node or "").strip()
    registered = find_proxmox_host(value) if value else None
    return (registered.address if registered else value).lower().rstrip(".")


def _provider_rebind_requested(
    config: SetupConfig,
    cached_config: Optional[SetupConfig],
    args: argparse.Namespace,
) -> bool:
    """Return whether setup explicitly moves a saved guest to another node."""

    if cached_config is None or getattr(args, "hosted_node", None) is None:
        return False
    return _canonical_provisioning_node(
        config.hosted_node
    ) != _canonical_provisioning_node(cached_config.hosted_node)


def _provider_binding_was_explicit(
    args: argparse.Namespace,
    field: str,
) -> bool:
    """Return whether a provider-binding field was supplied on the CLI."""

    if field in {"hosted_user", "hosted_key"}:
        return hasattr(args, field)
    return getattr(args, field, None) is not None


def _storage_declaration_sizes(
    specs: Optional[NestedStrList],
) -> Optional[dict[str, str]]:
    """Return logical disk sizes when a storage declaration is well formed."""

    if not specs:
        return None
    sizes: dict[str, str] = {}
    for spec in specs:
        if spec and spec[0] == "template":
            continue
        if len(spec) < 2 or spec[0] in sizes:
            return None
        sizes[spec[0]] = spec[-1]
    return sizes or None


def _storage_declaration_can_be_verified(
    config: SetupConfig,
    cached_config: SetupConfig,
) -> bool:
    """Return whether live provider state can verify a storage declaration."""

    desired = _storage_declaration_sizes(config.container_storage)
    cached = _storage_declaration_sizes(cached_config.container_storage)
    return (
        desired is not None
        and cached is not None
        and set(desired) == set(cached)
    )


def _named_specs(
    specs: Optional[NestedStrList],
) -> Optional[dict[str, StrList]]:
    """Return unique CLI declarations keyed by their logical first field."""

    result: dict[str, StrList] = {}
    for spec in specs or []:
        if not spec or spec[0] in result:
            return None
        result[spec[0]] = list(spec)
    return result


def _canonical_storage_mount(spec: StrList) -> tuple[str, str, str, str]:
    """Return a mount declaration with its optional values made explicit."""

    return (
        spec[0],
        spec[1],
        spec[2] if len(spec) >= 3 else "ext4",
        spec[3] if len(spec) >= 4 else "empty",
    )


def _merge_additive_vm_storage(
    config: SetupConfig,
    cached_config: Optional[SetupConfig],
    args: argparse.Namespace,
    *,
    provider_rebind: bool = False,
) -> Optional[set[str]]:
    """Merge additive mounted disks into a saved managed VM layout.

    Existing declarations may be omitted for a concise setup command or
    repeated unchanged. The returned names are the only provider identities
    that the caller may create; an empty set is a valid idempotent subset
    request, while ``None`` means the request is not an additive layout.
    All previously managed disks must still exist.
    """

    if (
        cached_config is None
        or provider_rebind
        or config.machine_type != "vm"
        or cached_config.machine_type != "vm"
        or getattr(args, "container_storage", None) is None
        or getattr(args, "storage_mounts", None) is None
    ):
        return None

    cached_storage = _named_specs(cached_config.container_storage)
    requested_storage = _named_specs(config.container_storage)
    cached_mounts = _named_specs(cached_config.storage_mounts)
    requested_mounts = _named_specs(config.storage_mounts)
    if (
        not cached_storage
        or requested_storage is None
        or cached_mounts is None
        or requested_mounts is None
        or any(len(spec) < 2 for spec in cached_mounts.values())
        or any(len(spec) < 2 for spec in requested_mounts.values())
        or "root" not in cached_storage
    ):
        return None

    for name in set(cached_storage) & set(requested_storage):
        if requested_storage[name] != cached_storage[name]:
            return None
    new_storage_names = set(requested_storage) - set(cached_storage)
    if any(
        name in {"root", "template"}
        or len(requested_storage[name]) != 3
        for name in new_storage_names
    ):
        return None

    for name in set(cached_mounts) & set(requested_mounts):
        if _canonical_storage_mount(requested_mounts[name]) != (
            _canonical_storage_mount(cached_mounts[name])
        ):
            return None
    new_mount_names = set(requested_mounts) - set(cached_mounts)
    if new_mount_names != new_storage_names or any(
        _canonical_storage_mount(requested_mounts[name])[1] == "/home"
        or _canonical_storage_mount(requested_mounts[name])[3] != "empty"
        for name in new_mount_names
    ):
        return None

    requested_mounted_disks = (
        set(requested_storage) & set(requested_mounts)
    ) - {"root", "template"}
    if not requested_mounted_disks:
        return None

    merged_disk_settings: Optional[NestedStrList] = None
    if getattr(args, "vm_disk_settings", None) is not None:
        cached_settings = _named_specs(cached_config.vm_disk_settings)
        requested_settings = _named_specs(config.vm_disk_settings)
        if cached_settings is None or requested_settings is None:
            return None
        merged_disk_settings = [
            *[
                list(spec)
                for name, spec in cached_settings.items()
                if name not in requested_settings
            ],
            *[list(spec) for spec in requested_settings.values()],
        ] or None

    config.container_storage = [
        *[list(spec) for spec in cached_config.container_storage or []],
        *[
            list(spec)
            for name, spec in requested_storage.items()
            if name in new_storage_names
        ],
    ]
    config.storage_mounts = [
        *[list(spec) for spec in cached_config.storage_mounts or []],
        *[
            list(spec)
            for name, spec in requested_mounts.items()
            if name in new_mount_names
        ],
    ]

    if getattr(args, "vm_disk_settings", None) is not None:
        config.vm_disk_settings = merged_disk_settings

    return new_storage_names


def _unsupported_cached_provisioning_changes(
    config: SetupConfig,
    cached_config: SetupConfig,
    args: argparse.Namespace,
    *,
    provider_rebind: bool = False,
    additive_storage_request: bool = False,
) -> list[str]:
    """Return explicit existing-guest changes setup cannot safely reconcile."""

    _ensure_provisioning_fields()
    _ensure_imports("LIFECYCLE_FIELD_FLAGS")
    changed_fields = [
        field
        for field in _PROVISIONING_CHANGE_ARGS
        if getattr(args, field, None) is not None
        and getattr(config, field) != getattr(cached_config, field)
        and field not in LIFECYCLE_FIELD_FLAGS
    ]
    if cached_config.machine_type == "vm":
        additive_storage_fields = (
            {"container_storage", "storage_mounts"}
            if additive_storage_request
            else set()
        )
        changed_fields = [
            field
            for field in changed_fields
            if field not in _RECONCILABLE_VM_PROVISIONING_CHANGES
            and field not in additive_storage_fields
            and not (
                field == "container_storage"
                and _storage_declaration_can_be_verified(config, cached_config)
            )
        ]
        if provider_rebind:
            changed_fields = [
                field
                for field in changed_fields
                if field != "hosted_bridge"
            ]
    return [_PROVISIONING_FIELD_FLAGS[field] for field in changed_fields]


def _provisioning_cache_target(host: str) -> str:
    """Return the address used to look up saved provisioning metadata."""
    if "/" not in host:
        return host
    _ensure_imports("ipaddress")
    try:
        return str(ipaddress.ip_interface(host).ip)
    except ValueError:
        return host


def _load_cached_provisioning_metadata(
    config: SetupConfig,
) -> Optional[SetupConfig]:
    """Return saved provisioning metadata for this guest, when available."""
    if not config.hosted_node:
        return None
    _ensure_imports("load_setup_command")
    cached_config = load_setup_command(_provisioning_cache_target(config.host))
    if cached_config is None or not cached_config.hosted_node:
        return None
    return cached_config


def _reuse_cached_provisioning_metadata(
    config: SetupConfig,
    args: argparse.Namespace,
    cached_config: Optional[SetupConfig] = None,
    *,
    provider_rebind: bool = False,
) -> bool:
    """Hydrate an existing guest from local state and skip Proxmox discovery."""
    if not config.hosted_node:
        return False

    _ensure_provisioning_fields()
    _ensure_imports("LIFECYCLE_FIELD_FLAGS", "_build_guest_hostname")
    cache_target = _provisioning_cache_target(config.host)
    cached_config = cached_config or _load_cached_provisioning_metadata(config)
    if cached_config is None:
        return False
    provisioning_changes_requested = _provisioning_changes_requested(
        config,
        cached_config,
        args,
    )

    requested_system_hostname = getattr(args, "system_hostname", None)
    requested_friendly_name = getattr(args, "friendly_name", None)
    desired_system_hostname = (
        requested_system_hostname
        if requested_system_hostname is not None
        else cached_config.system_hostname
    )
    desired_friendly_name = (
        requested_friendly_name
        if requested_friendly_name is not None
        else cached_config.friendly_name
    )
    config.system_hostname = desired_system_hostname
    config.friendly_name = desired_friendly_name
    cached_vm_name = cached_config.system_hostname or _build_guest_hostname(
        cache_target,
        cached_config.friendly_name,
        default_prefix="vm",
    )
    desired_vm_name = desired_system_hostname or _build_guest_hostname(
        cache_target,
        desired_friendly_name,
        default_prefix="vm",
    )
    vm_identity_changed = (
        config.machine_type == "vm" and desired_vm_name != cached_vm_name
    )

    for field in _CACHED_PROVISIONING_FIELDS:
        if field in _PROVIDER_BINDING_FIELDS and (
            provider_rebind or _provider_binding_was_explicit(args, field)
        ):
            continue
        if (
            field in _PROVISIONING_CHANGE_ARGS
            and getattr(args, field, None) is not None
        ):
            continue
        setattr(config, field, getattr(cached_config, field))

    # Saved disk layouts include dedicated swap media. Restore their omitted
    # declarations before validation, including on additive and verify reruns.
    # Match patch replacement/clear semantics; never reuse swap_initialize.
    for field in _swap_preserve_keys(args):
        setattr(config, field, getattr(cached_config, field))

    if config.ssh_key is None:
        config.ssh_key = cached_config.ssh_key

    # Network defaults are resolved by Proxmox during the first provisioning
    # pass. Preserve them on a repeated command, but never replace an
    # explicit value supplied on the command line. A legacy cache without
    # these values must go through Proxmox again so they can be refreshed.
    for field in (
        "static_ipv4",
        "static_ipv6",
        "network_gateway4",
        "network_gateway6",
        "network_dns",
        "network_interface",
    ):
        if getattr(config, field) is not None:
            continue
        cached_value = getattr(cached_config, field)
        if cached_value is None:
            continue
        setattr(
            config,
            field,
            list(cached_value) if field == "network_dns" else cached_value,
        )

    if config.static_ipv4 and (
        not config.network_gateway4 or not config.network_dns
    ):
        return False

    disk_policy_requested = any(
        getattr(args, field, None) is not None
        for field in (
            "vm_disk_discard",
            "vm_disk_ssd",
            "vm_disk_backup",
            "vm_disk_settings",
        )
    )
    if (
        provider_rebind
        or provisioning_changes_requested
        or vm_identity_changed
        or getattr(args, "verify_provider", False)
        or disk_policy_requested
        or any(getattr(args, field, None) is not None for field in LIFECYCLE_FIELD_FLAGS)
    ):
        # Provider-side names and explicit verification requests must be
        # checked against Proxmox instead of trusted from local metadata.
        # Disk and lifecycle flags also request drift repair, even when the
        # saved values already match the requested provider settings.
        return False

    return True


def _is_cached_provisioned_guest_identity(
    config: SetupConfig,
    cached_config: Optional[SetupConfig],
) -> bool:
    """Return whether config retains a saved guest's non-provider identity."""

    if cached_config is None:
        return False
    return (
        _provisioning_cache_target(config.host)
        == _provisioning_cache_target(cached_config.host)
        and config.machine_type == cached_config.machine_type
    )


def _refresh_existing_managed_guest_host_keys(
    config: SetupConfig,
    cached_config: Optional[SetupConfig],
    vmid: int | None,
) -> None:
    """Refresh SSH trust only for an existing guest known in local metadata."""
    if not _is_cached_provisioned_guest_identity(config, cached_config):
        return
    _ensure_imports("refresh_managed_guest_host_keys")
    refresh_managed_guest_host_keys(
        _provisioning_cache_target(config.host),
        cast(str, config.hosted_node),
        config.hosted_user,
        config.hosted_key,
        tool="qm" if config.machine_type == "vm" else "pct",
        vmid=vmid,
        dry_run=config.dry_run,
    )


def _prepare_runtime_config_for_cli(config: SetupConfig, *, recovering_build_setup: bool = False) -> SetupConfig:
    _ensure_imports(
        "_apply_hosted_proxmox_defaults", "prepare_runtime_config",
        "require_no_pending_build_setup", "validate_agent_repositories",
        "validate_antistatic_settings", "validate_apt_packages",
        "validate_configured_storage_specs", "validate_deploy_specs",
        "validate_gogs_settings", "validate_hosted_flags",
        "validate_homebox_settings", "validate_kiosk_settings",
        "validate_network_setup_settings", "validate_notification_args",
        "validate_rdp_settings", "validate_samba_settings",
        "validate_samba_share_credentials", "validate_samba_share_specs",
        "validate_smb_mount_specs",
        "validate_ssl_email", "validate_timezone_name",
        "validate_web_interface_settings",
    )
    from lib.headscale_config import validate_headscale_settings
    from common.headscale_preflight import validate_ingress

    validate_headscale_settings(config, complete=True)
    validate_ingress(config)
    validate_kiosk_settings(config)
    if config.privilege_broker_auth and config.privilege_broker_port is None:
        raise ValueError("--approval-panel-password requires a standalone --approval-panel")
    _apply_hosted_proxmox_defaults(config, None)
    if not config.dry_run and not recovering_build_setup:
        require_no_pending_build_setup(config.host)
    if config.build_on is not None:
        from lib.build_setup import validate_build_setup_selection

        validate_build_setup_selection(config)
    runtime_config = prepare_runtime_config(config)
    validate_timezone_name(runtime_config.timezone)
    validate_apt_packages(runtime_config.apt_packages)
    validate_agent_repositories(runtime_config.agent_repos)
    validate_notification_args(runtime_config.notify_specs)
    validate_ssl_email(runtime_config.ssl_email)
    validate_deploy_specs(runtime_config.deploy_specs)
    validate_configured_storage_specs(runtime_config)
    validate_web_interface_settings(runtime_config)
    validate_smb_mount_specs(runtime_config.smb_mounts)
    validate_samba_settings(runtime_config)
    validate_samba_share_specs(
        runtime_config.samba_shares,
        runtime_config.share_credentials,
    )
    validate_gogs_settings(runtime_config)
    validate_homebox_settings(runtime_config)
    validate_kiosk_settings(runtime_config)
    validate_antistatic_settings(runtime_config)
    validate_hosted_flags(runtime_config)
    validate_network_setup_settings(runtime_config)
    validate_rdp_settings(runtime_config)
    validate_samba_share_credentials(runtime_config)
    return runtime_config


def add_deploy_command_arguments(
    parser: argparse.ArgumentParser,
    *,
    include_workspace: bool = False,
) -> None:
    parser.add_argument("pattern", help="Host, name, or tag filter to redeploy")
    parser.add_argument("-y", "--yes", action="store_true", help="Deploy without prompting")
    parser.add_argument(
        "--deploy-latest",
        dest="deploy_latest",
        action="store_true",
        help="Deploy the latest versions of packages and releases, bypassing the release age policy",
    )
    if include_workspace:
        parser.add_argument(
            "--workspace",
            help="Workspace root for saved setups, credentials, known_hosts, and history"
        )


class DeployArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        usage = self.format_usage().strip()
        if usage.startswith("usage:"):
            usage = "Usage:" + usage[len("usage:"):]
        raise ValueError(f"{usage}\n{message}")


def parse_deploy_command_args(args: list[str]) -> argparse.Namespace:
    parser = DeployArgumentParser(prog="deploy", add_help=False)
    add_deploy_command_arguments(parser)
    return parser.parse_args(args)


def run_deploy_command(args: argparse.Namespace) -> int:
    return deploy_configurations(
        args.pattern,
        args.yes,
        getattr(args, "deploy_latest", False),
    )


def deploy_configurations(pattern: str, force: bool, deploy_latest: bool = False) -> int:
    configs = _batch_configs(pattern)
    if not configs:
        return 1

    print(f"Found {len(configs)} configuration(s) to deploy:")
    for config in configs:
        host = config.get("host")
        deploy_specs = cast("JSONDict", config.get("args", {})).get("deploy_specs")
        deployment_count = len(deploy_specs) if isinstance(deploy_specs, list) else 0
        print(f"  - {host} ({deployment_count} deployments)")

    if not force:
        response = input("\nAre you sure you want to deploy to these hosts? [y/N] ")
        if response.lower() != "y":
            print("Aborted.")
            return 0
        if _available_configs(pattern) != configs:
            print("Saved setups changed during confirmation. Review the selection again.", file=sys.stderr)
            return 1

    failures = 0
    for config_data in configs:
        host = config_data.get("host")
        system_type = config_data.get("system_type")
        args_dict = config_data.get("args", {})

        print(f"\nDeploying to {host}...")
        try:
            if not isinstance(host, str) or not isinstance(system_type, str) or not isinstance(args_dict, dict):
                raise ValueError("Invalid cached configuration format")
            _ensure_imports("SetupConfig")
            config = SetupConfig.from_dict(host, system_type, cast("JSONDict", args_dict))
            config.deploy_latest = deploy_latest
            if _execute_patch_config(config) != 0:
                failures += 1
        except Exception as exc:
            print(f"Error creating config for {host}: {exc}")
            failures += 1

    if failures > 0:
        print(f"\nCompleted with {failures} failure(s).")
        return 1

    print("\nAll deployments completed successfully.")
    return 0


def run_setup_command(args: argparse.Namespace) -> int:
    """Execute the setup command."""
    _ensure_imports(
        "ProvisionError", "REMOTE_SCRIPT_PATH", "ResourceBusyError",
        "ResourceLockSafetyError", "_build_guest_hostname",
        "_normalize_provisioned_target", "adopt_verified_network_host",
        "ensure_guest_ipv4_route", "get_last_remote_access_details",
        "load_setup_command", "print_service_access_summary",
        "print_setup_summary", "prompt_for_missing_passwords",
        "register_proxmox_setup_host", "remove_replaced_setup_cache",
        "resolve_approval_panel_args", "resolve_cli_selection",
        "restart_after_setup", "run_interactive_setup", "run_remote_setup",
        "save_setup_command", "shutdown_after_setup", "store_cli_credentials",
        "subprocess", "time", "validate_configured_storage_specs",
        "validate_final_selection", "validate_host", "validate_username",
        "workspace_pinned_ssh",
    )
    recovery_options = {name: True for name in ("resume_build_bootstrap", "retry_build_setup")
                        if getattr(args, name, False) is True}
    recovering_build_setup = bool(recovery_options)
    restart_if_needed = getattr(args, "restart_if_needed", False)
    wait_for_restart = getattr(args, "wait_for_restart", False)
    shutdown = getattr(args, "shutdown", False)
    if wait_for_restart and not restart_if_needed and not shutdown:
        print("Error: --wait-for-restart requires --restart-if-needed")
        return 1
    if wait_for_restart and _is_local_host(args.host) and not shutdown:
        print("Error: --wait-for-restart requires a remote setup target")
        return 1
    if recovering_build_setup and (not getattr(args, "build_on", None) or args.system_type not in {"server_lite", "server_web"}):
        print("Error: Build setup recovery requires the original server_lite or server_web setup command with --build-on")
        return 1

    if args.system_type == "agent_cachyos":
        if shutdown:
            print("Error: --shutdown requires a provisioned QEMU VM (--provision-on)")
            return 1
        if not _is_local_host(args.host):
            from lib.cachyos_remote import run_cachyos_remote_command

            return run_cachyos_remote_command(args)
        from lib.cachyos import cachyos_config_from_args, run_cachyos_command

        returncode = run_cachyos_command(args)
        if returncode != 0 or not restart_if_needed:
            return returncode
        try:
            config = cachyos_config_from_args(args)
        except ValueError as exc:
            print(f"Setup completed, but restart options could not be applied: {exc}")
            return 1
        return restart_after_setup(config)
    explicit_ipv4 = getattr(args, "static_ipv4", None)
    if getattr(args, "hosted_node", None) and isinstance(explicit_ipv4, str) and explicit_ipv4:
        print(
            "Error: --ip is redundant with --provision-on; put the guest address "
            "and optional prefix in the positional HOST[/PREFIX] target"
        )
        return 1

    try:
        resolve_approval_panel_args(args)
        if getattr(args, "interactive", False) is True:
            run_interactive_setup(args, args.system_type)
        prompt_for_missing_passwords(args, args.system_type)
    except (EOFError, KeyboardInterrupt, ValueError) as exc:
        print(f"Error: {exc}")
        return 1

    try:
        from lib.build_role_setup import setup_config_with_saved_build_roles
        from lib.headscale_config import merge_headscale_settings

        cached_config = load_setup_command(_provisioning_cache_target(args.host))
        resolve_cli_selection(args, cached_config)
        config = setup_config_with_saved_build_roles(args, cached_config)
        if config.hosted_node and "/" in config.host:
            _normalize_provisioned_target(config)
        if cached_config is not None:
            for name, value in merge_headscale_settings(cached_config, config).items():
                setattr(config, name, value)
        validate_final_selection(config, workspace=getattr(args, "workspace", None))
        from lib.headscale_setup import automated_setup, preflight_setup, print_setup_plan

        # Pure admission applies equally to the offline automatic plan. Provider
        # discovery, credential checks and target work still happen afterwards.
        if getattr(args, "verify_provider", False) and not config.hosted_node:
            raise ValueError("--verify-provider requires --provision-on")
        if recovering_build_setup and (config.dry_run or automated_setup(config) or getattr(args, "verify_provider", False)):
            raise ValueError("Build setup recovery requires direct target SSH and cannot be combined with --dry-run or --verify-provider")
        if shutdown and (not config.hosted_node or config.machine_type != "vm"):
            raise ValueError("--shutdown requires a provisioned QEMU VM (--provision-on)")
        if not validate_username(config.username):
            raise ValueError(f"Invalid username: {config.username}")
        if not validate_host(config.host):
            raise ValueError(f"Invalid IP address or hostname: {config.host}")
        if config.hosted_node and config.activate_network is True:
            raise ValueError("--activate-network is for patching an already saved Proxmox guest; provisioned guests boot directly on their requested address")
        if config.dry_run and automated_setup(config):
            validate_configured_storage_specs(config)
            preflight_setup(config, workspace=getattr(args, "workspace", None))
            return print_setup_plan(config)
    except (ValueError, OSError, ResourceBusyError, ResourceLockSafetyError) as exc:
        print(f"Error: {exc}")
        return 1
    cached_provisioning = _load_cached_provisioning_metadata(config)
    provider_rebind = _provider_rebind_requested(
        config,
        cached_provisioning,
        args,
    )
    additive_storage_result = _merge_additive_vm_storage(
        config,
        cached_provisioning,
        args,
        provider_rebind=provider_rebind,
    )
    additive_storage_request = additive_storage_result is not None
    additive_storage_disks = additive_storage_result or set()
    if recovering_build_setup and (provider_rebind or additive_storage_request):
        print("Error: Resolve provider or disk changes before build setup recovery")
        return 1
    if cached_provisioning is not None:
        unsupported_changes = _unsupported_cached_provisioning_changes(
            config,
            cached_provisioning,
            args,
            provider_rebind=provider_rebind,
            additive_storage_request=additive_storage_request,
        )
        if unsupported_changes:
            print(
                "Error: setup cannot reconcile these provisioning-only changes "
                f"on an existing guest: {', '.join(unsupported_changes)}. "
                "Use the explicit vm/proxmox modification commands or provision "
                "a replacement guest."
            )
            return 1
    verify_existing_storage = bool(
        cached_provisioning is not None
        and config.machine_type == "vm"
        and (
            provider_rebind
            or getattr(args, "verify_provider", False)
            or (
                getattr(args, "container_storage", None) is not None
                and config.container_storage
                != cached_provisioning.container_storage
            )
        )
    )
    reuse_cached_provisioning = _reuse_cached_provisioning_metadata(
        config,
        args,
        cached_provisioning,
        provider_rebind=provider_rebind,
    )

    if provider_rebind and config.machine_type != "vm":
        print(
            "Error: changing --provision-on for a saved guest is currently "
            "supported only for QEMU VMs"
        )
        return 1

    try:
        from lib.build_enrollment_cli import prepare_cli_build_enrollments

        validate_final_selection(config, workspace=getattr(args, "workspace", None))
        prepare_cli_build_enrollments(config, args)
        runtime_config = _prepare_runtime_config_for_cli(
            config, **({"recovering_build_setup": True} if recovering_build_setup else {}),
        )
    except (ValueError, ResourceBusyError, ResourceLockSafetyError) as e:
        print(f"Error: {e}")
        return 1

    description = f"{args.system_type.replace('_', ' ').title()} Setup"
    try:
        if automated_setup(runtime_config):
            preflight_setup(runtime_config, workspace=getattr(args, "workspace", None))
            config.headscale_registration_id = runtime_config.headscale_registration_id
            config.headscale_registration_binding = runtime_config.headscale_registration_binding
    except (ValueError, OSError) as exc:
        print(f"Error: {exc}")
        return 1
    print_setup_summary(config, description)
    if config.kiosk_destinations is not None:
        print(f"Kiosk destinations: {len(config.kiosk_destinations)}")

    if config.hosted_node and reuse_cached_provisioning and not recovering_build_setup:
        try:
            if config.machine_type == "vm":
                from lib.proxmox_vm import ensure_vm_running

                vmid = ensure_vm_running(config)
            else:
                from lib.proxmox_node import ensure_container_running

                vmid = ensure_container_running(config)
            _refresh_existing_managed_guest_host_keys(
                config,
                cached_provisioning,
                vmid,
            )
        except (ProvisionError, ValueError, OSError, subprocess.SubprocessError) as exc:
            print(
                "\n✗ Failed to prepare the managed guest for setup: "
                f"{exc}"
            )
            return 1
        print(
            "  ✓ Guest already provisioned; refreshed SSH host trust "
            "through Proxmox"
        )
    elif config.hosted_node and not recovering_build_setup:
        if config.machine_type == "vm":
            from lib.proxmox_vm import (
                VMAlreadyExists,
                provision_vm,
                verify_vm_rebind_source_stopped,
            )

            print(f"\n{'='*60}")
            print(f"Provisioning VM on {config.hosted_node}...")
            print(f"{'='*60}")
            try:
                if provider_rebind:
                    assert cached_provisioning is not None
                    verify_vm_rebind_source_stopped(
                        cached_provisioning,
                        dry_run=config.dry_run,
                    )
                allow_existing_data_disks = (
                    _is_cached_provisioned_guest_identity(
                        config,
                        cached_provisioning,
                    )
                )
                saved_name = None
                if allow_existing_data_disks:
                    assert cached_provisioning is not None
                    saved_name = cached_provisioning.system_hostname or _build_guest_hostname(
                        _provisioning_cache_target(cached_provisioning.host),
                        cached_provisioning.friendly_name, default_prefix="vm",
                    )
                if provider_rebind:
                    provision_vm(
                        config,
                        image=config.vm_image,
                        allow_existing_data_disks=allow_existing_data_disks,
                        require_existing_vm=True,
                        require_existing_name=True,
                        start_existing_vm=True,
                        verify_existing_bridge=True,
                        verify_existing_storage=True,
                    )
                elif verify_existing_storage:
                    storage_extension_options = (
                        {
                            "attach_missing_data_disks": (
                                additive_storage_disks
                            )
                        }
                        if additive_storage_disks
                        else {}
                    )
                    provision_vm(
                        config,
                        image=config.vm_image,
                        allow_existing_data_disks=allow_existing_data_disks,
                        require_existing_vm=True,
                        saved_existing_name=saved_name,
                        verify_existing_storage=True,
                        **storage_extension_options,
                    )
                else:
                    existing_vm_options = (
                        {"require_existing_vm": True, "saved_existing_name": saved_name}
                        if allow_existing_data_disks else {}
                    )
                    provision_vm(
                        config,
                        image=config.vm_image,
                        allow_existing_data_disks=allow_existing_data_disks,
                        **existing_vm_options,
                    )
            except VMAlreadyExists as existing:
                from lib.swap_config import swap_device_disk_names

                has_managed_data_disks = bool(
                    config.storage_mounts
                    or config.storage_caches
                    or swap_device_disk_names(config)
                )
                if has_managed_data_disks and not _is_cached_provisioned_guest_identity(
                    config,
                    cached_provisioning,
                ):
                    print(
                        "Error: named VM data disks, caches, and swap disks are "
                        "provisioning-only; "
                        "refusing to adopt disks on an existing unsaved VM"
                    )
                    return 1
                try:
                    _refresh_existing_managed_guest_host_keys(
                        config,
                        cached_provisioning,
                        existing.vmid,
                    )
                except ProvisionError as exc:
                    print(
                        "\n✗ Failed to refresh the managed guest SSH host key: "
                        f"{exc}"
                    )
                    return 1
                print("  ✓ VM already provisioned, skipping creation")
            except Exception as e:
                print(f"\n✗ Failed to provision VM: {e}")
                return 1
        else:
            from lib.proxmox_node import provision_container, ContainerAlreadyExists

            print(f"\n{'='*60}")
            print(f"Provisioning LXC container on {config.hosted_node}...")
            print(f"{'='*60}")
            try:
                provision_container(config)
            except ContainerAlreadyExists as existing:
                try:
                    _refresh_existing_managed_guest_host_keys(
                        config,
                        cached_provisioning,
                        existing.vmid,
                    )
                except ProvisionError as exc:
                    print(
                        "\n✗ Failed to refresh the managed guest SSH host key: "
                        f"{exc}"
                    )
                    return 1
                print("  ✓ Container already provisioned, skipping creation")
            except Exception as e:
                print(f"\n✗ Failed to provision container: {e}")
                return 1

        try:
            runtime_config = _prepare_runtime_config_for_cli(config)
        except ValueError as e:
            print(f"Error: {e}")
            return 1

    if config.hosted_node and config.static_ipv4 and config.network_gateway4 and not recovering_build_setup:
        try:
            with workspace_pinned_ssh(_provisioning_cache_target(config.host)):
                ensure_guest_ipv4_route(
                    config.static_ipv4,
                    config.network_gateway4,
                    "root",
                    config.ssh_key,
                    dry_run=config.dry_run,
                )
        except ProvisionError as exc:
            print(f"\n✗ Failed to prepare the provisioned guest network: {exc}")
            return 1

    if not config.dry_run and not recovering_build_setup:
        store_cli_credentials(config)
        if not provider_rebind and not additive_storage_disks:
            save_setup_command(config, operation="setup", checkpoint=True)

    if not os.path.exists(REMOTE_SCRIPT_PATH):
        print(f"Error: Remote setup script not found: {REMOTE_SCRIPT_PATH}")
        return 1
    
    previous_host = config.host
    replaced_cache_host: Optional[str] = None
    start_time = time.time()
    returncode = 1
    build_options = dict(recovery_options)
    if config.build_on and not config.dry_run:
        build_options["publish_build_profile"] = lambda: save_setup_command(
            config, start_time=start_time, success=True, operation="setup",
        )

    def finish_automated_setup(verified: SetupConfig) -> int:
        if shutdown:
            return shutdown_after_setup(verified)
        if restart_if_needed:
            return restart_after_setup(verified, wait_for_restart=wait_for_restart)
        return 0

    try:
        if automated_setup(config):
            returncode = run_remote_setup(runtime_config, after_setup=finish_automated_setup, **build_options)
        else:
            returncode = run_remote_setup(runtime_config, **build_options)
        if returncode == 0:
            replaced_cache_host = adopt_verified_network_host(
                config,
                runtime_config,
                previous_host,
            )
    except (ResourceBusyError, ResourceLockSafetyError):
        returncode = 1
        print("Error: operation lock busy or unsafe; preserve state and reconcile before retry")
    except (ValueError, RuntimeError, OSError) as exc:
        returncode = 1
        if not automated_setup(config):
            raise
        print(f"Error: automated Headscale setup failed: {exc}")
    finally:
        if automated_setup(config) and runtime_config.host != previous_host:
            replaced_cache_host = adopt_verified_network_host(config, runtime_config, previous_host)
        config.headscale_registration_id = runtime_config.headscale_registration_id
        config.headscale_registration_binding = runtime_config.headscale_registration_binding
        end_time = time.time()
        success = (returncode == 0)
        if (
            not config.dry_run
            and (not provider_rebind or success)
            and (not additive_storage_disks or success)
        ):
            save_setup_command(config, start_time, end_time, success, operation="setup")

    if replaced_cache_host:
        remove_replaced_setup_cache(replaced_cache_host, config.host)
    
    if returncode != 0:
        print(f"\n✗ Setup failed (exit code: {returncode})")
        return 1

    try:
        register_proxmox_setup_host(config)
    except ValueError as exc:
        print(f"\n✗ Setup completed, but Proxmox host registration failed: {exc}")
        return 1
    
    print()
    print("=" * 60)
    print("Setup Complete!")
    print("=" * 60)
    print_service_access_summary(
        config,
        remote_access_details=get_last_remote_access_details(),
    )
    print("=" * 60)

    if shutdown and not automated_setup(config):
        return shutdown_after_setup(config)
    if restart_if_needed and not automated_setup(config):
        return restart_after_setup(config, wait_for_restart=wait_for_restart)

    return 0


def run_patch_command(args: argparse.Namespace) -> int:
    """Execute the patch command."""
    _ensure_imports(
        "LIFECYCLE_FIELD_FLAGS", "ResourceBusyError", "ResourceLockSafetyError",
        "SetupConfig", "WEB_PANEL_DEFAULT_PORT_SENTINEL", "get_current_username",
        "load_setup_command", "merge_setup_configs",
        "prompt_for_web_panel_password", "resolve_approval_panel_args",
        "resolve_cli_selection", "validate_final_selection",
        "validate_host", "validate_username",
    )
    if any(getattr(args, field, None) is not None for field in LIFECYCLE_FIELD_FLAGS):
        print(
            "Error: guest startup and protection options require setup with "
            "--provision-on; rerun the saved setup command to change provider settings"
        )
        return 1
    if not validate_host(args.host):
        print(f"Error: Invalid IP address or hostname: {args.host}")
        return 1
    
    username = args.username if args.username else get_current_username()
    
    if not validate_username(username):
        print(f"Error: Invalid username: {username}")
        return 1
    
    cached_config = load_setup_command(args.host)
    if not cached_config:
        print(f"Error: No cached setup found for {args.host}")
        print(f"Please run the initial setup first using 'basaltw setup <system_type> {args.host}'")
        return 1

    if getattr(args, "enable_rdp", None) is None:
        args.enable_rdp = cached_config.enable_rdp
    if getattr(args, "git_access", None) is None:
        args.git_access = cached_config.git_access
    if cached_config.system_type == "server_github_runner" or (
        cached_config.enable_github_runner and getattr(args, "enable_github_runner", None) is not False
    ):
        from lib.github_runner_config import runner_repositories

        # Validate a complete runner policy even for a host-controls-only patch.
        if args.ci_repository is None and args.ci_organization is None:
            args.ci_repository = runner_repositories(cached_config) or None
            args.ci_organization = cached_config.ci_organization or None
        for field in ("ci_allowed_users", "ci_labels"):
            if getattr(args, field) is None:
                setattr(args, field, getattr(cached_config, field))
        if args.ci_runner_group is None and args.ci_organization == cached_config.ci_organization:
            args.ci_runner_group = cached_config.ci_runner_group
        if cached_config.enable_github_runner and args.enable_github_runner is None:
            args.enable_github_runner = True

    if getattr(args, "is_build_server", None) is False:
        args.enable_webhook_builds = False
    if (getattr(args, "enable_webhook_builds", None) is True
            or (cached_config.enable_webhook_builds
                and getattr(args, "enable_webhook_builds", None) is not False)):
        for field in ("is_build_server", "enable_webhook_builds", "enable_ssl"):
            if getattr(args, field, None) is None:
                setattr(args, field, getattr(cached_config, field))
        if getattr(args, "enable_cloudflare", None) is None:
            args.enable_cloudflare = cached_config.enable_cloudflare
        for field in ("webhook_repositories", "webhook_branches", "webhook_domain"):
            if getattr(args, field, None) is None:
                setattr(args, field, getattr(cached_config, field))

    try:
        panel_pin = getattr(args, "notification_panel_ca_sha256", None)
        if panel_pin:
            from lib.notification_trust import pin_saved_panel

            if args.notify_specs:
                raise ValueError("Use --notification-panel-ca-sha256 without --notify to update a saved panel")
            args.notify_specs = pin_saved_panel(cached_config.notify_specs, *panel_pin)
        resolve_approval_panel_args(args, saved_port=cached_config.privilege_broker_port)
        prompt_for_web_panel_password(args, saved_port=cached_config.web_panel_port)
        resolve_cli_selection(args, cached_config)
        if cached_config.publishing_inbox and not getattr(args, "enable_samba", False):
            args.enable_samba = True
        if isinstance(getattr(args, "publishing_inbox", None), list):
            args.enable_samba = args.enable_samba or cached_config.enable_samba
            if not args.samba_shares:
                args.samba_shares = cached_config.samba_shares
        requested_tools = getattr(args, "agent_tools", None) or []
        disabled_tools = getattr(args, "no_agent_tools", None) or []
        if (requested_tools or disabled_tools) and set(requested_tools) <= {"gh"}:
            # Removing one provider or toggling GitHub CLI keeps the others.
            args.agent_tools = [
                tool for tool in cached_config.selected_agent_tools() if tool not in disabled_tools
            ] + requested_tools
        if requested_tools or disabled_tools:
            args.no_agent_tools = [
                tool for tool in cached_config.agent_tools_removed or [] if tool not in requested_tools
            ] + disabled_tools
        preserve_keys = _patch_preserve_keys(args)
        # Validate desktop and T3 options against the saved providers even
        # when this patch only changes a provider's optional integration.
        if "agent_tools" in preserve_keys and cached_config.system_type.startswith("agent_"):
            args.agent_tools = cached_config.selected_agent_tools()
        new_config = SetupConfig.from_args(args, cached_config.system_type)
        if requested_tools or disabled_tools:
            # None would restore a previous selection or exclusion during merge.
            new_config.agent_tools = new_config.agent_tools or []
            new_config.agent_tools_removed = new_config.agent_tools_removed or []
            if not new_config.install_antigravity and new_config.antigravity_keyring is None:
                new_config.antigravity_keyring = False
        merged_config = merge_setup_configs(
            cached_config,
            new_config,
            preserve_keys=preserve_keys,
        )
        if requested_tools or disabled_tools or merged_config.antigravity_keyring:
            merged_config.validate_agent_provider_selection()
        if getattr(args, "web_panel_port", None) is WEB_PANEL_DEFAULT_PORT_SENTINEL:
            merged_config.web_panel_port = 443 if merged_config.enable_ssl else 80
        from lib.build_enrollment_cli import prepare_cli_build_enrollments

        validate_final_selection(merged_config, workspace=getattr(args, "workspace", None))
        prepare_cli_build_enrollments(merged_config, args)
    except (EOFError, KeyboardInterrupt, ValueError, OSError, ResourceBusyError, ResourceLockSafetyError) as exc:
        print(f"Error: {exc}")
        return 1
    return _execute_patch_config(merged_config)


def _apply_share_updates(config: SetupConfig, args: argparse.Namespace) -> None:
    """Apply share CLI mutations to a cached configuration in place."""

    _ensure_imports("validate_samba_share_name")
    remove_names = set(args.remove_share)
    for share_name in remove_names:
        validate_samba_share_name(share_name)

    updated_by_name = {
        share_spec[1]: list(share_spec)
        for share_spec in config.samba_shares or []
        if share_spec[1] not in remove_names
    }
    for share_spec in args.samba_shares or []:
        updated_by_name[share_spec[1]] = list(share_spec)

    config.samba_shares = list(updated_by_name.values()) or None
    config.enable_samba = True
    config.share_credentials = args.share_credentials
    config.dry_run = args.dry_run
    if args.username:
        config.username = args.username
    if args.ssh_key:
        config.ssh_key = args.ssh_key


def run_shares_command(args: argparse.Namespace) -> int:
    """Reconcile only Samba shares without running the full setup lifecycle."""

    _ensure_imports(
        "SetupConfig", "load_setup_command", "prepare_runtime_config",
        "run_remote_setup", "save_setup_command", "store_cli_credentials",
        "time", "validate_samba_share_credentials", "validate_samba_share_specs",
        "validate_scrub_specs", "validate_username",
    )
    cached_config = load_setup_command(args.host)
    if not cached_config:
        print(f"Error: No cached setup found for {args.host}")
        return 1

    try:
        _apply_share_updates(cached_config, args)
        from lib.publishing_handoff_config import validate_publishing_inbox

        validate_publishing_inbox(cached_config.publishing_inbox, samba=True, shares=cached_config.samba_shares,
                                  system_type=cached_config.system_type)
        if not validate_username(cached_config.username):
            raise ValueError(f"Invalid username: {cached_config.username}")
        share_config = SetupConfig(
            host=cached_config.host,
            username=cached_config.username,
            system_type=cached_config.system_type,
            machine_type=cached_config.machine_type,
            hosted_node=cached_config.hosted_node,
            ssh_key=cached_config.ssh_key,
            dry_run=cached_config.dry_run,
            enable_samba=True,
            samba_shares=cached_config.samba_shares,
            share_credentials=cached_config.share_credentials,
            scrub_specs=cached_config.scrub_specs,
        )
        runtime_config = prepare_runtime_config(share_config)
        validate_samba_share_specs(
            runtime_config.samba_shares,
            runtime_config.share_credentials,
        )
        validate_scrub_specs(runtime_config.scrub_specs)
        validate_samba_share_credentials(runtime_config)
    except ValueError as exc:
        print(f"Error: {exc}")
        return 1

    runtime_config.custom_steps = "reconcile_samba_shares"
    start_time = time.time()
    if not cached_config.dry_run:
        store_cli_credentials(share_config)
    returncode = run_remote_setup(runtime_config)
    end_time = time.time()

    if not cached_config.dry_run:
        save_setup_command(
            cached_config,
            start_time,
            end_time,
            returncode == 0,
            operation="shares",
        )
    if returncode != 0:
        print(f"\n✗ Samba share update failed (exit code: {returncode})")
        return 1

    print(f"\n✓ Samba shares updated on {cached_config.host}")
    return 0


def _parser_command(argv: list[str]) -> str | None:
    """Select a tree only when the command position is unambiguous.

    Completion may supply partial words and uses the full parser instead.
    Unknown root options also fall back to the full parser for argparse errors.
    """
    if os.environ.get("_ARGCOMPLETE"):
        return None
    index = 0
    while index < len(argv):
        word = argv[index]
        if word == "--workspace":
            if index + 1 >= len(argv):
                return None
            index += 2
        elif word.startswith("--workspace="):
            index += 1
        elif word in {"--help", "-h", "--version"}:
            return ""
        elif word.startswith("-"):
            return None
        else:
            return word
    return ""


def main() -> int:
    """Main entry point for basaltw."""
    argv = sys.argv[1:]
    if len(argv) == 2 and argv[0] == "--cachyos-refresh-fd":
        from lib.cachyos_refresh import read_refresh_arguments

        try:
            argv = read_refresh_arguments(argv[1])
        except (OSError, ValueError, OverflowError):
            print("Error: Invalid private CachyOS refresh handoff", file=sys.stderr)
            return 1
    parser, _setup_parser, _patch_parser = create_basaltwater_parser(
        _command=_parser_command(argv),
    )

    if "_ARGCOMPLETE" in os.environ or argcomplete is not _ARGCOMPLETE_UNSET:
        completer = _get_argcomplete()
        if completer:
            completer.autocomplete(parser)

    args = parser.parse_args(argv)
    if args.command == "migrate":
        from lib.rename_migration import migrate

        return migrate(system=args.system, apply=args.apply, recovery=args.recover, installation=args.installation)
    if getattr(args, 'workspace', None):
        _ensure_imports("set_workspace_dir", "validate_workspace_dir")
        try:
            validate_workspace_dir(args.workspace)
        except ValueError as e:
            print(f"Error: {e}")
            return 1
        set_workspace_dir(args.workspace)

    if args.command == "batch":
        return _resolve_attr("run_batch_command")(args)
    
    if not args.command:
        parser.print_help()
        return 0

    return _resolve_attr("track_command")(args, lambda: _dispatch_command(args, parser))


def _dispatch_command(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """Execute a parsed command inside the optional batch boundary."""
    if args.command in {"setup", "patch"}:
        _ensure_imports("prompt_for_webhook_targets")
        try:
            prompt_for_webhook_targets(getattr(args, "notify_specs", None))
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
    
    if args.command in {"setup", "patch", "shares"} and _is_local_host(args.host):
        from lib.cachyos import is_cachyos

        if args.command == "setup" and args.system_type == "agent_cachyos":
            return run_setup_command(args)
        if is_cachyos():
            print("Error: CachyOS local setup supports only agent_cachyos; rerun that profile to add tools")
            return 1
        _ensure_imports("confirm_unsupported_environment")
        if not confirm_unsupported_environment(f"{args.command} on the local host"):
            return 1

    if args.command in {"setup", "patch"}:
        _ensure_imports("StateReadError")
        try:
            if args.command == "setup":
                return run_setup_command(args)
            return run_patch_command(args)
        except StateReadError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
    elif args.command == "shares":
        return run_shares_command(args)
    elif args.command in {"list", "ls"}:
        return list_configurations(args.pattern, json_output=getattr(args, "json", False))
    elif args.command == "info":
        return show_info(args.pattern, compact=getattr(args, "compact", False))
    elif args.command in {"cmd", "command"}:
        return show_command(args.pattern)
    elif args.command in {"rm", "remove"}:
        return remove_configurations(args.pattern, args.yes)
    elif args.command == "cleanup":
        _ensure_imports("run_cleanup")
        has_selector = args.setup_cache or args.proxmox_registry
        include_setup_cache = args.setup_cache or not has_selector
        include_proxmox_registry = args.proxmox_registry or (
            not has_selector and args.host is None
        )
        return run_cleanup(
            args.host,
            workspace=getattr(args, "workspace", None),
            include_setup_cache=include_setup_cache,
            include_proxmox_registry=include_proxmox_registry,
            dry_run=args.dry_run,
            assume_yes=args.yes,
        )
    elif args.command == "deploy":
        return run_deploy_command(args)
    elif args.command == "reconstruct":
        return _resolve_attr("run_reconstruct_command")(args.compact)
    elif args.command == "recall":
        _ensure_imports("get_current_username", "run_recall_command", "validate_host", "validate_username")
        username = args.username if args.username else get_current_username()
        if not validate_host(args.host):
            print(f"Error: Invalid IP address or hostname: {args.host}")
            return 1
        if not validate_username(username):
            print(f"Error: Invalid username: {username}")
            return 1
        return run_recall_command(args.host, username, args.ssh_key)
    elif args.command == "completions":
        return _resolve_attr("run_completion_setup")(
            shell=args.shell,
            global_install=args.global_install,
            command_name=_current_command_name(),
        )
    elif args.command in {"python-tools", "admin-python"}:
        return _resolve_attr("run_local_python_setup")(
            args.shell,
            command_name=_current_command_name(),
            script_path=getattr(args, "script_path", None) or sys.argv[0],
        )
    elif args.command in {"bootstrap", "self-setup"}:
        from lib.cachyos import is_cachyos

        if not is_cachyos() and not args.skip_system_packages and not _resolve_attr("confirm_unsupported_environment")("local bootstrap"):
            return 1
        return _resolve_attr("run_orchestrator_bootstrap")(
            script_path=sys.argv[0],
            shell=args.shell,
            requested_user=args.bootstrap_user,
            skip_system_packages=args.skip_system_packages,
            install_qemu_guest_agent=args.qemu_guest_agent,
        )
    elif args.command == "channel":
        return run_channel_command(args)
    elif args.command == "refresh":
        from lib.refresh import run_refresh_command

        return run_refresh_command(args)
    elif args.command == "upgrade" and not getattr(args, "hosts", None):
        if getattr(args, "check", False):
            print("Error: --check requires at least one remote host")
            return 1
        if getattr(args, "with_new_pkgs", False):
            print("Error: --with-new-pkgs requires at least one remote host")
            return 1
        return run_tool_upgrade_command(args)
    elif args.command == "network":
        return _resolve_attr("run_network_command")(args)
    elif args.command == "notify":
        return _resolve_attr("run_notify_command")(args)
    elif args.command == "local":
        if args.local_command != "cachyos-doctor" and not _resolve_attr("confirm_unsupported_environment")("local maintenance"):
            return 1
        return _resolve_attr("run_local_command")(args)
    elif args.command == "desktop":
        return _resolve_attr("run_desktop_command")(args)
    elif args.command == "firmware":
        return _resolve_attr("run_firmware_command")(args)
    elif args.command == "proxmox":
        return _resolve_attr("run_proxmox_command")(args)
    elif args.command == "vm":
        return _resolve_attr("run_vm_command")(args)
    elif args.command == "maintenance":
        return _resolve_attr("run_maintenance_command")(args)
    elif args.command == "agent":
        return _resolve_attr("run_agent_command")(args)
    elif args.command == "gogs":
        return _resolve_attr("run_gogs_command")(args)
    elif args.command == "homebox":
        return _resolve_attr("run_homebox_command")(args)
    elif args.command == "kiosk":
        return _resolve_attr("run_kiosk_command")(args)
    elif args.command == "scrub":
        return _resolve_attr("run_scrub_command")(args)
    elif args.command == "manifest":
        return _resolve_attr("run_project_manifest_command")(args)
    elif args.command == "node":
        return _resolve_attr("run_node_command")(args)
    elif args.command == "publish":
        return _resolve_attr("run_publishing_command")(args)
    elif args.command == "headscale":
        _ensure_imports("ResourceBusyError", "ResourceLockSafetyError", "run_headscale_command")
        try:
            return run_headscale_command(args)
        except (ValueError, OSError, ResourceBusyError, ResourceLockSafetyError) as exc:
            print(f"Error: {exc}")
            return 1
    elif args.command == "headscale-admin":
        return _resolve_attr("run_headscale_admin_command")(args)
    elif args.command == "headscale-client":
        return _resolve_attr("run_headscale_client_command")(args)
    elif args.command == "headscale-manage":
        return _resolve_attr("run_headscale_management_command")(args)
    elif args.command == "headscale-dns":
        return _resolve_attr("run_headscale_dns_command")(args)
    elif args.command == "headscale-maintenance":
        return _resolve_attr("run_headscale_maintenance_command")(args)
    elif args.command in {"mount", "umount", "health", "ssh", "push", "pull", "key", "ssh-key", "df", "fan", "svc", "logs", "upgrade", "rolling-update", "reachable", "user"}:
        return _resolve_attr("run_sysadmin_command")(args)
    elif args.command == "shell":
        return _resolve_attr("run_interactive_shell")(getattr(args, "workspace", None))
    elif args.command == "credentials":
        _ensure_imports(
            "ResourceBusyError", "ResourceLockSafetyError", "get_workspace_dir",
            "getpass", "list_workspace_credentials", "migrate_workspace_credential",
            "remove_workspace_credential", "set_workspace_credential",
        )
        try:
            if args.credentials_command == "set":
                password = args.password
                if password is None:
                    password = getpass.getpass(f"Password for {args.username}: ")
                set_workspace_credential(
                    args.username, password, service=args.service, destination=args.destination,
                )
                if args.service == "legacy":
                    print(f"Saved unbound legacy credential for {args.username} in {get_workspace_dir()}")
                else:
                    print(f"Saved {args.service} credential for {args.username} at {args.destination}")
                return 0
            if args.credentials_command == "list":
                identities = list_workspace_credentials()
                if not identities:
                    print("No saved credentials.")
                    return 0
                for service, destination, username in identities:
                    print(f"{service}\t{destination or '(unbound)'}\t{username}")
                return 0
            if args.credentials_command == "remove":
                removed = remove_workspace_credential(
                    args.username, service=args.service, destination=args.destination,
                )
                if removed:
                    print(f"Removed credential for {args.username}")
                else:
                    print(f"No saved credential for {args.username}")
                return 0
            if args.credentials_command == "migrate":
                migrate_workspace_credential(args.username, args.service, args.destination)
                print(f"Bound legacy credential for {args.username} to {args.service} at {args.destination}")
                return 0
        except (ValueError, OSError, ResourceBusyError, ResourceLockSafetyError) as e:
            print(f"Error: {e}")
            return 1
        print("Error: credentials command required (set, list, remove, migrate)")
        return 1
    else:
        parser.print_help()
        return 0


if __name__ == "__main__":
    sys.exit(main())
