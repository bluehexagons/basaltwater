"""Render a setup configuration as command-line options.

The same configuration is written out twice. `remote_arguments` is the resolved
command that runs on the target. `setup_arguments` is the command an operator can
rerun from the controller, so it leaves out profile defaults and redacts
passwords. An option that means the same in both belongs in a shared section.
"""

from __future__ import annotations

from collections.abc import Iterable
import ipaddress
import json
import shlex
from typing import TYPE_CHECKING, cast
from urllib.parse import urlsplit

from lib.config import (
    DEFAULT_SYNCTHING_ROOT,
    DESKTOP_SYSTEMS,
    _default_machine_type_for_setup,
    _merge_network_sources,
    _normalize_nested_specs,
    redact_mount_credentials,
)
from lib.plugin_registry import get_system_type_definition
from lib.software_options import selected_software

if TYPE_CHECKING:
    from lib.config import SetupConfig
    from lib.types import NestedStrList, StrList


_REDACTED = "[REDACTED]"
_SHARE_USERS_INDEX = 3


class OptionList(list[str]):
    """Command-line fragments, each a flag followed by its quoted values."""

    def add(self, flag: str, *values: object) -> None:
        self.append(" ".join((flag, *(shlex.quote(str(value)) for value in values))))

    def switch(self, flag: str, enabled: object) -> None:
        """Add a flag without a value when the setting is on."""
        if enabled:
            self.append(flag)

    def toggle(self, flag: str, enabled: bool | None) -> None:
        """Add --flag or --no-flag, or nothing when the setting was not chosen."""
        if enabled is not None:
            self.append(flag if enabled else flag.replace("--", "--no-", 1))

    def value(self, flag: str, value: object) -> None:
        """Add a flag with its value unless the value is empty."""
        if value:
            self.add(flag, value)

    def each(self, flag: str, values: Iterable[object] | None) -> None:
        """Repeat a single-value flag."""
        for value in values or ():
            self.add(flag, value)

    def specs(self, flag: str, specs: Iterable[Iterable[object]] | None) -> None:
        """Repeat a flag that takes several values."""
        for spec in specs or ():
            self.add(flag, *spec)

    def dashed(self, flag: str, value: str) -> None:
        """Add a value that argparse could mistake for another flag."""
        self.append(f"{flag}{'=' if value.startswith('-') else ' '}{shlex.quote(value)}")


# Shared sections: the same settings in both commands.


def _homebox(args: OptionList, config: SetupConfig) -> None:
    if config.homebox == []:
        args.add("--no-homebox")
        return
    if config.homebox:
        args.add("--homebox", *config.homebox)
    for flag, value in (
        ("--homebox-version", config.homebox_version),
        ("--homebox-admin", config.homebox_admin),
        ("--homebox-port", config.homebox_port),
    ):
        if value is not None:
            args.add(flag, value)


def _kiosk(args: OptionList, config: SetupConfig) -> None:
    if config.kiosk_mode == "off":
        args.add("--no-kiosk")
    elif config.kiosk_mode is not None:
        args.add("--kiosk", config.kiosk_mode)
    if config.kiosk_url is not None:
        args.add("--kiosk-url", config.kiosk_url)
    if config.kiosk_destinations == []:
        args.add("--clear-kiosk-destinations")
    for destination in config.kiosk_destinations or []:
        args.dashed("--kiosk-destination", f"{destination['name']}={destination['url']}")


def _ssh(args: OptionList, config: SetupConfig) -> None:
    args.toggle("--ssh", config.install_ssh)
    args.switch("--ssh-password-auth", config.ssh_password_auth)
    if config.ssh_password_window is not None:
        args.add("--ssh-password-window", config.ssh_password_window)


def _account_policy(args: OptionList, config: SetupConfig) -> None:
    args.switch("--nopasswd", config.nopasswd)
    if config.no_sudo is not None:
        args.add("--no-sudo" if config.no_sudo else "--sudo")
    if config.harden_user:
        args.add("--harden-user")
    elif config.harden_agent:
        args.add("--harden-agent")


