"""Tests for setup summary security-policy output."""

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from lib.config import SetupConfig
from lib.display import (
    print_service_access_summary,
    print_setup_summary,
)


class TestAgentDisplay(unittest.TestCase):
    def test_info_lists_saved_providers_and_honors_removals(self) -> None:
        import basaltwater

        config = SetupConfig(
            host="agent.example", username="agent", system_type="agent_code_vm",
            agent_tools=["gh", "codex", "opencode", "antigravity"],
        )
        for args, expected in (
            (config.to_dict(), "GitHub CLI, Codex CLI, OpenCode, Antigravity CLI"),
            ({"install_claude": True}, "Claude Code"),
            ({"agent_tools": ["codex", "antigravity"], "agent_tools_removed": ["antigravity"],
              "install_antigravity": True}, "Codex CLI"),
        ):
            with self.subTest(expected=expected), patch(
                "basaltwater.get_all_configs", return_value=[{"args": args}],
            ), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(basaltwater.show_info(), 0)
                self.assertIn(f"Features: {expected}\n", output.getvalue())

    def test_t3_first_connection_guidance_matches_selected_providers(self) -> None:
        for tools, t3 in (
            (["antigravity"], True),
            (["claude"], True),
            (["opencode"], True),
            (["opencode"], False),
            (["codex", "claude", "opencode", "antigravity"], True),
            (["codex"], True),
            (["antigravity"], False),
            (["claude"], False),
        ):
            with self.subTest(tools=tools, t3=t3):
                config = SetupConfig(
                    host="agent.example", username="agent", system_type="agent_vm",
                    agent_tools=tools, web_interfaces=["t3code"] if t3 else None,
                )
                with redirect_stdout(io.StringIO()) as output:
                    print_service_access_summary(config)
                rendered = output.getvalue()
                self.assertEqual(rendered.count("T3 Code first connection:"), int(t3))
                self.assertEqual("refresh Codex provider status" in rendered, "codex" in tools)
                self.assertEqual("Antigravity" in rendered, t3 and "antigravity" in tools)
                self.assertEqual("Claude Code" in rendered, t3 and "claude" in tools)
                self.assertEqual("OpenCode" in rendered, t3 and "opencode" in tools)
                if t3 and "opencode" in tools:
                    for hint in ("Settings → Providers → OpenCode", "Server URL", "opencode auth login",
                                 "Refresh provider status", "opencode/", "opencode-go/", "Supervised"):
                        self.assertIn(hint, rendered)
                if t3 and "claude" in tools:
                    self.assertIn("Settings → Providers → Claude Code", rendered)
                    self.assertIn("~/.claude", rendered)
                    self.assertIn("Claude subscription or Anthropic Console", rendered)
                    self.assertIn("claude auth login", rendered)
                    self.assertIn("/status", rendered)
                    self.assertNotIn("basaltw agent auth login", rendered)
                if t3 and "antigravity" in tools:
                    self.assertIn("Settings → Providers", rendered)
                    self.assertIn("Google account", rendered)
                    self.assertIn("Gemini", rendered)
                    self.assertNotIn("agy acp --login", rendered)


