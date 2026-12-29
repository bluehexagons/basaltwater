"""Tests for generic inbound access-source filtering."""

from __future__ import annotations

import json
import os
import shlex
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import unquote

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from lib.arg_parser import create_setup_argument_parser
from lib.config import SetupConfig
from lib.cache import load_setup_command, merge_setup_configs, save_setup_command
from lib.setup_rules.storage import validate_samba_settings
from lib.setup_rules.web_access import validate_web_interface_settings
from plugins.proxmox import build_server_proxmox_steps
from plugins.server import build_server_steps
from security.security_steps import (
    configure_firewall,
    configure_firewall_web,
    configure_firewall_ssh_only,
    configure_proxmox_management_firewall,
)
from smb.samba_steps import configure_samba_firewall
from web.gogs_steps import generate_gogs_app_ini


class TestAccessSourceConfig(unittest.TestCase):
    def test_server_lite_applies_ssh_only_selection_and_clearing(self) -> None:
        for settings in ({"ssh_access_sources": ["192.0.2.12"]}, {"clear_ssh_access_sources": True}):
            with self.subTest(settings=settings):
                config = SetupConfig(host="host.example.test", username="admin", system_type="server_lite", **settings)
                self.assertIn(configure_firewall_ssh_only, [step for _name, step in build_server_steps(config)])

    def test_unsupported_profiles_refuse_ssh_only_source_options(self) -> None:
        for profile in ("server_proxmox", "server_wsl"):
            for settings in ({"ssh_access_sources": ["192.0.2.12"]}, {"clear_ssh_access_sources": True}):
                with self.subTest(profile=profile, settings=settings):
                    with self.assertRaisesRegex(ValueError, "does not support --ssh-access-source"):
                        SetupConfig(host="localhost", username="admin", system_type=profile, **settings)

    def test_ssh_sources_cli_saved_remote_and_command_round_trips(self) -> None:
        parser = create_setup_argument_parser("test")
        config = SetupConfig.from_args(parser.parse_args([
            "host.example.test", "--ssh-access-source", "192.0.2.42/24",
            "--ssh-access-source", "2001:db8::5",
        ]), "server_web")
        expected = ["192.0.2.0/24", "2001:db8::5"]
        self.assertEqual(config.ssh_access_sources, expected)
        self.assertEqual(config.effective_access_sources(), [])
        remote_parser = create_setup_argument_parser("remote", for_remote=True)
        remote_args = remote_parser.parse_args(shlex.split(" ".join(config.to_remote_args())))
        remote_args.host = config.host
        remote_args.username = config.username
        remote = SetupConfig.from_args(remote_args, config.system_type)
        self.assertEqual(remote.effective_ssh_sources(), expected)
        import basaltwater
        cli, _, _ = basaltwater.create_basaltwater_parser()
        replay = cli.parse_args(shlex.split(" ".join(config.to_setup_command()))[1:])
        self.assertEqual(replay.ssh_access_sources, expected)
        with tempfile.TemporaryDirectory() as directory, patch(
            "lib.cache.get_setup_cache_dir", return_value=directory,
        ):
            save_setup_command(config)
            saved = load_setup_command(config.host)
        self.assertIsNotNone(saved)
        self.assertEqual(saved.ssh_access_sources, expected)

    def test_ssh_patch_replace_clear_and_preserve(self) -> None:
        def config(**kwargs: object) -> SetupConfig:
            return SetupConfig(host="host.example.test", username="admin",
                               system_type="server_web", **kwargs)
        original = config(access_sources=["10.0.0.0/8"],
                          ssh_access_sources=["192.0.2.1"])
        unchanged = merge_setup_configs(original, config())
        self.assertEqual(unchanged.ssh_access_sources, ["192.0.2.1"])
        replaced = merge_setup_configs(original, config(ssh_access_sources=["192.0.2.2"]))
        self.assertEqual(replaced.effective_ssh_sources(), ["10.0.0.0/8", "192.0.2.2"])
        cleared = merge_setup_configs(replaced, config(clear_ssh_access_sources=True))
        self.assertIsNone(cleared.ssh_access_sources)
        self.assertEqual(cleared.effective_ssh_sources(), ["10.0.0.0/8"])
        self.assertIn("--no-ssh-access-source", cleared.to_remote_args())
        self.assertIn("--no-ssh-access-source", cleared.to_setup_command())
        remote_parser = create_setup_argument_parser("remote", for_remote=True)
        remote_args = remote_parser.parse_args(shlex.split(" ".join(cleared.to_remote_args())))
        remote_args.host = cleared.host
        remote_args.username = cleared.username
        remote = SetupConfig.from_args(remote_args, cleared.system_type)
        self.assertIsNone(remote.ssh_access_sources)
        self.assertTrue(remote.clear_ssh_access_sources)
        saved = SetupConfig.from_dict(cleared.host, cleared.system_type, cleared.to_dict())
        self.assertIsNone(saved.ssh_access_sources)
        self.assertTrue(saved.clear_ssh_access_sources)
        self.assertTrue(merge_setup_configs(cleared, config()).clear_ssh_access_sources)
        self.assertFalse(merge_setup_configs(cleared, original).clear_ssh_access_sources)
        preserved = merge_setup_configs(original, config(clear_ssh_access_sources=True),
                                        preserve_keys={"ssh_access_sources"})
        self.assertEqual(preserved.ssh_access_sources, original.ssh_access_sources)

    def test_ssh_sources_validate_saved_and_cli_values(self) -> None:
        for value in (["example.com"], ["192.0.2.1; true"], ["2001:db8::/129"],
                      "192.0.2.1", [42]):
            with self.subTest(value=value), self.assertRaises(ValueError):
                SetupConfig.from_dict("host.example.test", "server_web",
                                      {"username": "admin", "ssh_access_sources": value})
        parser = create_setup_argument_parser("test")
        with self.assertRaises(ValueError):
            SetupConfig.from_args(parser.parse_args([
                "host.example.test", "--ssh-access-source", "not-an-ip",
            ]), "server_web")

    def test_parser_accepts_multiple_values_and_repeated_flags(self) -> None:
        parser = create_setup_argument_parser("test")

        args = parser.parse_args(
            [
                "host.example.test",
                "--access-source",
                "192.168.1.0/24",
                "10.0.0.5",
                "--access-source",
                "2001:db8::10",
                "--lan-access",
            ]
        )

        self.assertEqual(
            args.access_sources,
            ["192.168.1.0/24", "10.0.0.5", "2001:db8::10"],
        )
        self.assertTrue(args.lan_access)

    def test_lan_and_service_sources_are_combined_and_deduplicated(self) -> None:
        config = SetupConfig(
            host="192.168.1.42",
            username="admin",
            system_type="workstation_dev",
            lan_access=True,
            access_sources=["192.168.1.42/24", "203.0.113.10"],
            rdp_allowed_sources=["10.0.0.0/8", "198.51.100.0/24"],
            web_interface_sources=["172.16.0.0/12", "198.51.100.20"],
            gogs_sources=["192.168.0.0/16", "198.51.100.30"],
            samba_sources=["10.10.0.0/16", "198.51.100.40"],
            ssh_access_sources=["192.168.1.20/24", "2001:db8::5"],
        )

        self.assertEqual(
            config.effective_access_sources(),
            ["192.168.1.0/24", "203.0.113.10"],
        )
        self.assertEqual(
            config.effective_rdp_sources(),
            [
                "192.168.1.0/24",
                "203.0.113.10",
                "10.0.0.0/8",
                "198.51.100.0/24",
            ],
        )
        self.assertEqual(config.effective_web_interface_sources()[-1], "198.51.100.20")
        self.assertEqual(config.effective_gogs_sources()[-1], "198.51.100.30")
        self.assertEqual(config.effective_samba_sources()[-1], "198.51.100.40")
        self.assertEqual(config.effective_ssh_sources(),
                         ["192.168.1.0/24", "203.0.113.10", "2001:db8::5"])

    def test_joined_machine_admits_its_tailnet_in_every_source_limit(self) -> None:
        lan, tailnet = ["192.0.2.0/24"], ["100.64.0.0/10", "fd7a:115c:a1e0::/48"]
        for field, effective in (
            ("access_sources", "effective_access_sources"), ("ssh_access_sources", "effective_ssh_sources"),
            ("rdp_allowed_sources", "effective_rdp_sources"), ("web_interface_sources", "effective_web_interface_sources"),
            ("gogs_sources", "effective_gogs_sources"), ("samba_sources", "effective_samba_sources"),
        ):
            for joined in (True, False, None):
                with self.subTest(field=field, joined=joined):
                    config = SetupConfig("192.0.2.5", "agent", "agent_vm_lite", tailscale=joined, **{field: lan})
                    self.assertEqual(lan + tailnet if joined else lan, getattr(config, effective)())
                    self.assertEqual(lan, getattr(config, field))
        # Without a limit there is nothing to extend.
        self.assertEqual([], SetupConfig("192.0.2.5", "agent", "agent_vm_lite", tailscale=True).effective_access_sources())

    def test_lan_access_covers_common_private_ipv4_blocks(self) -> None:
        for host, expected in (
            ("10.20.30.40", "10.20.30.0/24"),
            ("172.20.8.9", "172.20.8.0/24"),
            ("192.168.68.25", "192.168.68.0/24"),
        ):
            with self.subTest(host=host):
                config = SetupConfig(
                    host=host,
                    username="admin",
                    system_type="server_lite",
                    lan_access=True,
                )

                self.assertEqual(config.effective_access_sources(), [expected])

    def test_lan_access_honors_explicit_static_prefixes(self) -> None:
        config = SetupConfig(
            host="203.0.113.10",
            username="admin",
            system_type="server_lite",
            static_ipv4="10.20.30.40/20",
            static_ipv6="fd12:3456:789a:1::10/60",
            lan_access=True,
        )

        self.assertEqual(
            config.effective_access_sources(),
            ["10.20.16.0/20", "fd12:3456:789a::/60"],
        )

    def test_lan_access_never_expands_an_explicit_prefix_beyond_private_space(
        self,
    ) -> None:
        config = SetupConfig(
            host="203.0.113.10",
            username="admin",
            system_type="server_lite",
            static_ipv4="192.168.1.10/15",
            static_ipv6="fd12:3456::10/6",
            lan_access=True,
        )

        self.assertEqual(
            config.effective_access_sources(),
            ["192.168.0.0/16", "fc00::/7"],
        )

    def test_lan_access_infers_ula_prefix(self) -> None:
        config = SetupConfig(
            host="fd12:3456:789a:1::10",
            username="admin",
            system_type="server_lite",
            lan_access=True,
        )

        self.assertEqual(
            config.effective_access_sources(),
            ["fd12:3456:789a:1::/64"],
        )

    @patch("lib.config.socket.getaddrinfo")
    def test_lan_access_infers_private_network_from_hostname(self, mock_resolve) -> None:
        mock_resolve.return_value = [
            (
                2,
                1,
                6,
                "",
                ("192.168.50.12", 0),
            )
        ]
        config = SetupConfig(
            host="agent-lan-resolution.example.test",
            username="admin",
            system_type="server_lite",
            lan_access=True,
        )

        self.assertEqual(
            config.effective_access_sources(),
            ["192.168.50.0/24"],
        )

    def test_remote_args_expand_lan_access_to_inferred_sources(self) -> None:
        config = SetupConfig(
            host="10.20.30.40",
            username="admin",
            system_type="server_lite",
            lan_access=True,
            access_sources=["100.64.0.0/10"],
        )

        remote_args = config.to_remote_args()

        self.assertNotIn("--lan-access", remote_args)
        self.assertIn("--access-source 10.20.30.0/24", remote_args)
        self.assertIn("--access-source 100.64.0.0/10", remote_args)
        self.assertIn("--lan-access", config.to_setup_command())

    def test_clearing_custom_sources_retains_expanded_lan_access(self) -> None:
        config = SetupConfig(
            host="10.20.30.40",
            username="admin",
            system_type="server_lite",
            lan_access=True,
            clear_access_sources=True,
        )

        remote_args = config.to_remote_args()

        self.assertIn("--access-source 10.20.30.0/24", remote_args)
        self.assertNotIn("--no-access-source", remote_args)
        self.assertIn("--no-access-source", config.to_setup_command())

    def test_lan_access_requires_an_inferable_private_target(self) -> None:
        config = SetupConfig(
            host="203.0.113.10",
            username="admin",
            system_type="server_lite",
            lan_access=True,
        )

        with self.assertRaisesRegex(
            ValueError,
            "could not infer a private target subnet",
        ):
            config.to_remote_args()

    def test_samba_source_and_metadata_cache_round_trip(self) -> None:
        parser = create_setup_argument_parser("test")
        args = parser.parse_args(
            [
                "host.example.test",
                "--samba",
                "--samba-source",
                "192.168.10.0/24",
                "--samba-metadata-cache",
                "/srv/ssd/samba-cache",
            ]
        )

        config = SetupConfig.from_args(args, "server_lite")

        self.assertEqual(config.samba_sources, ["192.168.10.0/24"])
        self.assertEqual(config.samba_metadata_cache, "/srv/ssd/samba-cache")
        self.assertIn("--samba-source 192.168.10.0/24", config.to_remote_args())
        self.assertIn(
            "--samba-metadata-cache /srv/ssd/samba-cache",
            config.to_remote_args(),
        )

    def test_samba_specific_options_require_samba(self) -> None:
        with self.assertRaisesRegex(ValueError, "--samba-source requires --samba"):
            validate_samba_settings(
                SetupConfig(
                    host="host.example.test",
                    username="admin",
                    system_type="server_lite",
                    samba_sources=["192.168.1.0/24"],
                )
            )

        with self.assertRaisesRegex(
            ValueError,
            "--samba-metadata-cache requires --samba",
        ):
            validate_samba_settings(
                SetupConfig(
                    host="host.example.test",
                    username="admin",
                    system_type="server_lite",
                    samba_metadata_cache="/srv/ssd/samba-cache",
                )
            )

    def test_samba_metadata_cache_must_not_overlap_share(self) -> None:
        with self.assertRaisesRegex(ValueError, "must not overlap share path"):
            validate_samba_settings(
                SetupConfig(
                    host="host.example.test",
                    username="admin",
                    system_type="server_lite",
                    enable_samba=True,
                    samba_metadata_cache="/srv/data/cache",
                    samba_shares=[
                        ["write", "data", "/srv/data", "alice:secret"]
                    ],
                )
            )

    def test_generic_source_keeps_loopback_web_bind(self) -> None:
        config = SetupConfig(
            host="host.example.test",
            username="admin",
            system_type="agent_vm",
            web_interfaces=["t3code"],
            install_codex=True,
            access_sources=["192.168.1.0/24"],
        )

        validate_web_interface_settings(config)

        self.assertEqual(config.web_interface_host, "127.0.0.1")

    def test_generic_sources_use_network_value_validation(self) -> None:
        config = SetupConfig(
            host="host.example.test",
            username="admin",
            system_type="server_lite",
            access_sources=["not-a-network"],
        )

        with self.assertRaisesRegex(ValueError, "Invalid access source"):
            validate_web_interface_settings(config)

    def test_web_interface_lan_resolves_only_web_grants_before_remote_setup(self) -> None:
        parser = create_setup_argument_parser("test")
        args = parser.parse_args([
            "192.168.50.10", "agent", "--codex", "--web-interface", "t3code", "--web-interface-lan",
        ])
        config = SetupConfig.from_args(args, "agent_vm_lite")
        validate_web_interface_settings(config)
        self.assertTrue(config.publish_t3_https)
        self.assertEqual(config.web_interface_host, "127.0.0.1")
        self.assertIsNone(config.web_interface_sources)
        self.assertIn("--web-interface-lan", config.to_setup_command())
        self.assertNotIn("--web-interface-source", " ".join(config.to_setup_command()))

        remote = config.to_remote_args()
        self.assertIn("--web-interface-source 192.168.50.0/24", remote)
        self.assertNotIn("--web-interface-lan", remote)
        self.assertNotIn("--lan-access", remote)
        target_args = create_setup_argument_parser("target", for_remote=True).parse_args(shlex.split(" ".join(remote)))
        target_args.host = "localhost"
        target = SetupConfig.from_args(target_args, config.system_type)
        for selected in (config, target):
            self.assertEqual(selected.effective_web_interface_sources(), ["192.168.50.0/24"])
            self.assertEqual(selected.effective_web_port_sources(8443), ["192.168.50.0/24"])
            self.assertEqual(selected.effective_web_port_sources(8080), [])
            self.assertEqual(selected.effective_access_sources(), [])
            self.assertEqual(selected.effective_ssh_sources(), [])
            self.assertEqual(selected.effective_rdp_sources(), [])
            self.assertEqual(selected.effective_samba_sources(), [])

    def test_web_lan_prefers_declared_prefixes_and_combines_with_selected_clients(self) -> None:
        config = SetupConfig(
            "10.0.0.20", "agent", "agent_vm", web_interfaces=["t3code"], agent_tools=["codex"],
            web_interface_lan=True, static_ipv4="10.0.0.20/28", static_ipv6="fd00:1::10/68",
            access_sources=["192.168.50.42"], web_interface_sources=["10.0.0.16/28", "172.16.1.22"],
        )
        validate_web_interface_settings(config)
        self.assertEqual(config.effective_web_interface_sources(),
                         ["192.168.50.42", "10.0.0.16/28", "fd00:1::/68", "172.16.1.22"])
        self.assertEqual(config.effective_ssh_sources(), ["192.168.50.42"])
        self.assertEqual(config.to_remote_args().count("--web-interface-source 10.0.0.16/28"), 1)
        self.assertNotIn("--web-interface-source 10.0.0.0/24", config.to_remote_args())

    def test_web_lan_requires_a_web_interface_and_a_private_target(self) -> None:
        config = SetupConfig("203.0.113.30", "agent", "agent_vm", web_interface_lan=True, agent_tools=["codex"])
        with self.assertRaisesRegex(ValueError, "--web-interface-lan requires --web-interface"):
            validate_web_interface_settings(config)
        config = SetupConfig(
            "203.0.113.30", "agent", "agent_vm", web_interfaces=["t3code"], agent_tools=["codex"],
            web_interface_lan=True, web_interface_sources=["192.168.1.42"],
        )
        for operation in (lambda: validate_web_interface_settings(config), config.to_remote_args):
            with self.assertRaisesRegex(ValueError, "--web-interface-lan could not infer.*--web-interface-source"):
                operation()
        with self.assertRaisesRegex(ValueError, "web_interface_lan must be a boolean"):
            SetupConfig.from_dict(config.host, config.system_type, {**config.to_dict(), "web_interface_lan": "false"})

    def test_web_lan_opt_out_closes_the_last_direct_bind_and_reconciles_the_ca_port(self) -> None:
        config = SetupConfig(
            "192.168.1.8", "agent", "server_lite", web_interfaces=["t3code"], agent_tools=["codex"],
            web_interface_lan=False, web_interface_host="0.0.0.0",
        )
        validate_web_interface_settings(config)
        self.assertEqual(config.web_interface_host, "127.0.0.1")
        self.assertEqual(config.effective_web_interface_sources(), [])
        self.assertIn("--no-web-interface-lan", config.to_remote_args())
        self.assertIn(configure_firewall, [step for _name, step in build_server_steps(config)])

    def test_clearing_final_web_sources_rebinds_saved_wildcard_to_loopback(self) -> None:
        for wildcard, loopback in (("0.0.0.0", "127.0.0.1"), ("::", "::1")):
            with self.subTest(wildcard=wildcard):
                old = SetupConfig(
                    host="host.example.test", username="admin", system_type="agent_vm",
                    web_interfaces=["t3code"], install_codex=True, web_interface_host=wildcard,
                    web_interface_sources=["192.168.1.0/24"],
                )
                model = old.to_dict()
                model["clear_web_interface_sources"] = True
                cleared = SetupConfig.from_dict(old.host, old.system_type, model)
                validate_web_interface_settings(cleared)
                self.assertEqual(cleared.effective_web_interface_sources(), [])
                self.assertEqual(cleared.web_interface_host, loopback)

    def test_no_lan_access_round_trips_as_explicit_reconciliation(self) -> None:
        parser = create_setup_argument_parser("test")
        args = parser.parse_args(["host.example.test", "--no-lan-access"])

        config = SetupConfig.from_args(args, "server_lite")

        self.assertFalse(config.lan_access)
        self.assertTrue(config.clear_lan_access)
        self.assertIn("--no-lan-access", config.to_remote_args())