def _storage(args: OptionList, config: SetupConfig, disks: NestedStrList | None) -> None:
    args.specs("--storage", disks)
    args.specs("--storage-mount", _normalize_nested_specs(config.storage_mounts))
    args.specs("--storage-cache", _normalize_nested_specs(config.storage_caches))
    if config.storage_uses == []:
        args.add("--no-storage-use")
    args.specs("--storage-use", config.storage_uses)


def _swap(args: OptionList, config: SetupConfig) -> None:
    """Write the complete swap policy, which only Debian profiles manage."""
    if config.system_type == "agent_cachyos":
        return
    args.add("--swap-mode", config.swap_mode)
    args.specs("--swap-file", _normalize_nested_specs(config.swap_files))
    args.specs("--swap-device", _normalize_nested_specs(config.swap_devices))
    args.specs("--swap-zram", _normalize_nested_specs(config.swap_zram))
    if config.swappiness is not None:
        args.add("--swappiness", config.swappiness)
    args.toggle("--zswap", config.zswap)
    if config.zswap_max_pool_percent is not None:
        args.add("--zswap-max-pool-percent", config.zswap_max_pool_percent)
    if config.swap_resume == "":
        args.add("--no-swap-resume")
    elif config.swap_resume:
        args.add("--swap-resume", config.swap_resume)


def _network(args: OptionList, config: SetupConfig, static_ipv4: str | None) -> None:
    args.value("--hostname", config.system_hostname)
    if config.enable_mdns:
        args.add("--mdns")
    elif config.clear_mdns:
        args.add("--no-mdns")
    args.value("--ip", static_ipv4)
    args.value("--ipv6", config.static_ipv6)
    args.value("--gateway", config.network_gateway4)
    args.value("--gateway6", config.network_gateway6)
    args.each("--dns", config.network_dns)
    args.value("--network-interface", config.network_interface)
    args.switch("--activate-network", config.activate_network)


def _ssh_sources(args: OptionList, config: SetupConfig) -> None:
    args.switch("--no-ssh-access-source", config.clear_ssh_access_sources)
    args.each("--ssh-access-source", config.ssh_access_sources)


def _rdp_channels(args: OptionList, config: SetupConfig) -> None:
    args.switch("--no-rdp-clipboard", not config.rdp_clipboard)
    args.switch("--rdp-drive-redirection", config.rdp_drive_redirection)
    args.switch("--rdp-audio", config.rdp_audio)


def _packages(args: OptionList, config: SetupConfig) -> None:
    args.switch("--flatpak", config.use_flatpak)
    args.switch("--office", config.install_office)
    args.each("--apt-install", config.apt_packages)
    args.toggle("--podman-ipv4-only", config.podman_ipv4_only)
    args.each("--flatpak-install", config.flatpak_packages)
    args.switch("--dark", config.dark_theme)


def _software(args: OptionList, config: SetupConfig) -> None:
    for option in selected_software(config):
        args.add(option.flag)
    args.value("--update-nvm-npm", config.update_nvm_npm)
    args.each("--godot-bundle", config.godot_bundles)


def _publishing(args: OptionList, config: SetupConfig) -> None:
    args.each("--publishing-tool", config.publishing_tools)
    if config.publishing_storage:
        args.add("--publishing-storage", config.publishing_storage)
    elif config.publishing_storage == "":
        args.add("--no-publishing-storage")
    args.switch("--publishing-client", config.publishing_client)
    if config.publishing_inbox:
        args.add("--publishing-inbox", *config.publishing_inbox)
    args.each("--live-checks", config.live_checks)
    args.switch("--no-live-checks", config.live_checks == [])


def _agent_features(args: OptionList, config: SetupConfig) -> None:
    args.switch("--experimental-claude-tasks", config.experimental_claude_tasks is True)
    args.switch("--antigravity-keyring", config.antigravity_keyring)


def _web_ports(args: OptionList, config: SetupConfig) -> None:
    args.each("--web-port", config.web_ports)
    args.switch("--default-web-ports", config.default_web_ports)


