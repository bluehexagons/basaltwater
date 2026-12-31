"""A patch changes only the settings it names."""

from __future__ import annotations

import copy
from contextlib import redirect_stdout
from dataclasses import fields, replace
import io
import unittest
from unittest.mock import patch

import basaltwater
from lib.config import SetupConfig
from lib.setup_rules.desktop import validate_rdp_settings


HOST = "192.0.2.10"
RDP_POLICY = {
    "rdp_allowed_sources": ["10.0.0.0/24"], "rdp_audio": True, "rdp_bind_address": "10.0.0.25",
    "rdp_clipboard": False, "rdp_drive_redirection": True, "rdp_idle_timeout": 900,
}
# These describe one run, or a preset whose effects are saved in other fields.
PER_RUN_FIELDS = {"dry_run", "full_deploy", "t3code_ready"}


class PatchCommandTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parser = basaltwater.create_basaltwater_parser()[0]

    def saved(self, system_type: str = "server_dev", **settings) -> SetupConfig:
        """Return a completed setup as the controller loads it back."""
        args = self.parser.parse_args(["setup", system_type, HOST, "operator", "--machine", "vm", "--timezone", "UTC"])
        args.agent_tools = settings.get("agent_tools")
        config = replace(SetupConfig.from_args(args, system_type), _loading_saved_config=False, **settings)
        return SetupConfig.from_dict(HOST, system_type, config.to_dict())

    def patched(self, saved: SetupConfig, *flags: str) -> SetupConfig:
        args = self.parser.parse_args(["patch", HOST, "operator", *flags])
        output = io.StringIO()
        with (
            patch("basaltwater.load_setup_command", return_value=copy.deepcopy(saved)),
            patch("basaltwater._execute_patch_config", return_value=0) as execute,
            patch("lib.builds.enrollment_cli.prepare_cli_build_enrollments"),
            redirect_stdout(output),
        ):
            self.assertEqual(basaltwater.run_patch_command(args), 0, output.getvalue())
        return execute.call_args.args[0]

    def assert_kept(self, saved: SetupConfig) -> None:
        merged = self.patched(saved, "--name", "renamed").to_dict()
        expected = {**saved.to_dict(), "friendly_name": "renamed"}
        self.assertEqual({key: value for key, value in expected.items() if merged[key] != value}, {})

    def test_every_saved_switch_survives_an_unrelated_patch(self):
        checked = set()
        options = vars(self.parser.parse_args(["patch", HOST, "operator"]))
        for field in fields(SetupConfig):
            if field.name not in options or field.name in PER_RUN_FIELDS or not isinstance(field.default, bool):
                continue
            try:
                saved = self.saved(**{field.name: not field.default})
            except ValueError:
                continue  # Not available with this profile, or needs another option.
            if field.name not in saved.to_dict() or (field.name.startswith("rdp_") and not saved.enable_rdp):
                continue
            with self.subTest(field=field.name):
                self.assert_kept(saved)
            checked.add(field.name)
        self.assertLessEqual({
            "auto_restart", "clear_samba_sources", "enable_samba", "enable_smbclient", "install_blender", "install_gimp",
            "install_git_lfs", "install_office", "install_python", "is_build_server", "nopasswd",
        }, checked)

    def test_other_saved_settings_survive_an_unrelated_patch(self):
        for system_type, settings in (
            ("server_dev", {"timezone": "America/New_York", "auto_restart_force_days": 0, "auto_restart_grace": 30}),
            ("server_dev", {"desktop": "i3", "include_desktop": True}),
            ("server_dev", {"include_control_plane_tools": True}),
            ("workstation_desktop", {"browser": "chromium", "browsers": ["chromium", "firefox"]}),
            ("workstation_desktop", {"enable_rdp": True, **RDP_POLICY}),
            ("agent_vm", {"agent_tools": ["gh", "codex"], "web_interfaces": ["t3code"], "web_interface_port": 4000}),
        ):
            with self.subTest(system_type=system_type, settings=settings):
                saved = self.saved(system_type, **settings)
                for name, value in settings.items():
                    self.assertEqual(getattr(saved, name), value)
                self.assert_kept(saved)

    def test_named_options_replace_saved_settings(self):
        saved = self.saved(
            "workstation_desktop", enable_rdp=True, install_blender=True, install_git_lfs=True, **RDP_POLICY,
        )
        merged = self.patched(
            saved, "--no-blender", "--no-git-lfs", "--rdp-clipboard", "--no-rdp-audio",
            "--rdp-bind-address", "0.0.0.0", "--rdp-idle-timeout", "0", "--browser", "chromium",
        )
        self.assertFalse(merged.install_blender or merged.install_git_lfs or merged.rdp_audio)
        self.assertTrue(merged.rdp_clipboard)
        self.assertEqual((merged.rdp_bind_address, merged.rdp_idle_timeout), ("0.0.0.0", 0))
        self.assertEqual((merged.browser, merged.browsers), ("chromium", ["chromium"]))
        self.assertTrue(merged.rdp_drive_redirection)

    def test_disabling_rdp_clears_its_saved_policy(self):
        merged = self.patched(self.saved("workstation_desktop", enable_rdp=True, **RDP_POLICY), "--no-rdp")
        self.assertFalse(merged.enable_rdp)
        validate_rdp_settings(merged)

    def test_provider_switch_updates_only_the_applicable_codex_login(self):
        from lib.setup_rules.agent_git import validate_agent_git_settings

        saved = self.saved("agent_vm", agent_tools=["gh", "codex"])
        self.assertEqual(saved.agent_auth_source, "login")
        switched = self.patched(saved, "--claude")
        self.assertEqual(switched.selected_agent_tools(), ["gh", "claude"])
        self.assertIsNone(switched.agent_auth_source)
        validate_agent_git_settings(switched)
        both = self.patched(switched, "--claude", "--codex")
        self.assertEqual(both.agent_auth_source, "login")
        self.assertIsNone(self.patched(both, "--no-agent-tool", "codex").agent_auth_source)
        disabled = self.patched(both, "--agent-auth", "none")
        self.assertIsNone(disabled.agent_auth_source)
        self.assertIsNone(self.patched(disabled, "--codex").agent_auth_source)
        with self.assertRaisesRegex(ValueError, "requires --agent-tool codex"):
            validate_agent_git_settings(self.patched(saved, "--claude", "--agent-auth", "login"))

    def test_new_password_replaces_reuse_of_the_existing_one(self):
        saved = self.saved("workstation_desktop", enable_rdp=True, rdp_existing_password=True)
        self.assertTrue(self.patched(saved, "--name", "renamed").rdp_existing_password)
        self.assertFalse(self.patched(saved, "--password", "test-only password").rdp_existing_password)


if __name__ == "__main__":
    unittest.main()
