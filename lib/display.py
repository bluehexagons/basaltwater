#!/usr/bin/env python3
from __future__ import annotations

from collections.abc import Mapping
from typing import Optional
from lib.config import GODOT_WEB_HTTPS_PORT, SetupConfig
from lib.software_options import selected_software
from lib.notifications import (
    normalize_notification_level,
    notification_target_summary,
    parse_notification_args,
)


def _rdp_access_summary(config: SetupConfig) -> str:
    sources = config.effective_rdp_sources()
    if sources:
        return ", ".join(sources)
    return "global (rate-limited; use --access-source or --rdp-source to restrict)"


def _url_host(host: str) -> str:
    """Format an IPv6 host for use in a URL."""

    if ":" in host and not host.startswith("["):
        return f"[{host}]"
    return host


def _http_url(host: str, port: int | None = None, *, scheme: str = "http") -> str:
    """Build a display-only HTTP URL without exposing credentials."""

    default_port = 443 if scheme == "https" else 80
    port_suffix = "" if port is None or port == default_port else f":{port}"
    return f"{scheme}://{_url_host(host)}{port_suffix}/"


def _access_host(config: SetupConfig, bind: str) -> tuple[str, bool]:
    """Return the useful client host and whether the listener is loopback-only."""

    normalized = bind.strip().lower()
    if normalized in {"localhost", "127.0.0.1", "::1"}:
        return bind, True
    if normalized in {"0.0.0.0", "::"}:
        return config.host, False
    return bind, False


def _split_service_spec(spec: str, default_port: int) -> tuple[str, int]:
    """Parse the simple DOMAIN[:PORT] forms used by managed web services."""

    normalized = spec.strip()
    if normalized.isdigit():
        return "", int(normalized)
    if ":" not in normalized:
        return normalized, default_port
    domain, _, raw_port = normalized.rpartition(":")
    if raw_port.isdigit():
        return domain, int(raw_port)
    return normalized, default_port


def _service_url(
    config: SetupConfig,
    spec: str,
    default_port: int,
    *,
    scheme: str,
    source_restricted: bool = False,
    direct_host: str = "127.0.0.1",
) -> tuple[str, bool]:
    """Return a service URL and whether it is loopback-only."""

    domain, port = _split_service_spec(spec, default_port)
    if domain:
        return _http_url(domain, scheme=scheme), False
    host = config.host if source_restricted else direct_host
    return _http_url(host, port, scheme=scheme), not source_restricted


def print_name_and_tags(config: SetupConfig) -> None:
    if config.friendly_name:
        print(f"Name: {config.friendly_name}")
    if config.tags and len(config.tags) > 0:
        print(f"Tags: {', '.join(config.tags)}")


def _certificate_trust_lines(
    config: SetupConfig, panel_url: str, fingerprint: str, *, lan_only: bool = False,
) -> list[tuple[str, str, str | None]]:
    """Describe VM-local CA enrollment; setup output is already a trusted channel."""

    from common.service_tools.web_panel_ca_install import (
        PUBLIC_TRUST_PATH, local_install_platform, ssh_install_command, ssh_target_host,
    )

    lines: list[tuple[str, str, str | None]] = [
        ("Certificate trust", panel_url.rstrip("/") + PUBLIC_TRUST_PATH,
         "install steps for devices that use this address" if lan_only else "install steps for any device; no sign-in"),
        ("Web panel CA", f"SHA-256 {fingerprint}", "compare before trusting the certificate"),
    ]
    platform = local_install_platform()
    host = ssh_target_host(config.host)
    if platform and host:
        proxmox = config.system_type == "server_proxmox"
        command = ssh_install_command(host, platform, username=config.username, proxmox=proxmox)
        note = "installs the CA on this computer over SSH" + (" (PowerShell)" if platform == "windows" else "")
        lines.append(("Trust this computer", command, note))
    return lines