def _git_identity(args: OptionList, config: SetupConfig) -> None:
    if config.git_host != "github.com":
        args.add("--git-host", config.git_host)
    for flag, value in (
        ("--git-name", config.git_author_name),
        ("--git-email", config.git_author_email),
        ("--git-identity", config.git_identity_source),
    ):
        if value is not None:
            args.dashed(flag, value)


def _repositories(args: OptionList, config: SetupConfig) -> None:
    args.each("--repo", config.agent_repos)
    args.value("--agent-workspace", config.agent_workspace)
    args.switch("--git-lfs", config.install_git_lfs)


def _deployments(args: OptionList, config: SetupConfig) -> None:
    args.value("--steps", config.custom_steps)
    if config.deploy_specs:
        if config.deployment_mode == "lite":
            args.add("--deployment-lite")
        elif config.deployment_mode == "full":
            # --deployment-full already implies a full rebuild on the remote
            args.add("--deployment-full")
        elif config.full_deploy:
            args.add("--full-deploy")
        args.specs("--deploy-latest" if config.deploy_latest else "--deploy", config.deploy_specs)
    args.specs("--deploy-antistatic-admin", config.deploy_antistatic_admin)
    args.switch("--artifact-deployments", config.artifact_deployments)
    if config.enable_ssl:
        args.add("--ssl")
        args.value("--ssl-email", config.ssl_email)


def _webhook_builds(args: OptionList, config: SetupConfig) -> None:
    args.switch("--webhook-builds", config.enable_webhook_builds)
    args.each("--webhook-repository", config.webhook_repositories)
    args.each("--webhook-branch", config.webhook_branches)
    args.value("--webhook-domain", config.webhook_domain)


def _github_runner(args: OptionList, config: SetupConfig) -> None:
    from lib.github_runner_config import runner_repositories

    if config.disable_github_runner:
        args.add("--no-github-runner")
    elif config.enable_github_runner:
        args.add("--github-runner")
    args.each("--ci-repository", runner_repositories(config))
    args.value("--ci-organization", config.ci_organization)
    args.value("--ci-runner-group", config.ci_runner_group)
    args.each("--ci-allowed-user", config.ci_allowed_users)
    args.each("--ci-label", config.ci_labels)


def _build_roles(args: OptionList, config: SetupConfig, *, no_host: str, no_target: str) -> None:
    if config.disable_build_host:
        args.add(no_host)
    elif config.is_build_server:
        args.add("--build-server")
    if config.build_host_enrollment is not None:
        args.add("--build-host-enrollment-json", _compact_json(config.build_host_enrollment))
    args.switch(no_target, config.disable_build_target)
    if config.build_target_enrollment is not None:
        args.add("--build-target-enrollment-json", _compact_json(config.build_target_enrollment))


def _compact_json(value: object) -> str:
    return json.dumps(value, separators=(",", ":"))


def _samba_policy(args: OptionList, config: SetupConfig) -> None:
    args.switch("--samba", config.enable_samba)
    if config.clear_samba_sources:
        args.add("--no-samba-source")
    else:
        args.each("--samba-source", config.samba_sources)
    if config.clear_samba_metadata_cache:
        args.add("--no-samba-metadata-cache")
    else:
        args.value("--samba-metadata-cache", config.samba_metadata_cache)


def _syncthing(args: OptionList, config: SetupConfig) -> None:
    if config.disable_syncthing:
        args.add("--no-syncthing")
        args.value("--syncthing-root", config.syncthing_root)
    elif config.enable_syncthing:
        args.add("--syncthing")
        args.add("--syncthing-admin", config.syncthing_admin or "")
        args.add("--syncthing-root", config.syncthing_root or DEFAULT_SYNCTHING_ROOT)


def _storage_jobs(args: OptionList, config: SetupConfig) -> None:
    args.specs("--sync", config.sync_specs)
    args.specs("--backup", config.backup_specs)
    args.specs("--scrub", config.scrub_specs)