class TestGenericUfwFiltering(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("lib.machine_state.detect_machine_type", return_value="vm"))
        self.enterContext(patch("security.security_steps.verify_live_ufw_ingress"))
        self.enterContext(patch("smb.samba_steps.verify_live_ufw_ingress"))
        # Individual peer-policy tests supply their own connection context.
        self.enterContext(patch.dict(os.environ, {"SSH_CONNECTION": ""}))

    @patch.dict(os.environ, {"SSH_CONNECTION": "2001:db8::5 12345 2001:db8::10 22"})
    @patch("security.security_steps.run")
    def test_activation_pruning_retains_ssh_only_ipv6_rule(self, mock_run) -> None:
        def run(command: str, **_kwargs: object) -> SimpleNamespace:
            if command.startswith("ufw status 2>"):
                return SimpleNamespace(returncode=1, stdout="")
            output = "Status: active\n"
            if command == "ufw status verbose":
                output += "Default: deny (incoming)\n80/tcp ALLOW IN Anywhere\n"
            if command == "ufw status numbered":
                output += ("[ 1] 22/tcp (v6) ALLOW IN 2001:db8::5 "
                           "# basaltwater SSH trusted source 2001:db8::5\n"
                           "[ 2] 80/tcp ALLOW IN Anywhere # basaltwater web TCP 80\n")
            return SimpleNamespace(returncode=0, stdout=output)
        mock_run.side_effect = run
        configure_firewall_web(SetupConfig(
            host="host.example.test", username="admin", system_type="server_web",
            ssh_access_sources=["2001:db8::5"], web_ports=[80],
        ))
        commands = [call.args[0] for call in mock_run.call_args_list]
        self.assertIn("ufw --force enable", commands)
        self.assertNotIn("ufw --force delete 1", commands)
        self.assertNotIn("ufw --force delete 2", commands)

    @patch.dict(os.environ, {"SSH_CONNECTION": "192.0.2.5 12345 192.0.2.10 22"})
    @patch("security.security_steps.run")
    def test_ssh_only_controller_bypasses_limit_and_keeps_public_web(self, mock_run) -> None:
        def run(command: str, **_kwargs: object) -> SimpleNamespace:
            output = "Status: active\n"
            if command == "ufw status verbose":
                output += ("Default: deny (incoming)\n"
                           "80/tcp ALLOW IN Anywhere\n443/tcp ALLOW IN Anywhere\n")
            return SimpleNamespace(returncode=0, stdout=output)
        mock_run.side_effect = run
        config = SetupConfig(host="host.example.test", username="admin",
                             system_type="server_web", ssh_access_sources=["192.0.2.5"],
                             web_ports=[80, 443])
        configure_firewall_web(config)
        commands = [call.args[0] for call in mock_run.call_args_list]
        trusted = ("ufw allow from 192.0.2.5 to any port 22 proto tcp "
                   "comment 'basaltwater SSH trusted source 192.0.2.5'")
        self.assertIn(trusted, commands)
        self.assertLess(commands.index(trusted), commands.index("ufw delete limit ssh"))
        self.assertNotIn("ufw limit ssh", commands)
        for port in (80, 443):
            self.assertIn(f"ufw allow {port}/tcp comment 'basaltwater web TCP {port}'", commands)
            self.assertNotIn(f"ufw delete allow {port}/tcp", commands)

    @patch("security.security_steps.run")
    def test_ssh_only_policy_refuses_excluded_or_invalid_peer_before_mutation(self, mock_run) -> None:
        config = SetupConfig(host="host.example.test", username="admin",
                             system_type="server_web", ssh_access_sources=["192.0.2.5"])
        for connection in ("198.51.100.5 12345 192.0.2.10 22", "invalid", "bad 1 x 22"):
            with self.subTest(connection=connection), patch.dict(
                os.environ, {"SSH_CONNECTION": connection},
            ), self.assertRaises(RuntimeError):
                configure_firewall_web(config)
        mock_run.assert_not_called()

    @patch("security.security_steps.is_container", return_value=False)
    @patch("security.security_steps.run")
    def test_generic_source_restricts_ssh_rdp_and_web_ports(self, mock_run, _container) -> None:
        def run_side_effect(command: str, **_kwargs: object) -> SimpleNamespace:
            if command.startswith("ufw status 2>"):
                return SimpleNamespace(returncode=0, stdout="")
            if command == "ufw status verbose":
                return SimpleNamespace(returncode=0, stdout="Status: active\nDefault: deny (incoming)\n")
            if command == "ufw status numbered":
                return SimpleNamespace(returncode=0, stdout="Status: active\n")
            return SimpleNamespace(returncode=0, stdout="")

        mock_run.side_effect = run_side_effect
        config = SetupConfig(
            host="host.example.test",
            username="admin",
            system_type="workstation_dev",
            access_sources=["192.168.1.42/24"],
            enable_rdp=True,
            rdp_allowed_sources=["198.51.100.0/24"],
            web_ports=[8080],
            default_web_ports=False,
        )

        configure_firewall(config)

        commands = [call.args[0] for call in mock_run.call_args_list]
        ssh_rule = (
            "ufw allow from 192.168.1.0/24 to any port 22 proto tcp "
            "comment 'basaltwater SSH trusted source 192.168.1.0/24'"
        )
        self.assertIn(ssh_rule, commands)
        self.assertLess(commands.index(ssh_rule), commands.index("ufw delete limit ssh"))
        self.assertIn(
            "ufw limit from 192.168.1.0/24 to any port 3389 proto tcp "
            "comment 'basaltwater RDP source 192.168.1.0/24'",
            commands,
        )
        self.assertIn(
            "ufw limit from 198.51.100.0/24 to any port 3389 proto tcp "
            "comment 'basaltwater RDP source 198.51.100.0/24'",
            commands,
        )
        web_rule = (
            "ufw allow from 192.168.1.0/24 to any port 8080 proto tcp "
            "comment 'basaltwater web TCP 8080 source 192.168.1.0/24'"
        )
        self.assertIn(web_rule, commands)
        self.assertLess(commands.index(web_rule), commands.index("ufw delete allow 8080/tcp"))

    @patch("security.security_steps.is_container", return_value=False)
    @patch("security.security_steps.run")
    def test_trusted_ssh_source_replaces_legacy_rate_limit(
        self,
        mock_run,
        _container,
    ) -> None:
        before_status = """Status: active
[ 1] 22/tcp LIMIT IN 192.168.1.0/24 # basaltwater SSH source 192.168.1.0/24
[ 2] 22/tcp ALLOW IN 198.51.100.10 # operator rule
"""
        after_status = before_status + (
            "[ 3] 22/tcp ALLOW IN 192.168.1.0/24 "
            "# basaltwater SSH trusted source 192.168.1.0/24\n"
        )
        added = {"done": False}

        def run_side_effect(command: str, **_kwargs: object) -> SimpleNamespace:
            if command.startswith("ufw status 2>"):
                return SimpleNamespace(returncode=0, stdout="")
            if command == "ufw status verbose":
                return SimpleNamespace(returncode=0, stdout="Status: active\nDefault: deny (incoming)\n")
            if command.startswith("ufw allow from 192.168.1.0/24"):
                added["done"] = True
                return SimpleNamespace(returncode=0, stdout="")
            return SimpleNamespace(
                returncode=0,
                stdout=(after_status if added["done"] else before_status) if command == "ufw status numbered" else "",
            )

        mock_run.side_effect = run_side_effect
        configure_firewall(
            SetupConfig(
                host="host.example.test",
                username="admin",
                system_type="server_lite",
                access_sources=["192.168.1.0/24"],
            )
        )

        commands = [call.args[0] for call in mock_run.call_args_list]
        self.assertIn(
            "ufw allow from 192.168.1.0/24 to any port 22 proto tcp "
            "comment 'basaltwater SSH trusted source 192.168.1.0/24'",
            commands,
        )
        self.assertIn("ufw --force delete 1", commands)
        self.assertNotIn("ufw --force delete 2", commands)
        self.assertNotIn("ufw --force delete 3", commands)

    @patch("security.security_steps.is_container", return_value=False)
    @patch("security.security_steps.run")
    def test_already_reconciled_ufw_skips_redundant_allows_and_deletes(
        self,
        mock_run,
        _container,
    ) -> None:
        status = """Status: active

     To                         Action      From
     --                         ------      ----
[ 1] 22/tcp                     ALLOW IN    192.168.1.0/24             # basaltwater SSH trusted source 192.168.1.0/24
[ 2] 80/tcp                     ALLOW IN    192.168.1.0/24             # basaltwater web TCP 80 source 192.168.1.0/24
[ 3] 443/tcp                    ALLOW IN    192.168.1.0/24             # basaltwater web TCP 443 source 192.168.1.0/24
"""

        def run_side_effect(command: str, **_kwargs: object) -> SimpleNamespace:
            if command.startswith("ufw status 2>"):
                return SimpleNamespace(returncode=0, stdout="")
            if command == "ufw status verbose":
                return SimpleNamespace(returncode=0, stdout="Status: active\nDefault: deny (incoming)\n")
            if command == "ufw status numbered":
                return SimpleNamespace(returncode=0, stdout=status)
            return SimpleNamespace(returncode=0, stdout="")

        mock_run.side_effect = run_side_effect
        configure_firewall_web(
            SetupConfig(
                host="host.example.test",
                username="admin",
                system_type="server_web",
                web_ports=[80, 443],
                access_sources=["192.168.1.0/24"],
            )
        )

        commands = [call.args[0] for call in mock_run.call_args_list]
        self.assertFalse(any(cmd.startswith("ufw allow ") for cmd in commands), commands)
        self.assertFalse(any(cmd.startswith("ufw delete ") for cmd in commands), commands)
        self.assertFalse(any(cmd.startswith("ufw --force delete") for cmd in commands), commands)
        self.assertEqual(commands.count("ufw status numbered"), 1)
        self.assertEqual(commands.count("ufw status verbose"), 1)

    @patch("smb.samba_steps.run")
    def test_generic_source_restricts_samba_and_removes_stale_rules(self, mock_run) -> None:
        status = (
            "Status: active\n"
            "[ 2] 445/tcp ALLOW IN 10.0.0.0/8 "
            "# basaltwater Samba 445/tcp source 10.0.0.0/8\n"
        )
        inspections = 0

        def run_side_effect(command: str, **_kwargs: object) -> SimpleNamespace:
            nonlocal inspections
            if command == "ufw status numbered":
                inspections += 1
                return SimpleNamespace(returncode=0, stdout=status if inspections <= 2 else (
                    "Status: active\n[ 1] 445/tcp ALLOW IN 192.168.1.0/24 "
                    "# basaltwater Samba 445/tcp source 192.168.1.0/24\n"
                ))
            return SimpleNamespace(
                returncode=0,
                stdout="Status: active\nDefault: deny (incoming)\n" if command == "ufw status verbose" else "",
            )

        mock_run.side_effect = run_side_effect
        configure_samba_firewall(
            SetupConfig(
                host="host.example.test",
                username="admin",
                system_type="server_lite",
                machine_type="vm",
                access_sources=["192.168.1.0/24"],
            )
        )

        commands = [call.args[0] for call in mock_run.call_args_list]
        self.assertIn(
            "ufw allow from 192.168.1.0/24 to any port 445 proto tcp "
            "comment 'basaltwater Samba 445/tcp source 192.168.1.0/24'",
            commands,
        )
        self.assertIn("ufw --force delete 2", commands)

    @patch("smb.samba_steps.run")
    def test_samba_source_does_not_restrict_other_services(self, mock_run) -> None:
        def run_side_effect(command: str, **_kwargs: object) -> SimpleNamespace:
            numbered = (
                "Status: active\n[ 1] 445/tcp ALLOW IN 192.168.20.0/24 "
                "# basaltwater Samba 445/tcp source 192.168.20.0/24\n"
            )
            return SimpleNamespace(returncode=0, stdout=numbered if command == "ufw status numbered" else (
                "Status: active\nDefault: deny (incoming)\n" if command == "ufw status verbose" else ""
            ))
        mock_run.side_effect = run_side_effect
        config = SetupConfig(
            host="host.example.test",
            username="admin",
            system_type="server_lite",
            machine_type="vm",
            enable_samba=True,
            samba_sources=["192.168.20.0/24"],
        )

        configure_samba_firewall(config)

        commands = [call.args[0] for call in mock_run.call_args_list]
        self.assertIn(
            "ufw allow from 192.168.20.0/24 to any port 445 proto tcp "
            "comment 'basaltwater Samba 445/tcp source 192.168.20.0/24'",
            commands,
        )
        self.assertEqual(config.effective_access_sources(), [])

    @patch("web.gogs_steps._load_or_create_gogs_secret_key", return_value="secret")
    def test_generic_source_exposes_hostless_gogs_listener(self, _secret) -> None:
        config = SetupConfig(
            host="host.example.test",
            username="admin",
            system_type="server_web",
            gogs=[":3000"],
            access_sources=["192.168.1.0/24"],
        )

        content = generate_gogs_app_ini(
            config,
            git_home="/home/git",
            data_path="/srv/gogs",
            domain="",
            port=3000,
        )

        self.assertIn("HTTP_ADDR = 0.0.0.0", content)
        self.assertIn("EXTERNAL_URL = http://host.example.test:3000/", content)