def print_service_access_summary(
    config: SetupConfig,
    *,
    remote_access_details: Mapping[str, str] | None = None,
) -> None:
    """Print concise access links and one-line descriptions."""

    lines: list[tuple[str, str, str | None]] = []
    access_details = remote_access_details or {}

    ssh_username = "root" if config.system_type == "server_proxmox" else config.username
    lines.append(("SSH", f"ssh {ssh_username}@{config.host}", "shell access"))

    panel_url = None
    if config.web_panel_port is not None:
        from common.web_panel_steps import web_panel_url

        panel_url = web_panel_url(config)
        public = access_details.get("web-panel-tailscale-certificate") == "public"
        if panel_url:
            lines.append(
                (
                    "Web panel",
                    panel_url,
                    "sign in with the setup username",
                )
            )
            if not config.disable_privilege_broker:
                lines.append(("Privilege approvals", panel_url + "approvals", "use the web panel login"))
            if tailscale_url := access_details.get("web-panel-tailscale"):
                lines.append(("Web panel over Tailscale", tailscale_url, "works on any network, on your enrolled devices" +
                              ("; no certificate to install" if public else "")))
        fingerprint = access_details.get("web-panel-ca-sha256")
        if panel_url and fingerprint:
            lines.extend(_certificate_trust_lines(config, panel_url, fingerprint, lan_only=public))

    if config.privilege_broker_port is not None:
        from lib.privilege_setup import privilege_broker_origin

        lines.append(("Standalone approvals", privilege_broker_origin(config) + "/", "use the separate approval panel password"))

    if config.system_type == "server_web":
        lines.append(
            ("Web server", _http_url(config.host, scheme="http"), "web interface")
        )

    if "web" in (config.godot_bundles or []):
        sites_root = _http_url(
            config.host,
            GODOT_WEB_HTTPS_PORT,
            scheme="https",
        ) + f"sites/{config.username}/"
        lines.append(
            (
                "Godot web exports",
                sites_root,
                "publish with basaltwater-web publish site --profile godot",
            )
        )

    if config.web_interfaces:
        bind = config.web_interface_host or "127.0.0.1"
        access_host, _loopback_only = _access_host(config, bind)
        web_url = _http_url(access_host, config.web_interface_port)
        for interface in config.web_interfaces:
            label = "T3 Code web" if interface == "t3code" else f"{interface} web"
            if interface == "t3code":
                if access_details.get("t3code"):
                    lines.append(
                        ("T3 Code", access_details["t3code"], "coding workspace")
                    )
            else:
                lines.append((label, web_url, "web interface"))

        if "t3code" in config.web_interfaces:
            if config.t3_panel_pairing and panel_url:
                lines.append(("T3 Code pairing", panel_url + "t3/devices", "use the web panel login"))
            if (
                config.device_pairing_providers
                and access_details.get("t3code-pairing")
            ):
                lines.append(
                    (
                        "Standalone T3 Code pairing",
                        access_details["t3code-pairing"],
                        "protected device enrollment",
                    )
                )
            elif not config.device_pairing_providers and not config.t3_panel_pairing:
                lines.append(
                    (
                        "T3 Code pairing",
                        f"basaltw agent web pair {config.host} {config.username}",
                        "create a one-time client link",
                    )
                )

    if config.enable_syncthing:
        if access_details.get("syncthing-admin"):
            lines.append(
                (
                    "Syncthing admin",
                    access_details["syncthing-admin"],
                    "authenticated administration",
                )
            )
        if access_details.get("syncthing-device-id"):
            lines.append(
                (
                    "Syncthing device ID",
                    access_details["syncthing-device-id"],
                    "share with trusted peers",
                )
            )

    if config.gogs:
        from lib.gogs_config import effective_gogs_ipv4_sources

        gogs_spec = str(config.gogs[0])
        scheme = "https" if config.enable_ssl or config.enable_cloudflare else "http"
        domain, port = _split_service_spec(gogs_spec, 3000)
        if domain:
            public_port = None if config.enable_cloudflare else port
            gogs_url = _http_url(domain, public_port, scheme=scheme)
        else:
            access_host = (
                config.host
                if effective_gogs_ipv4_sources(config)
                else "127.0.0.1"
            )
            gogs_url = _http_url(access_host, port, scheme=scheme)
        lines.append(("Gogs web", gogs_url, "web interface"))
        lines.append(
            ("Gogs Git over SSH", f"git@{domain or config.host}", "Git access")
        )

    if config.homebox:
        from lib.homebox_config import homebox_settings

        homebox = homebox_settings(config)
        address = _http_url(homebox["domain"] or "127.0.0.1", homebox["public_port"],
                            scheme="https" if homebox["domain"] else "http")
        note = "inventory" if homebox["domain"] else "inventory; connect through an SSH tunnel"
        lines.append(("HomeBox", address, note))

    if config.antistatic_server:
        antistatic_domain, _antistatic_port = _split_service_spec(
            config.antistatic_server,
            8080,
        )
        scheme = (
            "https"
            if antistatic_domain and (config.enable_ssl or config.enable_cloudflare)
            else "http"
        )
        server_url, _loopback_only = _service_url(
            config,
            config.antistatic_server,
            8080,
            scheme=scheme,
            direct_host=config.host,
        )
        lines.append(("Antistatic lobby", server_url, "game lobby"))
        lines.append(
            (
                "Antistatic STUN",
                f"{config.host}:3478/udp",
                "voice/game networking",
            )
        )

    if config.antistatic_db:
        antistatic_db_domain, _antistatic_db_port = _split_service_spec(
            config.antistatic_db,
            8081,
        )
        scheme = (
            "https"
            if antistatic_db_domain and (config.enable_ssl or config.enable_cloudflare)
            else "http"
        )
        db_url, _loopback_only = _service_url(
            config,
            config.antistatic_db,
            8081,
            scheme=scheme,
            direct_host=config.host,
        )
        lines.append(("Antistatic DB", db_url, "game database"))

    if config.enable_rdp:
        lines.append(
            (
                "RDP",
                f"{_url_host(config.host)}:3389",
                "remote desktop",
            )
        )

    if config.enable_samba:
        lines.append(("Samba/SMB", f"//{_url_host(config.host)}", "file sharing"))

    if not lines:
        return

    web_labels = {
        "Privilege approvals",
        "Standalone approvals",
        "Web server",
        "Web panel",
        "Web panel over Tailscale",
        "Certificate trust",
        "Web panel CA",
        "Trust this computer",
        "Godot web exports",
        "Gogs web",
        "HomeBox",
        "Antistatic lobby",
        "Antistatic DB",
        "T3 Code",
        "Standalone T3 Code pairing",
        "T3 Code pairing",
        "Syncthing admin",
    }
    sections: list[tuple[str, list[tuple[str, str, str | None]]]] = [
        ("Web", []),
        ("Network", []),
    ]
    section_map = {title: entries for title, entries in sections}
    for line in lines:
        section = "Web" if line[0] in web_labels else "Network"
        section_map[section].append(line)

    print("Access:")
    for title, entries in sections:
        if not entries:
            continue
        print(f"  {title}:")
        for label, address, note in entries:
            suffix = f" — {note}" if note else ""
            print(f"    {label}: {address}{suffix}")

    if "t3code" not in (config.web_interfaces or []):
        return
    tools = config.selected_agent_tools()
    if not {"codex", "claude", "opencode", "antigravity"}.intersection(tools):
        return
    print("T3 Code first connection:")
    if "claude" in tools:
        print("  Open Settings → Providers → Claude Code on this environment.")
        print("  Use the default ~/.claude directory for managed settings and skills.")
        print("  If sign-in is needed, choose Claude subscription or Anthropic Console")
        print("  in T3, or run claude auth login as the target user.")
        print("  Verify the account and billing with /status in Claude Code before testing.")
    if "opencode" in tools:
        print("  Enable Settings → Providers → OpenCode on the project environment.")
        print("  Leave Server URL empty for the managed local server.")
        print("  For Zen or Go, run opencode auth login --standalone as the target user.")
        print("  Refresh provider status, then select opencode/ (Zen, including free")
        print("  models) or opencode-go/ (Go). Verify access in a Supervised thread.")
    if "antigravity" in tools:
        print("  In Settings → Providers, select this environment and enable Antigravity.")
        print("  For Gemini, choose Google account and sign in through T3.")
        print("  T3 sign-in is separate from the terminal login.")
    if "codex" in tools:
        print("  If the Codex model list is empty or Codex provider status times out,")
        print("  let setup activity settle, then open Settings → Providers in T3")
        print("  and refresh Codex provider status. Try a prompt after models appear.")