def _notifications(args: OptionList, config: SetupConfig) -> None:
    args.specs("--notify", config.notify_specs)
    if config.notification_level is not None:
        args.add("--notification-level", config.notification_level)
    if config.notification_strict_https is not None:
        args.add(
            "--notification-strict-https" if config.notification_strict_https
            else "--notification-allow-unverified-https"
        )
    if config.notification_ca_file is not None:
        args.add("--notification-ca-file", config.notification_ca_file)


def _web_services(args: OptionList, config: SetupConfig) -> None:
    args.value("--antistatic-server", config.antistatic_server)
    args.value("--antistatic-admin", config.antistatic_admin)
    args.value("--antistatic-db", config.antistatic_db)
    if config.gogs:
        args.add("--gogs", *config.gogs)
    args.each("--gogs-source", config.gogs_sources)


# The target command.


def remote_arguments(config: SetupConfig) -> StrList:
    """Return the resolved options that run a setup on its target."""
    from lib.headscale.config import headscale_args
    from lib.kiosk_config import validate_kiosk_settings
    from lib.maintenance_agent_config import setup_policy_args
    from lib.setup_rules.syncthing import validate_syncthing_settings

    # Loading legacy settings for inspection/correction must not authorize
    # sending an unchanged reserved root to the target for activation.
    validate_syncthing_settings(config)
    validate_kiosk_settings(config)

    args = OptionList(headscale_args(config, for_remote=True))
    if config.gogs:
        local = config.host in {"localhost", "127.0.0.1", "::1"}
        args.value("--target-host", config.target_host if local else config.host)
    _homebox(args, config)
    _kiosk(args, config)
    _ssh(args, config)
    args.extend(setup_policy_args(config))
    _remote_approvals(args, config)
    args.switch("--t3code-ready", config.t3code_ready)
    args.switch("--t3code-desktop", config.t3code_desktop)

    args.add("--system-type", config.system_type)
    args.add("--username", config.username)
    args.add("--machine", config.machine_type)
    # The provider owns the root disk and container template.
    _storage(args, config, [
        spec for spec in _normalize_nested_specs(config.container_storage) or []
        if spec and spec[0] not in {"root", "template"}
    ])
    _swap(args, config)
    if config.system_type != "agent_cachyos":
        args.each("--swap-initialize", config.swap_initialize)
    args.switch("--control-plane", config.include_control_plane_tools)
    args.value("--password", config.password)
    _account_policy(args, config)
    if config.system_type != "agent_cachyos":
        args.value("--timezone", config.timezone)

    _network(args, config, config.static_ipv4)
    args.value("--name", config.friendly_name)
    _remote_access_sources(args, config)
    _ssh_sources(args, config)
    _remote_desktop(args, config)

    _packages(args, config)
    args.switch("--refresh-packages", config.refresh_packages)
    args.switch("--dry-run", config.dry_run)
    _software(args, config)
    _publishing(args, config)
    args.each("--agent-tool", config.selected_agent_tools())
    _agent_features(args, config)
    args.each("--no-agent-tool", config.agent_tools_removed)
    _remote_web_interfaces(args, config)
    _remote_git_access(args, config)
    _repositories(args, config)

    _deployments(args, config)
    if config.enable_cloudflare:
        args.add("--cloudflare")
        args.toggle("--cloudflare-allow-direct", bool(config.cloudflare_allow_direct))
    _webhook_builds(args, config)
    args.value("--webhook-secret", config.webhook_secret)
    args.value("--webhook-github-token", config.webhook_github_token)
    _github_runner(args, config)
    args.switch("--ci-registration-payload", config.ci_registration_payload)
    _build_roles(args, config, no_host="--disable-build-host", no_target="--disable-build-target")

    _samba_policy(args, config)
    args.specs("--share", config.samba_shares)
    args.specs("--credential", config.share_credentials)
    args.switch("--smbclient", config.enable_smbclient)
    args.specs("--mount-smb", config.smb_mounts)
    _syncthing(args, config)
    _storage_jobs(args, config)
    _notifications(args, config)
    _web_services(args, config)

    if config.system_type != "agent_cachyos":
        args.toggle("--auto-restart", bool(config.auto_restart))
        args.add("--auto-restart-force-days", config.auto_restart_force_days)
        args.add("--auto-restart-grace", config.auto_restart_grace)
    if config.proxmox_balloon_target is not None:
        args.add("--proxmox-balloon-target", config.proxmox_balloon_target)
    return list(args)