class TestProxmoxManagementFilter(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("security.security_steps.is_dry_run", return_value=False))
        self.enterContext(patch.dict(os.environ, {}, clear=True))

    @patch("security.security_steps.run")
    def test_reconciles_owned_entries_and_preserves_operator_entries(self, mock_run) -> None:
        existing = [
            {"cidr": "10.0.0.0/8", "comment": "operator entry"},
            {
                "cidr": "172.16.0.0/12",
                "comment": "basaltwater access source 172.16.0.0/12",
            },
        ]

        cluster = {"enable": 0}

        def run_side_effect(command: str, **_kwargs: object) -> SimpleNamespace:
            stdout = ""
            if command == "pvesh get /cluster/firewall/options --output-format json":
                stdout = json.dumps(cluster)
            elif command == "pvesh get /nodes --output-format json":
                stdout = '[{"node":"pve"}]'
            elif "/options --output-format" in command:
                stdout = "{}"
            elif command.startswith("pvesh get /cluster/firewall/ipset/management"):
                stdout = json.dumps(existing)
            elif command.startswith("pvesh create /cluster/firewall/ipset/management"):
                args = shlex.split(command)
                existing.append({"cidr": args[args.index("--cidr") + 1], "comment": args[args.index("--comment") + 1]})
            elif command.startswith("pvesh delete /cluster/firewall/ipset/management/"):
                cidr = unquote(command.split("/management/", 1)[1])
                existing[:] = [entry for entry in existing if entry["cidr"] != cidr]
            elif command == "pvesh set /cluster/firewall/options --enable 1":
                cluster["enable"] = 1
            return SimpleNamespace(
                returncode=0,
                stdout=stdout,
            )

        mock_run.side_effect = run_side_effect
        configure_proxmox_management_firewall(
            SetupConfig(
                host="pve.example.test",
                username="root",
                system_type="server_proxmox",
                access_sources=["192.168.1.0/24"],
            )
        )

        commands = [call.args[0] for call in mock_run.call_args_list]
        add_command = next(
            command
            for command in commands
            if command.startswith("pvesh create /cluster/firewall/ipset/management")
        )
        self.assertIn("--cidr 192.168.1.0/24", add_command)
        self.assertIn(
            "pvesh delete /cluster/firewall/ipset/management/172.16.0.0%2F12",
            commands,
        )
        self.assertFalse(any("10.0.0.0" in command for command in commands[1:]))
        self.assertLess(commands.index(add_command), commands.index("pvesh set /cluster/firewall/options --enable 1"))
        self.assertLess(commands.index("pvesh set /cluster/firewall/options --enable 1"),
                        commands.index("pvesh delete /cluster/firewall/ipset/management/172.16.0.0%2F12"))
        self.assertEqual(commands[-1], "pvesh get /cluster/firewall/ipset/management --output-format json")

    @patch("security.security_steps.run")
    def test_clear_removes_only_owned_entries_without_enabling_firewall(self, mock_run) -> None:
        existing = [
            {
                "cidr": "192.168.1.0/24",
                "comment": "basaltwater access source 192.168.1.0/24",
            }
        ]
        def run_side_effect(command: str, **_kwargs: object) -> SimpleNamespace:
            if command.startswith("pvesh delete "):
                existing.clear()
            return SimpleNamespace(returncode=0, stdout=json.dumps(existing) if command.startswith("pvesh get ") else "")

        mock_run.side_effect = run_side_effect

        configure_proxmox_management_firewall(
            SetupConfig(
                host="pve.example.test",
                username="root",
                system_type="server_proxmox",
                clear_access_sources=True,
            )
        )

        commands = [call.args[0] for call in mock_run.call_args_list]
        self.assertIn(
            "pvesh delete /cluster/firewall/ipset/management/192.168.1.0%2F24",
            commands,
        )
        self.assertFalse(any("/options --enable" in command for command in commands))

    def test_proxmox_step_is_added_only_for_explicit_filter_reconciliation(self) -> None:
        plain_steps = build_server_proxmox_steps(
            SetupConfig(
                host="pve.example.test",
                username="root",
                system_type="server_proxmox",
            )
        )
        filtered_steps = build_server_proxmox_steps(
            SetupConfig(
                host="192.168.1.10",
                username="root",
                system_type="server_proxmox",
                lan_access=True,
            )
        )

        self.assertNotIn(
            "Configuring Proxmox management access filter",
            [name for name, _step in plain_steps],
        )
        self.assertIn(
            "Configuring Proxmox management access filter",
            [name for name, _step in filtered_steps],
        )


if __name__ == "__main__":
    unittest.main()