def print_web_interface_summary(config: SetupConfig) -> None:
    """Show the listener and allowed clients before setup or a LAN access patch."""
    if not config.web_interfaces:
        return
    bind = config.web_interface_host or "127.0.0.1"
    print(
        f"Web interfaces: {', '.join(config.web_interfaces)} "
        f"({bind}:{config.web_interface_port})"
    )
    web_sources = config.effective_web_interface_sources()
    if config.web_interface_lan:
        print("Web interface LAN: " + ", ".join(config.inferred_lan_access_sources(prefer_static=True)))
    else:
        print("Web interface sources: " + (", ".join(web_sources) or "loopback only"))
    if "t3code" not in config.web_interfaces:
        return
    if config.publish_t3_https:
        print("T3 HTTPS gateway: " + (", ".join(web_sources) or "loopback only"))
    if not web_sources and config.system_type != "agent_cachyos":
        print("T3 Code LAN access: use --web-interface-lan for the VM's private LAN "
              "or --web-interface-source CLIENT_IP_OR_CIDR for selected clients.")
    if bind in {"0.0.0.0", "::"}:
        print("Warning: Direct T3 Code and device pairing HTTP can send credentials without encryption.")
        print("  Use direct HTTP only over localhost or in a controlled test environment. Prefer the HTTPS gateway.")