def _remote_approvals(args: OptionList, config: SetupConfig) -> None:
    from lib.privilege_setup import approval_origin, privilege_broker_origin

    if config.disable_privilege_broker:
        args.add("--no-privilege-broker")
    elif config.integrated_broker:
        args.add("--privilege-broker")
    elif config.disable_approval_panel:
        args.add("--no-approval-panel")
    elif config.privilege_broker_port is not None:
        args.add("--approval-panel", config.privilege_broker_port)
        args.add("--privilege-broker-host", cast(str, urlsplit(privilege_broker_origin(config)).hostname))
        args.value("--privilege-broker-auth", config.privilege_broker_auth)
    if config.web_panel_port is not None and not config.privilege_broker_port:
        args.add("--privilege-broker-host", cast(str, urlsplit(approval_origin(config)).hostname))


def _remote_access_sources(args: OptionList, config: SetupConfig) -> None:
    if config.lan_access:
        lan_sources = config.inferred_lan_access_sources()
        if not lan_sources:
            raise ValueError(
                "--lan-access could not infer a private target subnet; "
                "remove it and use --access-source explicitly"
            )
        args.each("--access-source", _merge_network_sources(lan_sources, config.access_sources))
        return
    args.switch("--no-lan-access", config.clear_lan_access)
    args.each("--access-source", config.access_sources)
    args.switch("--no-access-source", config.clear_access_sources)


def _remote_desktop(args: OptionList, config: SetupConfig) -> None:
    if config.enable_rdp:
        args.add("--rdp")
        args.switch("--rdp-existing-password", config.rdp_existing_password)
        args.add("--rdp-bind-address", config.rdp_bind_address)
        args.each("--rdp-source", config.rdp_allowed_sources)
        _rdp_channels(args, config)
        args.add("--rdp-idle-timeout", config.rdp_idle_timeout)
    if config.include_desktop or config.enable_rdp:
        args.value("--desktop", config.desktop)
    args.each("--browser", config.browsers or ([config.browser] if config.browser else None))
    args.value("--editor", config.editor)


def _remote_web_interfaces(args: OptionList, config: SetupConfig) -> None:
    args.switch("--no-web-interface", config.disable_web_interface)
    args.each("--web-interface", config.web_interfaces)
    if config.web_interfaces:
        args.add("--web-interface-host", config.web_interface_host or "127.0.0.1")
        args.add("--web-interface-port", config.web_interface_port)
        args.switch("--no-web-interface-lan", config.web_interface_lan is False)
        args.each("--web-interface-source", config.web_interface_source_additions())
    _web_ports(args, config)
    args.switch("--no-device-pairing", config.disable_device_pairing)
    args.each("--device-pairing", config.device_pairing_providers)
    if config.device_pairing_providers:
        args.add("--device-pairing-port", config.device_pairing_port)
    args.switch("--device-pairing-payload", config.device_pairing_payload)
    if config.disable_web_panel:
        args.add("--no-web-panel")
    elif config.web_panel_port is not None:
        args.add("--web-panel", config.web_panel_port)
        args.switch("--web-panel-payload", config.web_panel_payload)
        args.switch("--web-panel-notification-ingest", config.web_panel_notification_ingest is True)
    args.toggle("--guacamole", config.guacamole)
    if config.disable_browser_automation:
        args.add("--no-browser-automation")
    else:
        args.value("--browser-automation", config.browser_automation)


def _remote_git_access(args: OptionList, config: SetupConfig) -> None:
    if config.t3code_ready or config.git_access != "none":
        args.add("--git-access", config.git_access)
    _git_identity(args, config)
    args.specs("--git-credential", config.git_credentials)
    args.each("--resolved-credential", map(json.dumps, config.resolved_credentials or []))
    args.specs("--git-ca-pem", config.git_ca_pems)
    args.switch("--no-git-credentials", config.clear_git_credentials)
    args.switch("--agent-payload", config.copy_agent_config or config.copy_agent_keys or config.agent_payload)
    args.switch("--github-auth-payload", config.github_auth_payload)
    args.switch("--git-identity-payload", config.git_identity_payload)


