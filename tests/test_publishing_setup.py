"""Engine-independent publishing setup, shared ownership and busy maintenance."""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import shlex
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import basaltwater
import remote_setup
from common import publishing_steps as steps
from common import web_panel_steps
from common.service_tools import auto_update_godot as updater
from common.service_tools import web_panel_features
from lib.arg_parser import create_setup_argument_parser
from lib.build_role_setup import setup_config_with_saved_build_roles
from lib.config import SetupConfig
from lib.interactive_setup import prompt_for_missing_passwords, prompt_for_web_panel_password
from lib.proxmox_vm import _render_user_data
from lib.publishing_store import file_lock
from lib.setup_common import _normalize_provisioned_target
from lib.system_types import get_steps_for_system_type
from lib.validation import validate_hosted_flags
from lib.vm_storage import disk_hardware, has_home_mount


class PublishingSetupTests(unittest.TestCase):
    def test_bare_panel_password_prompts_and_dry_run_skips_the_prompt(self):
        parser, _, _ = basaltwater.create_basaltwater_parser()
        command = ["setup", "server_lite", "localhost", "publisher", "--web-panel", "--ssl", "--web-panel-password"]
        with patch("lib.interactive_setup.getpass.getpass", side_effect=["fixture-password", "fixture-password"]) as read, \
                patch("lib.interactive_setup.sys.stdin.isatty", return_value=True), \
                patch("lib.interactive_setup.sys.stdout.isatty", return_value=True):
            args = parser.parse_args(command + ["--dry-run"])
            prompt_for_missing_passwords(args, "server_lite")
            read.assert_not_called()
            self.assertIsNone(args.web_panel_auth_password)

            args = parser.parse_args(command)
            prompt_for_missing_passwords(args, "server_lite")
            config = SetupConfig.from_args(args, "server_lite")
            self.assertEqual(config.web_panel_auth_password, "fixture-password")
            self.assertNotIn("fixture-password", " ".join(config.to_remote_args()))
            self.assertNotIn("fixture-password", " ".join(config.to_setup_command()))

    def test_panel_password_prompt_requires_hidden_input_and_matching_confirmation(self):
        parser, _, _ = basaltwater.create_basaltwater_parser()
        args = parser.parse_args(["patch", "localhost", "publisher", "--web-panel-password"])
        with patch("lib.interactive_setup.sys.stdin.isatty", return_value=False), \
                patch("lib.interactive_setup.getpass.getpass") as read:
            with self.assertRaisesRegex(ValueError, "Run from a terminal"):
                prompt_for_web_panel_password(args, saved_port=443)
            read.assert_not_called()
        with patch("lib.interactive_setup.sys.stdin.isatty", return_value=True), \
                patch("lib.interactive_setup.sys.stdout.isatty", return_value=True), \
                patch("lib.interactive_setup.getpass.getpass", side_effect=["one", "two"]):
            with self.assertRaisesRegex(ValueError, "same non-empty"):
                prompt_for_web_panel_password(args, saved_port=443)

    def test_patch_password_prompt_preserves_saved_panel_port(self):
        parser, _, _ = basaltwater.create_basaltwater_parser()
        saved = SetupConfig.from_args(parser.parse_args([
            "setup", "server_lite", "localhost", "publisher", "--web-panel", "9443", "--ssl",
        ]), "server_lite")
        args = parser.parse_args(["patch", "localhost", "publisher", "--web-panel-password"])
        with patch("basaltwater.load_setup_command", return_value=saved), \
                patch("lib.interactive_setup.sys.stdin.isatty", return_value=True), \
                patch("lib.interactive_setup.sys.stdout.isatty", return_value=True), \
                patch("lib.interactive_setup.getpass.getpass", return_value="replacement-password"), \
                patch("basaltwater._execute_patch_config", return_value=0) as execute:
            self.assertEqual(basaltwater.run_patch_command(args), 0)
        config = execute.call_args.args[0]
        self.assertEqual(config.web_panel_port, 9443)
        self.assertEqual(config.web_panel_auth_password, "replacement-password")

    def test_provisioned_publisher_roundtrips_both_tools_without_agents(self):
        parser, _, _ = basaltwater.create_basaltwater_parser()
        guest_parser = create_setup_argument_parser("test", for_remote=True)
        with tempfile.TemporaryDirectory() as temporary:
            key = Path(temporary) / "test-key"
            key.write_text("fixture private key")
            key.with_suffix(".pub").write_text("fixture public key")
            for github_flags in (["--gh"], ["--agent-tool", "gh"], []):
                with self.subTest(github_flags=github_flags):
                    args = parser.parse_args([
                        "setup", "server_lite", "192.168.20.45/24", "publisher",
                        "--provision-on", "pve1", "--base", "debian-13", "--key", str(key),
                        "--name", "game-publisher", "--hostname", "game-publisher",
                        "--cores", "2", "--memory", "1.5G", "--storage", "root", "local-lvm", "24G",
                        "--disk-ssd", "root", "--storage", "publisher-data", "bulk-hdd", "128G",
                        "--storage-mount", "publisher-data", "/home", "ext4", "empty",
                        "--swap-file", "burst", "/swapfile", "2G",
                        "--access-source", "192.168.20.10/32", "192.168.20.12/32",
                        "--web-panel", "--ssl", "--web-panel-password", "fixture-password",
                        "--publishing-tool", "butler", "--publishing-tool", "steamcmd", *github_flags,
                    ])
                    config = setup_config_with_saved_build_roles(args, None)
                    _normalize_provisioned_target(config)
                    validate_hosted_flags(config)
                    self.assertEqual(config.machine_type, "vm")
                    self.assertEqual(config.static_ipv4, "192.168.20.45/24")
                    self.assertTrue(disk_hardware(config)["root"].ssd)
                    self.assertFalse(disk_hardware(config)["publisher-data"].ssd)
                    cloud_config = _render_user_data(username=config.username, pubkey_contents=None,
                                                     create_setup_user=not has_home_mount(config))
                    self.assertNotIn("name: publisher", cloud_config)
                    saved = SetupConfig.from_dict(config.host, config.system_type, config.to_dict())
                    command = shlex.split(" ".join(saved.to_setup_command()))
                    self.assertEqual("--gh" in command, bool(github_flags))
                    self.assertNotIn("--agent-tool", command)
                    self.assertNotIn("fixture-password", command)
                    replay = SetupConfig.from_args(parser.parse_args(command[1:]), config.system_type)
                    guest_args = guest_parser.parse_args(shlex.split(" ".join(replay.to_remote_args())))
                    with patch.object(remote_setup, "resolve_machine_type", return_value="vm"):
                        guest = remote_setup.config_from_remote_args(guest_args)
                    self.assertEqual(guest.selected_agent_tools(), ["gh"] if github_flags else [])
                    self.assertEqual(guest.publishing_tools, ["butler", "steamcmd"])
                    self.assertEqual(guest.effective_web_ports(), [443, 8442, 8443])
                    self.assertEqual(guest.effective_access_sources(), ["192.168.20.10/32", "192.168.20.12/32"])
                    for field in ("storage_mounts", "swap_files"):
                        self.assertEqual(getattr(guest, field), getattr(config, field))
                    names = [name for name, _ in get_steps_for_system_type(guest)]
                    self.assertLess(names.index("Preparing VM data storage"), names.index("Setting up user"))
                    self.assertLess(names.index("Installing independent publishing tools"), names.index("Configuring Basaltwater web panel"))
                    self.assertEqual("Installing GitHub CLI" in names, bool(github_flags))
                    self.assertTrue({"Configuring swap", "Configuring firewall for requested web ports",
                                     "Configuring publishing tool auto-update"} <= set(names))
                    self.assertFalse({"Installing Codex CLI", "Installing Claude Code", "Installing OpenCode",
                                      "Installing Godot Engine (latest stable)", "Installing T3 Code web interface",
                                      "Reconciling agent storage", "Reconciling existing agent browser automation",
                                      "Configuring independent agent task worker"} & set(names))

    def test_publisher_panel_discovers_both_providers_and_git_without_agent_pages(self):
        config = SetupConfig(host="vm.example.test", username="publisher", system_type="server_lite",
                             publishing_tools=["butler", "steamcmd"], agent_tools=["gh"],
                             web_panel_port=443, enable_ssl=True)
        with patch.object(web_panel_steps, "managed_installed", return_value=False):
            manifest = web_panel_steps.build_web_panel_manifest(config, [config.host])
        self.assertEqual(manifest["features"]["publishing_tools"], config.publishing_tools)
        # Even an executable left behind by a previous setup must not activate agent pages.
        with patch.object(web_panel_features, "_tool_path", side_effect=lambda name, _home: f"/bin/{name}"), \
                patch.object(web_panel_features, "unit_installed", return_value=False):
            features = web_panel_features.discover_features("/home/publisher", admin=False,
                                                           configured=manifest["features"])
        self.assertEqual(features.tools, {"git", "gh", "butler", "steamcmd"})
        self.assertTrue({"credentials", "publishing"} <= features.pages)
        self.assertFalse(features.agents)
        self.assertFalse(features.prompts)

    def test_patch_preserves_provider_choices_when_toggling_github_cli(self):
        parser, _, _ = basaltwater.create_basaltwater_parser()
        config = SetupConfig(host="vm.example.test", username="publisher", system_type="server_lite",
                             agent_tools=["opencode"], agent_tools_removed=["claude"],
                             publishing_tools=["butler"])
        for flags, tools, disabled in (
            (["--gh", "--publishing-tool", "steamcmd"], ["gh", "opencode"], ["claude"]),
            (["--no-agent-tool", "gh"], ["opencode"], ["claude", "gh"]),
            (["--agent-tool", "gh"], ["gh", "opencode"], ["claude"]),
        ):
            with self.subTest(flags=flags):
                args = parser.parse_args(["patch", config.host, config.username, *flags])
                with patch.object(basaltwater, "load_setup_command", return_value=config), \
                        patch.object(basaltwater, "_execute_patch_config", return_value=0) as apply:
                    self.assertEqual(basaltwater.run_patch_command(args), 0)
                config = apply.call_args.args[0]
                self.assertEqual(config.selected_agent_tools(), tools)
                self.assertEqual(config.agent_tools_removed, disabled)
                self.assertEqual(config.publishing_tools, ["butler", "steamcmd"])
                config = SetupConfig.from_dict(config.host, config.system_type, config.to_dict())

    def test_patch_clears_saved_github_cli_exclusion(self):
        parser, _, _ = basaltwater.create_basaltwater_parser()
        config = SetupConfig(host="vm.example.test", username="publisher", system_type="server_lite",
                             agent_tools_removed=["gh"])
        for flags in (["--gh"], ["--gh", "--codex"]):
            with self.subTest(flags=flags):
                args = parser.parse_args(["patch", config.host, config.username, *flags])
                with patch.object(basaltwater, "load_setup_command", return_value=config), \
                        patch.object(basaltwater, "_execute_patch_config", return_value=0) as apply:
                    self.assertEqual(basaltwater.run_patch_command(args), 0)
                updated = apply.call_args.args[0]
                self.assertTrue(updated.install_gh)
                self.assertIsNone(updated.agent_tools_removed)

    def test_setup_checks_declared_mount_before_installing_tools(self):
        config = SetupConfig(host="vm.example.test", username="publisher", system_type="server_lite",
                             publishing_tools=["butler", "steamcmd"],
                             storage_mounts=[["publisher-data", "/home", "ext4", "empty"]])
        with patch.object(steps, "get_user_home", return_value="/home/publisher"), \
                patch.object(steps, "is_dry_run", return_value=False), \
                patch("common.storage_steps.assert_declared_storage_mount", side_effect=RuntimeError("Missing mount")) as verify_mount, \
                patch.object(steps, "run") as run, patch.object(steps, "install_selected_tools") as install:
            with self.assertRaisesRegex(RuntimeError, "Missing mount"):
                steps.install_publishing_tools(config)
        verify_mount.assert_called_once_with(config, "/home/publisher")
        run.assert_not_called()
        install.assert_not_called()

    def test_independent_selection_roundtrips_without_engine(self):
        parser = create_setup_argument_parser("test")
        args = parser.parse_args(["vm.example.test", "--publishing-tool", "butler", "--publishing-tool", "steamcmd"])
        with patch("lib.system_utils.get_current_username", return_value="agent"), patch("lib.system_utils.get_local_timezone", return_value="UTC"):
            config = SetupConfig.from_args(args, "agent_vm")
        self.assertFalse(config.install_godot)
        self.assertEqual(config.publishing_tools, ["butler", "steamcmd"])
        restored = SetupConfig.from_dict(config.host, "agent_vm", config.to_dict())
        self.assertEqual(restored.publishing_tools, config.publishing_tools)
        self.assertIn("--publishing-tool butler", restored.to_remote_args())
        self.assertIn("--publishing-tool steamcmd", restored.to_setup_command())
        names = [name for name, _ in get_steps_for_system_type(config)]
        self.assertTrue(any("publishing" in name.lower() for name in names))
        self.assertNotIn("Installing Godot Engine (latest stable)", names)

    def test_invalid_or_root_selection_rejected_and_dry_run_has_no_system_calls(self):
        for values in ({"username": "root", "publishing_tools": ["butler"]},
                       {"username": "agent", "publishing_tools": ["invalid"]}):
            with self.assertRaises(ValueError):
                SetupConfig(host="vm.example.test", system_type="agent_vm", **values)
        config = SetupConfig(host="vm.example.test", username="agent", system_type="agent_vm", publishing_tools=["butler"])
        with patch.object(steps, "is_dry_run", return_value=True), patch.object(steps, "run") as run, patch.object(steps, "install_selected_tools") as install:
            steps.install_publishing_tools(config)
        run.assert_not_called()
        install.assert_not_called()

    def test_butler_setup_locks_existing_independent_and_legacy_owners(self):
        acquired = []
        @contextmanager
        def lock(user, provider):
            acquired.append((user, provider))
            yield
        with patch.object(steps, "maintenance_lock", side_effect=lock), patch.object(steps, "selections", return_value={"old": ["butler"]}), \
                patch("common.godot_steps._validated_registered_bundles", return_value=(["publishing"], ["legacy"], [])), \
                patch("common.godot_steps.install_or_update_butler_release", return_value=("1", True, "hash")) as install:
            self.assertTrue(steps.install_selected_tools({"new": ["butler"]}))
        self.assertEqual(acquired, [(user, "butler") for user in ("legacy", "new", "old")])
        install.assert_called_once()

    def test_maintenance_respects_same_provider_lease(self):
        with tempfile.TemporaryDirectory() as home:
            root = Path(home) / ".local/share/basaltwater/publishing"
            root.mkdir(parents=True, mode=0o700)
            account = SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())
            with patch.object(steps.pwd, "getpwnam", return_value=account), patch.object(steps, "get_user_home", return_value=home), \
                    patch.object(steps, "_run_as_login_user", return_value=SimpleNamespace(returncode=0)), \
                    file_lock(root / "butler.lock"):
                with self.assertRaises(BlockingIOError), steps.maintenance_lock("agent", "butler"):
                    self.fail("Maintenance acquired an active native lease")

    def test_shared_updater_runs_without_godot_and_busy_provider_is_deferred(self):
        with patch.object(updater.os.path, "exists", side_effect=lambda path: path == steps.PUBLISHING_TOOL_STATE), \
                patch.object(updater, "load_notification_configs_from_state", return_value=[]), patch.object(updater, "log_event"), \
                patch.object(updater, "send_notification_safe"), patch.object(updater, "install_or_update_godot_release") as engine, \
                patch.object(updater, "update_registered_godot_bundles") as bundles, \
                patch.object(updater, "update_registered_publishing_tools", return_value=True) as publishing:
            self.assertEqual(updater.main(), 0)
        engine.assert_not_called()
        bundles.assert_not_called()
        publishing.assert_called_once()
        with patch.object(steps, "maintenance_lock", side_effect=BlockingIOError), patch.object(steps, "selections", return_value={}), \
                patch("common.godot_steps._validated_registered_bundles", return_value=([], [], [])), \
                patch("common.godot_steps.install_or_update_butler_release") as install:
            self.assertFalse(steps.install_selected_tools({"agent": ["butler"]}, busy_skip=True))
        install.assert_not_called()