def print_approval_summary(config: SetupConfig) -> None:
    from lib.privilege_setup import integrated_approvals, privilege_broker_origin

    integrated = integrated_approvals(config)
    if integrated:
        print(f"Privilege approvals: /approvals using the web panel login ({config.username})")
    if config.privilege_broker_port is not None:
        print(f"Standalone approvals: {privilege_broker_origin(config)} (independent password for {config.username})")
        if integrated:
            print("  Both panels review the same requests.")
        if config.privilege_broker_auth:
            print(f"  To reuse this password, use --approval-panel {config.privilege_broker_port} "
                  "without --privilege-broker or a standalone password flag.")
    elif config.integrated_broker or config.disable_approval_panel:
        print("Standalone approvals: remove any separate listener and password")
    if config.disable_privilege_broker:
        print("Privilege approvals: disable")
    if config.no_sudo:
        print(f"Account policy: remove direct sudo, privileged groups and polkit access for {config.username}")
        print("  End existing sessions after setup to discard old group memberships.")
        print("  Reruns keep this restriction unless you explicitly request --sudo.")
    elif config.no_sudo is False:
        print(f"Account policy: restore password-required sudo for {config.username}")


def print_setup_summary(config: SetupConfig, description: Optional[str] = None) -> None:
    """Print a summary of the setup configuration."""
    if description:
        print("=" * 60)
        print(f"{description}")
        print("=" * 60)
    
    if config.host != "localhost":
        print(f"Host: {config.host}")
    
    if config.system_type != "server_proxmox":
        print(f"User: {config.username}")
    
    print(f"Timezone: {config.timezone}")

    access_sources = config.effective_access_sources()
    if access_sources:
        print(f"General access sources: {', '.join(access_sources)}")
        if any((
            config.ssh_access_sources, config.rdp_allowed_sources, config.web_interface_lan,
            config.web_interface_sources, config.gogs_sources, config.samba_sources,
        )):
            print("Service-specific sources add to these networks. They cannot narrow general access.")
    if config.tailscale:
        print("Tailnet access follows the Headscale policy, including on hosts with source limits.")
    if config.headscale and not config.headscale_access:
        print("New Headscale networks allow all peers to connect by default. Review shared access before enrollment.")
    ports = config.effective_web_ports()
    if ports:
        print("Requested web TCP ports: " + ", ".join(map(str, ports)))
    if config.web_panel_port is not None and not config.disable_web_panel and not access_sources:
        print("Warning: No general source limit selected for the panel. Check upstream access or use --access-source.")
    if config.enable_cloudflare and config.cloudflare_allow_direct:
        print("Warning: Cloudflare direct access allows TCP 80 and 443 beyond the selected source limits.")
    if config.machine_type and config.machine_type != "auto" and (access_sources or ports or config.web_panel_port):
        from lib.machine_state import can_manage_firewall

        if not can_manage_firewall(config.machine_type):
            print("Warning: This guest cannot manage the host firewall. Enforce ingress upstream for IPv4 and IPv6.")
    if config.system_type == "server_github_runner":
        print("Runner host security includes UFW, SSH hardening, monitoring and updates. Verify SSH recovery access.")
    if config.ci_organization or len(config.ci_repositories or []) > 1:
        print("Warning: Runner jobs share a persistent account. Only admit mutually trusted repositories.")
    if config.is_build_server:
        enrollment = config.build_host_enrollment or {}
        principals = enrollment.get("policy", {}).get("principals", {})
        if not enrollment or any("*" in entry.get("projects", {}) for entry in principals.values()):
            print("Review builder enrollment. A general builder permits all projects for its controller.")

    if config.system_hostname:
        print(f"System hostname: {config.system_hostname}")
    if config.static_ipv4:
        print(f"Static IPv4: {config.static_ipv4}")
    if config.static_ipv6:
        print(f"Static IPv6: {config.static_ipv6}")
    if config.network_gateway4:
        print(f"IPv4 gateway: {config.network_gateway4}")
    if config.network_gateway6:
        print(f"IPv6 gateway: {config.network_gateway6}")
    if config.network_dns:
        print(f"DNS servers: {', '.join(config.network_dns)}")
    if config.network_interface:
        print(f"Network interface: {config.network_interface}")
    if config.activate_network:
        print("Network activation: SSH-verified live handoff enabled")
    
    if config.enable_rdp:
        print("RDP: Yes")
        print(f"RDP bind address: {config.rdp_bind_address}")
        print(f"RDP allowed sources: {_rdp_access_summary(config)}")
        enabled_channels = ["dynamic-resize"]
        if config.rdp_clipboard:
            enabled_channels.append("clipboard")
        if config.rdp_drive_redirection:
            enabled_channels.append("drive/device")
        if config.rdp_audio:
            enabled_channels.append("audio")
        print(f"RDP enabled channels: {', '.join(enabled_channels)}")
        print("RDP maximum sessions: 1 (shared by the desktop owner and agents)")
        print("RDP disconnected session retention: unlimited, until logout")
        if config.rdp_idle_timeout:
            print(f"RDP idle disconnect: {config.rdp_idle_timeout} seconds")
        else:
            print("RDP idle disconnect: disabled")
    if config.enable_smbclient:
        print("SMB Client: Yes")

    if config.kiosk_mode == "off":
        print("Local kiosk: remove managed configuration")
    elif config.kiosk_mode is not None:
        boot = "browser at boot" if config.kiosk_mode == "web" else "console at boot"
        print(f"Local kiosk: {config.kiosk_mode} ({boot})")
        if config.kiosk_url is not None:
            print(f"Kiosk URL: {config.kiosk_url}")
    
    if config.desktop != "xfce" and (config.include_desktop or config.enable_rdp):
        print(f"Desktop: {config.desktop}")
    
    if config.browser and (config.include_desktop or config.include_desktop_apps or config.include_pc_dev_apps or config.include_workstation_dev_apps):
        print(f"Browser: {config.browser}")

    if config.editor:
        print(f"Editor: {config.editor}")
    
    if config.use_flatpak:
        print("Flatpak: Yes")
    if config.install_office:
        print("Office: Yes")
    
    if config.dry_run:
        print("Dry-run: Yes")
    
    if config.custom_steps:
        print(f"Steps: {config.custom_steps}")

    if config.selected_agent_tools():
        print(f"Agent tools: {', '.join(config.selected_agent_tools())}")
    if config.experimental_claude_tasks is True:
        print("Warning: Experimental Claude task opt-in is recorded.")
        print("  Support is highly experimental and untested with live Claude; basic code tests only.")
        print("  Restricted uses require appropriate Anthropic pre-approval or authorized API usage;")
        print("  API usage is billed separately at API rates. This flag grants no provider authorization.")
        print("  No Claude task executor is implemented; saved and unattended tasks remain Codex-only.")
    if config.godot_bundles:
        print(f"Godot bundles: {', '.join(config.godot_bundles)}")
    if config.publishing_storage is not None:
        from lib.publishing.config import publishing_archive_mount

        print(f"Default GitHub release archive storage: {publishing_archive_mount(config) or 'local'}")
    if config.live_checks:
        from lib.live_checks import AUTO, repository_name

        names = ["your projects on this machine" if url == AUTO else repository_name(url) for url in config.live_checks]
        print(f"Scheduled live checks: {', '.join(names)}")
    software = selected_software(config)
    if software:
        debian = config.system_type != "agent_cachyos"
        print("Software: " + ", ".join(
            f"{option.label} ({option.debian_source})" if debian and option.debian_source else option.label
            for option in software
        ))
    # T3 can scope the CA port to its own clients without a general grant.
    by_source: dict[tuple[str, ...], list[int]] = {}
    for port in ports:
        sources = tuple(config.effective_web_port_sources(port))
        by_source.setdefault(sources, []).append(port)
    for sources, grouped_ports in by_source.items():
        exposure = ", ".join(sources) or "global"
        print(f"Managed web TCP ports ({exposure}): " + ", ".join(map(str, grouped_ports)))
    if config.browser_automation:
        print(f"Agent browser automation: {config.browser_automation}")
    if config.selected_agent_tools() or config.agent_repos or config.git_access != "none":
        print(f"Agent Git access: {config.git_access}")
    if config.agent_repos or config.git_host != "github.com":
        print(f"Agent Git host: {config.git_host}")
    managed_git_origins = sorted(
        {
            spec[0]
            for spec in (config.git_credentials or []) + (config.git_ca_pems or [])
            if len(spec) == 2
        }
    )
    if managed_git_origins:
        print(f"Managed Git HTTPS origins: {', '.join(managed_git_origins)}")
    elif config.clear_git_credentials:
        print("Managed Git HTTPS credentials: remove")
    if config.agent_config_source:
        print("Agent config source: active user")
    if (
        config.git_auth_file
        or config.git_auth_token
        or config.git_auth_credential
    ):
        print("GitHub auth: supplied for this setup")
    if config.agent_auth_source == "login":
        print("Codex login: retain or renew on target, authorize if needed")
    elif config.agent_auth_source == "check":
        print("Codex login: check existing target credentials")
    elif config.disable_agent_auth and config.install_codex:
        print("Codex login: disabled for this run")
    if config.agent_auth_files:
        print("Agent credential files: " + ", ".join(tool for tool, _ in config.agent_auth_files))
    if config.agent_repos:
        print(f"Agent repositories: {len(config.agent_repos)}")
        for git_url in config.agent_repos:
            print(f"  - {git_url}")
    print_web_interface_summary(config)
    if config.device_pairing_providers:
        print(
            "Device pairing: "
            f"{', '.join(config.device_pairing_providers)} "
            f"({config.web_interface_host or '127.0.0.1'}:{config.device_pairing_port})"
        )
        print("Device pairing protection: Nginx Basic Auth + provider-native sessions")
        if config.device_pairing_auth_file or config.device_pairing_auth_username:
            print("Device pairing auth: supplied for this setup")
    if config.web_panel_port is not None:
        scheme = "HTTPS" if config.enable_ssl else "HTTP"
        print(
            f"Web panel: {scheme} on TCP {config.web_panel_port} "
            f"(Basic Auth user: {config.username})"
        )
        if not config.enable_ssl and not config.disable_web_panel:
            print("Warning: Web panel HTTP sends login credentials and any integrated approvals without encryption.")
            print("  Limit HTTP to localhost or a restricted homelab. Add --ssl for HTTPS.")
        if config.web_panel_auth_password is not None:
            print("Web panel auth: supplied for this setup")
    elif config.disable_web_panel:
        print("Web panel: remove")
    print_approval_summary(config)

    if config.deploy_specs:
        print(f"Deployments: {len(config.deploy_specs)} repository(ies)")
        for location, git_url in config.deploy_specs:
            print(f"  - {git_url} -> {location}")
        if config.deployment_mode == "lite":
            print("Deploy mode: Lite (use uploaded repository copy, no remote updates)")
        elif config.deployment_mode == "full":
            print("Deploy mode: Full (upload fresh repository copy, rebuild all deployments)")
        else:
            print("Deploy mode: Default (upload repository copy, redeploy if changed)")
        if config.full_deploy and config.deployment_mode != "full":
            print("Full deploy: Yes (rebuild all deployments even if unchanged)")
        if config.enable_ssl:
            print("SSL: Yes (Let's Encrypt)")
            if config.ssl_email:
                print(f"SSL Email: {config.ssl_email}")
        if config.enable_cloudflare:
            print("Cloudflare: Yes (tunnel preconfiguration)")
    
    if config.enable_samba:
        print("Samba: Yes")
        smb_sources = config.effective_samba_sources()
        print("SMB TCP 445 sources: " + (", ".join(smb_sources) or "global (restrict with --samba-source)"))
        if config.samba_shares:
            print(f"Samba Shares: {len(config.samba_shares)} share(s)")
            for share in config.samba_shares:
                print(f"  - {share[1]}_{share[0]}: {share[2]}")
    
    if config.smb_mounts:
        print(f"SMB Mounts: {len(config.smb_mounts)} mount(s)")
        for mountpoint, ip, creds, share, subdir in config.smb_mounts:
            username = creds.split(':', 1)[0] if ':' in creds else creds
            print(f"  - {mountpoint} from //{ip}/{share}{subdir} (user: {username})")
    
    if config.sync_specs:
        print(f"Sync Jobs: {len(config.sync_specs)} job(s)")
        for source, dest, interval in config.sync_specs:
            print(f"  - {source} → {dest} ({interval})")

    if config.backup_specs:
        from lib.task_utils import parse_backup_options

        print(f"Backup Jobs: {len(config.backup_specs)} job(s)")
        for source, dest, interval, *options in config.backup_specs:
            print(f"  - {source} → {dest} ({', '.join([interval, *options])})")
            if parse_backup_options(options).keep:
                print("    Restore points share hard links. Keep a separate offline or immutable copy.")
            else:
                print("    Mirror permissions can expose files protected by source parents. Restrict destination parents.")
    
    if config.scrub_specs:
        print(f"Scrub Jobs: {len(config.scrub_specs)} job(s)")
        for directory, _db_path, redundancy, frequency in config.scrub_specs:
            print(f"  - {directory} ({redundancy}, {frequency})")
    
    notification_level = normalize_notification_level(config.notification_level)
    notification_configs = parse_notification_args(
        config.notify_specs,
        notification_level=notification_level,
        strict_https=config.notification_strict_https,
        ca_file=config.notification_ca_file,
    )
    if notification_configs:
        print(f"Notifications: {len(notification_configs)} target(s) (level: {notification_level})")
        for notification_config in notification_configs:
            target = notification_target_summary(
                notification_config.type, notification_config.target,
            )
            if target.startswith("http://"):
                target += " (unencrypted HTTP)"
            elif target.startswith("https://"):
                if notification_config.has_panel_pin:
                    target += " (strict HTTPS with pinned panel CA)"
                elif notification_config.auto_enroll:
                    target += " (HTTPS; auto-enrolls LAN panel CA or trusts valid self-signed)"
                elif not notification_config.strict_https:
                    target += " (HTTPS certificate verification disabled)"
                elif notification_config.ca_file:
                    target += " (strict HTTPS with additional CA trust)"
                elif notification_config.implicit_tls:
                    target += " (HTTPS; trusts valid self-signed certificates)"
                else:
                    target += " (strict HTTPS)"
            print(f"  - {notification_config.type}: {target}")
    elif config.notification_level is not None:
        print(f"Notifications: no targets (level: {notification_level})")

    if config.antistatic_server:
        print(f"Antistatic server: {config.antistatic_server}")
        print("  - Persistent reports: /var/lib/antistatic")
        if config.antistatic_admin:
            print(f"  - Admin user: {config.antistatic_admin}")

    if config.gogs:
        print(f"Gogs: {' '.join(config.gogs)}")
        if not (config.enable_ssl or config.enable_cloudflare):
            print("  ⚠ Gogs HTTP sends login credentials and session cookies without encryption. "
                  "Use only on localhost or a controlled test network.")
    if config.homebox:
        print(f"HomeBox: {' '.join(config.homebox)}")
        version = config.homebox_version or "retain installed version (latest stable on first setup)"
        print(f"  Version: {version}")
    elif config.homebox == []:
        print("HomeBox: remove service and proxy, retain inventory")
    
    print("=" * 60)
    print()