# The rerun command.


def setup_arguments(config: SetupConfig, *, include_username: bool = True) -> StrList:
    """Return the setup command that reproduces a configuration.

    The parts can be joined with spaces or newlines. A setup password is left
    out: enter it at the prompt or through a credential source.
    """
    from lib.headscale.config import headscale_args
    from lib.kiosk_config import validate_kiosk_settings
    from lib.maintenance_agent_config import setup_policy_args

    validate_kiosk_settings(config)
    defaults = get_system_type_definition(config.system_type)
    host, static_ipv4 = _setup_address(config)
    args = OptionList()
    args.add("basaltw setup", config.system_type)
    args.append(shlex.quote(host))
    # Keep all positionals before options for Python 3.11 argparse.
    if include_username:
        args.append(shlex.quote(config.username))

    args.extend(headscale_args(config))
    args.switch("--t3code-ready", config.t3code_ready)
    args.switch("--t3code-desktop", config.t3code_desktop)
    _homebox(args, config)
    _kiosk(args, config)
    _ssh(args, config)
    args.extend(setup_policy_args(config))
    _setup_approvals(args, config)
    args.value("-k", config.ssh_key)
    _account_policy(args, config)
    _setup_provisioning(args, config)
    _swap(args, config)
    if config.proxmox_balloon_target is not None:
        args.add("--proxmox-balloon-target", config.proxmox_balloon_target)
    if config.system_type != "agent_cachyos":
        args.value("-t", config.timezone)

    _network(args, config, static_ipv4)
    default_machine = "vm" if config.hosted_node else _default_machine_type_for_setup(
        config.system_type, is_build_server=config.is_build_server,
    )
    if config.machine_type != default_machine:
        args.add("--machine", config.machine_type)
    args.switch(
        "--control-plane",
        config.include_control_plane_tools and not defaults.include_control_plane_tools,
    )
    args.value("--name", config.friendly_name)
    args.value("--tags", ",".join(config.tags or []))
    if config.lan_access:
        args.add("--lan-access")
    elif config.clear_lan_access:
        args.add("--no-lan-access")
    args.each("--access-source", config.access_sources)
    args.switch("--no-access-source", config.clear_access_sources)
    _ssh_sources(args, config)
    _setup_desktop(args, config)

    _packages(args, config)
    _software(args, config)
    _publishing(args, config)
    _agent_features(args, config)
    _setup_agent_tools(args, config)
    _setup_web_interfaces(args, config)
    _setup_git_access(args, config)
    _repositories(args, config)

    _deployments(args, config)
    if config.enable_cloudflare:
        args.add("--cloudflare")
        args.switch("--cloudflare-allow-direct", config.cloudflare_allow_direct)
    _webhook_builds(args, config)
    _github_runner(args, config)
    _build_roles(args, config, no_host="--no-build-server", no_target="--no-build-target")
    if config.build_on is not None:
        args.append(f"--build-on={shlex.quote(config.build_on)}")
    elif config.clear_build_on:
        args.add("--no-build-on")

    _samba_policy(args, config)
    _setup_shares(args, config)
    args.switch("--smbclient", config.enable_smbclient)
    args.specs("--mount-smb", map(_redact_mount, config.smb_mounts or []))
    _syncthing(args, config)
    _storage_jobs(args, config)
    _notifications(args, config)
    _web_services(args, config)

    if config.auto_restart != defaults.default_auto_restart:
        args.toggle("--auto-restart", bool(config.auto_restart))
    if config.auto_restart_force_days != defaults.default_auto_restart_force_days:
        args.add("--auto-restart-force-days", config.auto_restart_force_days)
    if config.auto_restart_grace != 5:
        args.add("--auto-restart-grace", config.auto_restart_grace)
    return list(args)