class TestRdpDisplay(unittest.TestCase):
    def test_blender_summary_identifies_the_source(self) -> None:
        for profile, summary in (
            ("agent_vm", "Software: Blender (latest official release)\n"),
            ("agent_cachyos", "Software: Blender\n"),
        ):
            with self.subTest(profile=profile):
                config = SetupConfig(
                    host="localhost", username="agent", system_type=profile,
                    install_blender=True,
                )
                with redirect_stdout(io.StringIO()) as output:
                    print_setup_summary(config)
                self.assertIn(summary, output.getvalue())

    def test_setup_summary_redacts_notification_credentials(self) -> None:
        token = "a" * 43
        config = SetupConfig(
            host="agent-vm",
            username="agent",
            system_type="server_dev",
            notify_specs=[
                [
                    "webhook",
                    "https://panel.example/private/path?secret=yes#" + token,
                ],
                ["mailbox", "operator@example.com"],
            ],
        )

        output = io.StringIO()
        with redirect_stdout(output):
            print_setup_summary(config)

        rendered = output.getvalue()
        self.assertIn("webhook: https://panel.example", rendered)
        self.assertIn("mailbox: *@example.com", rendered)
        self.assertNotIn("private/path", rendered)
        self.assertNotIn("secret=yes", rendered)
        self.assertNotIn(token, rendered)

    def test_setup_summary_counts_duplicate_notification_target_once(self) -> None:
        config = SetupConfig(
            host="agent-vm",
            username="agent",
            system_type="server_dev",
            notify_specs=[
                ["webhook", "https://hooks.example.com/event"],
                ["webhook", " https://hooks.example.com/event "],
            ],
        )

        output = io.StringIO()
        with redirect_stdout(output):
            print_setup_summary(config)

        self.assertIn("Notifications: 1 target(s)", output.getvalue())

    def test_setup_summary_shows_strict_notification_tls_policy(self) -> None:
        config = SetupConfig(
            host="agent-vm",
            username="agent",
            system_type="server_dev",
            notify_specs=[["webhook", "https://hooks.example.com/event"]],
            notification_strict_https=True,
        )

        output = io.StringIO()
        with redirect_stdout(output):
            print_setup_summary(config)

        self.assertIn("strict HTTPS", output.getvalue())

    def test_setup_summary_distinguishes_http_and_https_notification_targets(self) -> None:
        for strict, ca_file, tls_label in (
            (True, "/etc/basaltwater/example-ca.pem", "strict HTTPS with additional CA trust"),
            (False, None, "HTTPS certificate verification disabled"),
        ):
            with self.subTest(strict=strict):
                config = SetupConfig(
                    host="agent-vm", username="agent", system_type="server_dev",
                    notify_specs=[
                        ["webhook", "http://legacy.example/event"],
                        ["webhook", "https://hooks.example/event"],
                    ],
                    notification_strict_https=strict,
                    notification_ca_file=ca_file,
                )
                with redirect_stdout(io.StringIO()) as output:
                    print_setup_summary(config)
                rendered = output.getvalue()
                self.assertIn("Notifications: 2 target(s) (level: normal)\n", rendered)
                self.assertIn("webhook: http://legacy.example (unencrypted HTTP)\n", rendered)
                self.assertIn(f"webhook: https://hooks.example ({tls_label})\n", rendered)

    def test_setup_summary_shows_default_self_signed_and_lan_panel_labels(self) -> None:
        token = "a" * 43
        config = SetupConfig(
            host="agent-vm",
            username="agent",
            system_type="server_dev",
            notify_specs=[
                ["webhook", "https://hooks.example/event"],
                ["webhook", f"https://192.168.0.44/api/v1/notifications#{token}"],
            ],
        )
        with redirect_stdout(io.StringIO()) as output:
            print_setup_summary(config)
        rendered = output.getvalue()
        self.assertIn("webhook: https://hooks.example (HTTPS; trusts valid self-signed certificates)\n", rendered)
        self.assertIn(
            "web-panel: https://192.168.0.44 (HTTPS; auto-enrolls LAN panel CA or trusts valid self-signed)\n",
            rendered,
        )
        self.assertNotIn(token, rendered)

    def test_summary_identifies_trust_boundaries(self) -> None:
        config = SetupConfig(host="vm.example", username="agent", system_type="server_lite",
                             is_build_server=True, enable_samba=True, access_sources=["192.0.2.0/24"],
                             samba_sources=["198.51.100.8"], enable_github_runner=True,
                             ci_repositories=["example/a", "example/b"], ci_allowed_users=["alice"])
        with redirect_stdout(io.StringIO()) as output:
            print_setup_summary(config)
        rendered = output.getvalue()
        self.assertIn("SMB TCP 445 sources: 192.0.2.0/24, 198.51.100.8", rendered)
        self.assertIn("cannot narrow", rendered)
        self.assertIn("persistent account", rendered)
        self.assertIn("general builder", rendered)

    def test_source_exceptions_and_backup_permissions_are_visible(self) -> None:
        config = SetupConfig(host="vm.example", username="agent", system_type="server_web",
                             machine_type="unprivileged", enable_cloudflare=True, cloudflare_allow_direct=True,
                             access_sources=["192.0.2.0/24"],
                             backup_specs=[["/srv/site", "/srv/versions", "daily", "keep=3"]])
        with redirect_stdout(io.StringIO()) as output:
            print_setup_summary(config)
        rendered = output.getvalue()
        self.assertIn("TCP 80 and 443 beyond", rendered)
        self.assertIn("Enforce ingress upstream", rendered)
        self.assertIn("Restore points share hard links", rendered)
        self.assertNotIn("Mirror permissions", rendered)

    def test_setup_summary_warns_only_for_an_enabled_http_panel(self) -> None:
        for port, tls, remove, warns in (
            (80, False, False, True),
            (443, True, False, False),
            (80, False, True, False),
            (None, False, False, False),
        ):
            with self.subTest(port=port, tls=tls, remove=remove):
                config = SetupConfig(
                    host="localhost", username="agent", system_type="server_dev",
                    web_panel_port=port, enable_ssl=tls, disable_web_panel=remove,
                    dry_run=True,
                )
                with redirect_stdout(io.StringIO()) as output:
                    print_setup_summary(config)
                rendered = output.getvalue()
                self.assertEqual("Warning: Web panel HTTP" in rendered, warns)
                if warns:
                    self.assertIn("integrated approvals without encryption", rendered)
                    self.assertIn("localhost or a restricted homelab", rendered)
                    self.assertIn("Add --ssl for HTTPS", rendered)

    def test_setup_summary_makes_global_exposure_visible(self) -> None:
        config = SetupConfig(
            host="agent-vm",
            username="agent",
            system_type="workstation_dev",
            enable_rdp=True,
        )

        output = io.StringIO()
        with redirect_stdout(output):
            print_setup_summary(config)

        rendered = output.getvalue()
        self.assertIn("RDP bind address: 0.0.0.0", rendered)
        self.assertIn("RDP allowed sources: global (rate-limited", rendered)
        self.assertIn("RDP enabled channels: dynamic-resize, clipboard", rendered)
        self.assertIn("RDP maximum sessions: 1", rendered)
        self.assertIn("RDP disconnected session retention: unlimited", rendered)
        self.assertIn("RDP idle disconnect: disabled", rendered)

    def test_setup_summary_shows_restricted_sources_and_opt_in_channels(self) -> None:
        config = SetupConfig(
            host="agent-vm",
            username="agent",
            system_type="workstation_dev",
            enable_rdp=True,
            rdp_bind_address="10.0.0.25",
            rdp_allowed_sources=["10.0.0.0/24", "100.64.0.0/10"],
            rdp_clipboard=False,
            rdp_drive_redirection=True,
            rdp_audio=True,
            rdp_idle_timeout=14400,
        )

        output = io.StringIO()
        with redirect_stdout(output):
            print_setup_summary(config)

        rendered = output.getvalue()
        self.assertIn("RDP bind address: 10.0.0.25", rendered)
        self.assertIn("RDP allowed sources: 10.0.0.0/24, 100.64.0.0/10", rendered)
        self.assertIn("RDP enabled channels: dynamic-resize, drive/device, audio", rendered)
        self.assertIn("RDP maximum sessions: 1", rendered)
        self.assertIn("RDP disconnected session retention: unlimited", rendered)
        self.assertIn("RDP idle disconnect: 14400 seconds", rendered)

    def test_setup_summary_identifies_the_inferred_t3_lan(self) -> None:
        config = SetupConfig(
            "192.168.1.61", "agent", "agent_vm_lite", agent_tools=["codex"],
            web_interfaces=["t3code"], web_interface_lan=True, web_interface_sources=["10.0.0.42"],
        )
        output = io.StringIO()
        with redirect_stdout(output):
            print_setup_summary(config)

        rendered = output.getvalue()
        self.assertIn("Web interface LAN: 192.168.1.0/24", rendered)
        self.assertIn("T3 HTTPS gateway: 192.168.1.0/24, 10.0.0.42", rendered)
        self.assertNotIn("General access sources:", rendered)

    def test_setup_summary_shows_t3_sources_and_backup_jobs(self) -> None:
        config = SetupConfig(
            host="agent-vm",
            username="agent",
            system_type="server_dev",
            agent_tools=["codex"],
            web_interfaces=["t3code"],
            web_interface_sources=["192.168.0.0/24"],
            backup_specs=[["/srv/workspace", "/srv/backups/workspace", "daily"]],
        )

        output = io.StringIO()
        with redirect_stdout(output):
            print_setup_summary(config)

        rendered = output.getvalue()
        self.assertIn("Web interface sources: 192.168.0.0/24", rendered)
        self.assertIn("T3 HTTPS gateway: 192.168.0.0/24", rendered)
        self.assertNotIn("Warning: Direct T3", rendered)
        self.assertIn("Backup Jobs: 1 job(s)", rendered)
        self.assertIn("Restrict destination parents", rendered)
        self.assertIn("/srv/workspace → /srv/backups/workspace (daily)", rendered)

    def test_access_summary_lists_web_interfaces_and_services(self) -> None:
        config = SetupConfig(
            host="192.168.0.41",
            username="agent",
            system_type="server_web",
            agent_tools=["codex"],
            web_interfaces=["t3code"],
            web_interface_sources=["192.168.0.0/24"],
            device_pairing_providers=["t3code"],
            gogs=["git.example.com:3000", "/srv/gogs"],
            antistatic_server="lobby.example.com",
            antistatic_db=":8081",
            enable_rdp=True,
            enable_samba=True,
        )

        output = io.StringIO()
        with redirect_stdout(output):
            print_service_access_summary(
                config,
                remote_access_details={
                    "t3code": "https://192.168.0.41:8444/",
                    "t3code-pairing": "https://192.168.0.41:8445/",
                },
            )

        rendered = output.getvalue()
        self.assertIn(
            "T3 Code: https://192.168.0.41:8444/ — coding workspace",
            rendered,
        )
        self.assertIn(
            "Standalone T3 Code pairing: https://192.168.0.41:8445/ — protected device enrollment",
            rendered,
        )
        self.assertIn("SSH: ssh agent@192.168.0.41 — shell access", rendered)
        self.assertNotIn("http://192.168.0.41:3773/", rendered)
        self.assertNotIn("http://192.168.0.41:3774/", rendered)
        self.assertNotIn("compatibility", rendered)
        self.assertNotIn("0.0.0.0", rendered)
        self.assertIn("Gogs web: http://git.example.com:3000/", rendered)
        self.assertIn("Gogs Git over SSH: git@git.example.com", rendered)
        self.assertIn("Git access", rendered)
        self.assertIn("Antistatic lobby: http://lobby.example.com/", rendered)
        self.assertIn("Antistatic DB: http://192.168.0.41:8081/", rendered)
        self.assertIn("RDP: 192.168.0.41:3389", rendered)
        self.assertIn("Samba/SMB: //192.168.0.41", rendered)

    def test_access_summary_links_to_t3_pairing_on_the_main_https_panel(self) -> None:
        config = SetupConfig(
            host="agent-vm", username="agent", system_type="server_dev",
            agent_tools=["codex"], web_interfaces=["t3code"],
            web_panel_port=9443, enable_ssl=True, disable_device_pairing=True,
        )
        with redirect_stdout(io.StringIO()) as output:
            print_service_access_summary(config)
        rendered = output.getvalue()
        self.assertIn("T3 Code pairing: https://agent-vm:9443/t3/devices — use the web panel login", rendered)
        self.assertNotIn("Standalone T3 Code pairing", rendered)

    def test_access_summary_uses_gogs_tls_port(self) -> None:
        config = SetupConfig(
            host="10.23.0.40",
            username="gitadmin",
            system_type="server_web",
            gogs=[":3000", "/srv/gogs"],
            gogs_sources=["192.168.0.0/24"],
            enable_ssl=True,
        )

        output = io.StringIO()
        with redirect_stdout(output):
            print_service_access_summary(config)

        rendered = output.getvalue()
        self.assertIn("Web server: http://10.23.0.40/", rendered)
        self.assertIn("Gogs web: https://10.23.0.40:3000/", rendered)
        self.assertNotIn("Gogs web: https://10.23.0.40/", rendered)

    def test_proxmox_access_summary_advertises_the_existing_root_account(self) -> None:
        config = SetupConfig(host="10.23.0.10", username="developer", system_type="server_proxmox")
        with redirect_stdout(io.StringIO()) as output:
            print_service_access_summary(config)
        self.assertIn("SSH: ssh root@10.23.0.10", output.getvalue())
        self.assertNotIn("ssh developer@", output.getvalue())

    def test_access_summary_omits_cloudflare_backend_port(self) -> None:
        config = SetupConfig(
            host="10.23.0.40",
            username="gitadmin",
            system_type="server_web",
            gogs=["git.example.test:3000", "/srv/gogs"],
            enable_cloudflare=True,
        )

        output = io.StringIO()
        with redirect_stdout(output):
            print_service_access_summary(config)

        rendered = output.getvalue()
        self.assertIn("Gogs web: https://git.example.test/", rendered)
        self.assertNotIn("git.example.test:3000", rendered)

    def test_ipv6_only_generic_source_does_not_publish_ipv4_only_gogs(self) -> None:
        config = SetupConfig(
            host="10.23.0.40",
            username="gitadmin",
            system_type="server_web",
            gogs=[":3000", "/srv/gogs"],
            access_sources=["fc00::/7"],
        )

        output = io.StringIO()
        with redirect_stdout(output):
            print_service_access_summary(config)

        self.assertIn("Gogs web: http://127.0.0.1:3000/", output.getvalue())

    def test_hostless_antistatic_remains_http_when_ssl_is_for_gogs(self) -> None:
        config = SetupConfig(
            host="10.23.0.40",
            username="gitadmin",
            system_type="server_web",
            gogs=[":3000", "/srv/gogs"],
            gogs_sources=["192.168.0.0/24"],
            antistatic_server=":8080",
            antistatic_db=":8081",
            enable_ssl=True,
        )

        output = io.StringIO()
        with redirect_stdout(output):
            print_service_access_summary(config)

        rendered = output.getvalue()
        self.assertIn("Antistatic lobby: http://10.23.0.40:8080/", rendered)
        self.assertIn("Antistatic DB: http://10.23.0.40:8081/", rendered)

    def test_access_summary_marks_loopback_web_interfaces(self) -> None:
        config = SetupConfig(
            host="agent-vm",
            username="agent",
            system_type="server_dev",
            agent_tools=["codex"],
            web_interfaces=["t3code"],
        )

        output = io.StringIO()
        with redirect_stdout(output):
            print_service_access_summary(
                config,
                remote_access_details={"t3code": "https://agent-vm:8444/"},
            )

        rendered = output.getvalue()
        self.assertIn("T3 Code: https://agent-vm:8444/ — coding workspace", rendered)
        self.assertNotIn("http://127.0.0.1:3773/", rendered)
        self.assertNotIn("compatibility", rendered)
        self.assertNotIn("0.0.0.0", rendered)
        self.assertIn(
            "T3 Code pairing: basaltw agent web pair agent-vm agent",
            rendered,
        )

    def test_access_summary_lists_managed_godot_https_origin(self) -> None:
        config = SetupConfig(
            host="192.168.0.42",
            username="agent",
            system_type="agent_vm",
            godot_bundles=["web"],
        )

        output = io.StringIO()
        with redirect_stdout(output):
            print_service_access_summary(config)

        rendered = output.getvalue()
        self.assertIn(
            "Godot web exports: https://192.168.0.42:8443/sites/agent/",
            rendered,
        )
        self.assertIn("basaltwater-web publish site --profile godot", rendered)

    def test_access_summary_lists_syncthing_admin_and_device_id(self) -> None:
        device_id = (
            "BJ5ID3D-3BL2IM7-KPTHNB3-LI3SO5N-"
            "KDCFYJN-Z4HKBUQ-AIANLCB-LJOJXAT"
        )
        config = SetupConfig(
            host="fileserver",
            username="admin",
            system_type="server_lite",
            enable_syncthing=True,
        )

        output = io.StringIO()
        with redirect_stdout(output):
            print_service_access_summary(
                config,
                remote_access_details={
                    "syncthing-admin": "https://fileserver:8446/",
                    "syncthing-device-id": device_id,
                },
            )

        rendered = output.getvalue()
        self.assertIn(
            "Syncthing admin: https://fileserver:8446/ "
            "— authenticated administration",
            rendered,
        )
        self.assertIn(
            f"Syncthing device ID: {device_id} — share with trusted peers",
            rendered,
        )

    def test_access_summary_does_not_leak_stale_syncthing_details(self) -> None:
        config = SetupConfig(
            host="fileserver",
            username="admin",
            system_type="server_lite",
            enable_syncthing=False,
        )

        output = io.StringIO()
        with redirect_stdout(output):
            print_service_access_summary(
                config,
                remote_access_details={
                    "syncthing-admin": "https://fileserver:8446/",
                    "syncthing-device-id": (
                        "BJ5ID3D-3BL2IM7-KPTHNB3-LI3SO5N-"
                        "KDCFYJN-Z4HKBUQ-AIANLCB-LJOJXAT"
                    ),
                },
            )

        self.assertNotIn("Syncthing", output.getvalue())


if __name__ == "__main__":
    unittest.main()
