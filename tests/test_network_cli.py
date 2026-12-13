"""Tests for top-level network CLI parsing and dispatch."""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import basaltwater
from lib.network_inventory import find_network_profile
from lib.proxmox_hosts import ProxmoxHost, add_proxmox_host
from lib.proxmox_manage import ContainerInfo, ProxmoxManageError


class TestNetworkCli(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.parser, _, _ = basaltwater.create_basaltwater_parser()

    def test_parser_accepts_network_init(self) -> None:
        args = self.parser.parse_args(
            [
                "network",
                "--workspace",
                "/tmp/workspace",
                "init",
                "homelab",
                "--management",
                "192.168.1.0/24",
                "--control-plane",
                "10.0.0.10",
                "--vlan",
                "20",
                "servers",
                "10.20.0.0/24",
                "guests",
            ]
        )

        self.assertEqual(args.command, "network")
        self.assertEqual(args.workspace, "/tmp/workspace")
        self.assertEqual(args.network_command, "init")
        self.assertEqual(args.profile, "homelab")

    def test_missing_profile_json_error_goes_to_stderr(self):
        with tempfile.TemporaryDirectory() as workspace:
            args = self.parser.parse_args(["network", "--workspace", workspace, "show", "absent", "--json"])
            stdout, stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                self.assertEqual(basaltwater.run_network_command(args), 1)
            self.assertEqual(stdout.getvalue(), "")
            self.assertIn("absent", stderr.getvalue())

    @patch("lib.network_proxmox.list_containers")
    @patch("lib.network_proxmox.get_container_config")
    def test_partial_scan_preserves_results_and_reports_failure(self, config, scan):
        with tempfile.TemporaryDirectory() as workspace:
            add_proxmox_host(ProxmoxHost("node", "192.0.2.1"), workspace)
            scan.return_value = [ContainerInfo(100, "running", "web"), ContainerInfo(101, "running", "db")]
            config.side_effect = [{"net0": "ip=198.51.100.7/24"}, ProxmoxManageError("unavailable")]
            args = self.parser.parse_args(["network", "--workspace", workspace, "import-proxmox-guests", "lab"])
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(basaltwater.run_network_command(args), 1)
            self.assertIn("node/101", output.getvalue())
            self.assertEqual(find_network_profile("lab", workspace).guest_networks, ["198.51.100.0/24"])

    def test_dns_only_node_is_reported_without_losing_ip_hosts(self):
        with tempfile.TemporaryDirectory() as workspace:
            add_proxmox_host(ProxmoxHost("dns", "node.example"), workspace)
            args = self.parser.parse_args(["network", "--workspace", workspace, "import-proxmox", "lab"])
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(basaltwater.run_network_command(args), 1)
                self.assertIsNone(find_network_profile("lab", workspace))
                add_proxmox_host(ProxmoxHost("other", "192.0.2.1"), workspace)
                self.assertEqual(basaltwater.run_network_command(args), 1)
            self.assertIn("dns: Invalid host address", output.getvalue())
            profile = find_network_profile("lab", workspace)
            self.assertEqual([host.name for host in profile.hosts], ["other"])
            self.assertEqual(profile.control_plane, ["192.0.2.1"])

    def test_parser_accepts_import_proxmox(self) -> None:
        args = self.parser.parse_args(
            [
                "network",
                "--workspace",
                "/tmp/workspace",
                "import-proxmox",
                "homelab",
                "--tag",
                "prod",
                "--host",
                "pve1",
                "--no-control-plane",
            ]
        )

        self.assertEqual(args.command, "network")
        self.assertEqual(args.network_command, "import-proxmox")
        self.assertEqual(args.profile, "homelab")
        self.assertEqual(args.tags, ["prod"])
        self.assertEqual(args.hosts, ["pve1"])
        self.assertTrue(args.no_control_plane)

    def test_parser_accepts_import_proxmox_guests(self) -> None:
        args = self.parser.parse_args(
            [
                "network",
                "--workspace",
                "/tmp/workspace",
                "import-proxmox-guests",
                "homelab",
                "--tag",
                "prod",
                "--host",
                "pve1",
            ]
        )

        self.assertEqual(args.command, "network")
        self.assertEqual(args.network_command, "import-proxmox-guests")
        self.assertEqual(args.profile, "homelab")
        self.assertEqual(args.tags, ["prod"])
        self.assertEqual(args.hosts, ["pve1"])

    def test_parser_accepts_plan_proxmox(self) -> None:
        args = self.parser.parse_args(
            [
                "network",
                "--workspace",
                "/tmp/workspace",
                "plan-proxmox",
                "homelab",
                "--json",
            ]
        )

        self.assertEqual(args.command, "network")
        self.assertEqual(args.network_command, "plan-proxmox")
        self.assertEqual(args.profile, "homelab")
        self.assertTrue(args.json)

    def test_parser_accepts_plan_proxmox_rendered(self) -> None:
        args = self.parser.parse_args(
            [
                "network",
                "--workspace",
                "/tmp/workspace",
                "plan-proxmox",
                "homelab",
                "--proxmox",
            ]
        )

        self.assertEqual(args.command, "network")
        self.assertEqual(args.network_command, "plan-proxmox")
        self.assertEqual(args.profile, "homelab")
        self.assertTrue(args.proxmox)

    def test_help_epilog_aligns_network_command(self) -> None:
        self.assertIn(
            "network [subcommand]        Manage generic network inventory profiles",
            self.parser.epilog,
        )

    def test_focused_parser_preserves_help_and_workspace(self) -> None:
        focused, _, _ = basaltwater.create_basaltwater_parser(_command="network")
        self.assertEqual(focused.format_help(), self.parser.format_help())
        for words in (["--workspace", "/tmp/ws", "network", "list"],
                      ["network", "--workspace", "/tmp/ws", "list"]):
            self.assertEqual(vars(focused.parse_args(words)), vars(self.parser.parse_args(words)))

    def test_command_parsing_defers_root_metadata_until_requested(self) -> None:
        with (
            patch.object(basaltwater, "_build_basaltwater_epilog", return_value="root examples") as epilog,
            patch("lib.installation_info.installation_version", return_value="1.2.3") as version,
        ):
            focused, _, _ = basaltwater.create_basaltwater_parser(_command="network")
            self.assertEqual(focused.parse_args(["network", "list"]).network_command, "list")
            epilog.assert_not_called()
            version.assert_not_called()
            self.assertIn("root examples", focused.format_help())
            focused.format_help()
            epilog.assert_called_once_with()
            output = io.StringIO()
            with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as stopped:
                focused.parse_args(["--version"])
            self.assertEqual(stopped.exception.code, 0)
            self.assertEqual(output.getvalue(), "basaltw 1.2.3\n")
            version.assert_called_once()

    def test_command_selection_falls_back_for_completion_and_ambiguous_options(self) -> None:
        with patch.dict(os.environ, {"_ARGCOMPLETE": "1"}):
            self.assertIsNone(basaltwater._parser_command(["network"]))
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(basaltwater._parser_command(["--unknown", "network"]))
            self.assertEqual(basaltwater._parser_command(["--workspace", "/tmp/ws", "network"]), "network")

    def test_selected_setup_patch_and_refresh_help_match_full_parser(self) -> None:
        def command_help(parser, command):
            subparsers = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))
            return subparsers.choices[command].format_help()

        for command in ("setup", "patch", "refresh", "network"):
            with self.subTest(command=command):
                focused, _, _ = basaltwater.create_basaltwater_parser(_command=command)
                self.assertEqual(command_help(focused, command), command_help(self.parser, command))

    def test_init_and_add_host_through_main(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            with patch.object(
                sys,
                "argv",
                [
                    "basaltwater.py",
                    "network",
                    "--workspace",
                    workspace,
                    "init",
                    "homelab",
                    "--management",
                    "192.168.1.0/24",
                    "--guest-network",
                    "10.20.0.0/24",
                ],
            ):
                self.assertEqual(basaltwater.main(), 0)

            with patch.object(
                sys,
                "argv",
                [
                    "basaltwater.py",
                    "network",
                    "--workspace",
                    workspace,
                    "add-host",
                    "homelab",
                    "pve1",
                    "10.0.0.10",
                    "--provider",
                    "proxmox",
                    "--role",
                    "control-plane",
                ],
            ):
                self.assertEqual(basaltwater.main(), 0)

            profile = find_network_profile("homelab", workspace)
            self.assertIsNotNone(profile)
            assert profile is not None
            self.assertEqual(profile.hosts[0].provider, "proxmox")
            self.assertEqual(profile.hosts[0].roles, ["control-plane"])

    def test_plan_proxmox_returns_failure_for_unsafe_profile(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            with patch.object(
                sys,
                "argv",
                [
                    "basaltwater.py",
                    "network",
                    "--workspace",
                    workspace,
                    "init",
                    "homelab",
                    "--control-plane",
                    "10.0.0.10",
                ],
            ):
                self.assertEqual(basaltwater.main(), 0)

            with patch.object(
                sys,
                "argv",
                [
                    "basaltwater.py",
                    "network",
                    "--workspace",
                    workspace,
                    "plan-proxmox",
                    "homelab",
                ],
            ):
                self.assertEqual(basaltwater.main(), 1)


if __name__ == "__main__":
    unittest.main()