def _setup_address(config: SetupConfig) -> tuple[str, str | None]:
    """Return the host argument and any static address it does not already give."""
    if config.hosted_node and config.static_ipv4:
        try:
            guest = ipaddress.ip_interface(config.static_ipv4)
        except ValueError:
            guest = None
        if isinstance(guest, ipaddress.IPv4Interface):
            return str(guest.ip if guest.network.prefixlen == 24 else guest), None
    return config.host, config.static_ipv4


def _setup_approvals(args: OptionList, config: SetupConfig) -> None:
    from lib.privilege_setup import DEFAULT_PRIVILEGE_BROKER_PORT

    if config.disable_privilege_broker:
        args.add("--no-privilege-broker")
    elif config.integrated_broker:
        args.add("--privilege-broker")
    elif config.disable_approval_panel:
        args.add("--no-approval-panel")
    elif config.privilege_broker_port == DEFAULT_PRIVILEGE_BROKER_PORT:
        args.add("--approval-panel")
    elif config.privilege_broker_port is not None:
        args.add("--approval-panel", config.privilege_broker_port)


def _setup_provisioning(args: OptionList, config: SetupConfig) -> None:
    if not config.hosted_node:
        return
    from lib.proxmox.lifecycle import lifecycle_setup_args

    args.add("--provision-on", config.hosted_node)
    if config.hosted_user != "root":
        args.add("--provision-user", config.hosted_user)
    if config.hosted_key != config.ssh_key:
        args.value("--provision-key", config.hosted_key)
    args.value("--bridge", config.hosted_bridge)
    args.extend(lifecycle_setup_args(config))
    args.value("--memory", config.container_memory)
    args.value("--balloon-min", config.vm_balloon_min)
    if config.vm_balloon_shares != 1000:
        args.add("--balloon-shares", config.vm_balloon_shares)
    args.switch("--allow-memory-overcommit", config.allow_memory_overcommit)
    _storage(args, config, _normalize_nested_specs(config.container_storage))
    if config.container_cores != 1:
        args.add("--cores", config.container_cores)
    if config.vm_cpu_type != "host":
        args.add("--cpu-type", config.vm_cpu_type)
    args.switch("--no-disk-discard", not config.vm_disk_discard)
    args.switch("--disk-ssd", config.vm_disk_ssd)
    args.switch("--no-disk-backup", not config.vm_disk_backup)
    for name, *settings in _normalize_nested_specs(config.vm_disk_settings) or []:
        for setting, _, state in (item.partition("=") for item in settings):
            if setting in {"discard", "ssd", "backup"} and state in {"on", "off"}:
                args.add(f"--{'' if state == 'on' else 'no-'}disk-{setting}", name)
    if config.container_base != "debian":
        args.add("--base", config.container_base)
    args.value("--image", config.vm_image)
    args.value("--image-sha512", config.vm_image_sha512)
    args.value("--image-storage", config.vm_image_storage)


def _setup_desktop(args: OptionList, config: SetupConfig) -> None:
    defaults = get_system_type_definition(config.system_type)
    if config.enable_rdp != defaults.default_enable_rdp:
        args.toggle("--rdp", bool(config.enable_rdp))
    if config.enable_rdp:
        args.switch("--rdp-existing-password", config.rdp_existing_password)
        if config.rdp_bind_address != "0.0.0.0":
            args.add("--rdp-bind-address", config.rdp_bind_address)
        if config.clear_rdp_sources:
            args.add("--no-rdp-source")
        else:
            args.each("--rdp-source", config.rdp_allowed_sources)
        _rdp_channels(args, config)
        if config.rdp_idle_timeout != 0:
            args.add("--rdp-idle-timeout", config.rdp_idle_timeout)
    if (config.include_desktop or config.enable_rdp) and (
        config.desktop != "xfce" or config.system_type not in DESKTOP_SYSTEMS
    ):
        args.value("--desktop", config.desktop)
    if config.browsers:
        args.each("--browser", config.browsers)
    elif config.browser != (defaults.default_browser or "librewolf"):
        args.value("--browser", config.browser)
    if config.editor != defaults.default_editor:
        args.value("--editor", config.editor)


def _setup_agent_tools(args: OptionList, config: SetupConfig) -> None:
    default_tools = get_system_type_definition(config.system_type).default_agent_tools
    for tool in config.selected_agent_tools():
        if tool not in default_tools:
            args.add("--gh") if tool == "gh" else args.add("--agent-tool", tool)
    for tool in config.agent_tools_removed or []:
        if tool == "gh":
            args.add("--no-gh")
        elif tool in default_tools:
            args.add("--no-agent-tool", tool)


def _setup_web_interfaces(args: OptionList, config: SetupConfig) -> None:
    defaults = get_system_type_definition(config.system_type)
    interfaces = config.web_interfaces or []
    chosen = interfaces != list(defaults.default_web_interfaces)
    if config.disable_web_interface:
        args.add("--no-web-interface")
    elif chosen:
        args.each("--web-interface", interfaces)
    if interfaces:
        if chosen or config.web_interface_host != config.default_web_interface_host():
            args.add("--web-interface-host", config.web_interface_host or "127.0.0.1")
        if chosen or config.web_interface_port != 3773:
            args.add("--web-interface-port", config.web_interface_port)
        args.toggle("--web-interface-lan", config.web_interface_lan)
        if config.clear_web_interface_sources:
            args.add("--no-web-interface-source")
        else:
            args.each("--web-interface-source", config.web_interface_sources)
    _web_ports(args, config)
    if config.disable_device_pairing:
        args.add("--no-device-pairing")
    else:
        args.each("--device-pairing", config.device_pairing_providers)
    if config.device_pairing_providers and config.device_pairing_port != 3774:
        args.add("--device-pairing-port", config.device_pairing_port)
    if config.disable_web_panel:
        args.add("--no-web-panel")
    elif config.web_panel_port is not None:
        if config.web_panel_port == (443 if config.enable_ssl else 80):
            args.add("--web-panel")
        else:
            args.add("--web-panel", config.web_panel_port)
        args.switch("--web-panel-notification-ingest", config.web_panel_notification_ingest is True)
    args.toggle("--guacamole", config.guacamole)
    if config.disable_browser_automation:
        args.add("--no-browser-automation")
    elif config.browser_automation != defaults.default_browser_automation:
        args.value("--browser-automation", config.browser_automation)


def _setup_git_access(args: OptionList, config: SetupConfig) -> None:
    if config.t3code_ready or config.git_access != get_system_type_definition(config.system_type).default_git_access:
        args.add("--git-access", config.git_access)
    if config.disable_git_auth:
        args.add("--git-auth", "none")
    else:
        args.value("--git-auth-credential", config.git_auth_credential)
    if config.disable_agent_auth:
        args.add("--agent-auth", "none")
    _git_identity(args, config)
    if config.clear_git_credentials:
        args.add("--no-git-credentials")
    else:
        args.specs("--git-credential", config.git_credentials)
        args.specs("--git-ca-certificate", config.git_ca_certificates)


def _setup_shares(args: OptionList, config: SetupConfig) -> None:
    """Write shares without passwords, plus a placeholder for each stored one."""
    stored = [user for user in (config.antistatic_admin, config.syncthing_admin) if user]
    shares: NestedStrList = []
    for share in config.samba_shares or []:
        share = list(share)
        if len(share) > _SHARE_USERS_INDEX:
            users = []
            for user in filter(None, map(str.strip, share[_SHARE_USERS_INDEX].split(","))):
                name, has_password, _ = user.partition(":")
                if has_password:
                    users.append(f"{name.strip()}:{_REDACTED}")
                else:
                    users.append(user)
                    stored.append(user)
            share[_SHARE_USERS_INDEX] = ",".join(users)
        shares.append(share)
    for user in dict.fromkeys(stored):
        args.append(f"--credential {shlex.quote(user)} {_REDACTED}")
    args.specs("--share", shares)


def _redact_mount(mount: list[str]) -> list[str]:
    mount = list(mount)
    if len(mount) > 2 and ":" in mount[2]:
        mount[2] = redact_mount_credentials(mount[2])
    return mount
