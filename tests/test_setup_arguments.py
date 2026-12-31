"""Setup options reach the target and survive a rerun of the saved command."""

from __future__ import annotations

import argparse
from dataclasses import fields, replace
import io
from pathlib import Path
import shlex
import tempfile
import unittest
from unittest.mock import patch

import basaltwater
from lib.arg_parser import add_setup_arguments
from lib.config import SetupConfig
from lib.setup_arguments import OptionList
from lib.software_options import SOFTWARE_OPTIONS


HOST = "192.0.2.10"
# These describe another setting and are only written along with it.
COMPANIONS = {
    "clear_web_interface_sources": {"agent_tools": ["codex"], "web_interfaces": ["t3code"]},
    "deploy_latest": {"deploy_specs": [["example.com", "https://example.com/app.git"]]},
    "full_deploy": {"deploy_specs": [["example.com", "https://example.com/app.git"]]},
    "cloudflare_allow_direct": {"enable_cloudflare": True},
    "rdp_audio": {"enable_rdp": True},
    "rdp_clipboard": {"enable_rdp": True},
    "rdp_drive_redirection": {"enable_rdp": True},
    "rdp_existing_password": {"enable_rdp": True},
    "clear_rdp_sources": {"enable_rdp": True},
}


def _parser(*, for_remote: bool) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(add_help=False)
    add_setup_arguments(parser, for_remote=for_remote, allow_steps=True, include_system_type=not for_remote)
    return parser


class SharedOptionsTest(unittest.TestCase):
    def setUp(self):
        self.parser, self.setup, self.patch = basaltwater.create_basaltwater_parser()
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.shared = self.directory / "shared settings"

    def test_shared_and_host_settings_match_the_inline_command(self):
        self.shared.write_text(
            "# team defaults\n\n--agent-tool codex,claude\n--python\n--timezone UTC\n"
            "--git-name 'Example Developer'\n--git-access=none\n--access-source 192.0.2.4\n"
        )
        second = self.directory / "team"
        second.write_text("--go\n--git-access read-write\n--access-source 192.0.2.5\n")
        for prefix in (["setup", "agent_vm"], ["patch"]):
            start = [*prefix, HOST, "operator"]
            end = ["--git-access", "read", "--no-python", "--dry-run"]
            file_args = self.parser.parse_args([
                *start, "--options-file", str(self.shared), f"--options-file={second}", *end,
            ])
            inline = self.parser.parse_args([
                *start, "--agent-tool", "codex,claude", "--python", "--timezone", "UTC",
                "--git-name", "Example Developer", "--git-access", "none", "--access-source",
                "192.0.2.4", "--go", "--git-access", "read-write", "--access-source", "192.0.2.5", *end,
            ])
            self.assertEqual(file_args, inline)
            self.assertEqual(file_args.git_access, "read")
            self.assertFalse(file_args.install_python)
            self.assertEqual(file_args.access_sources, ["192.0.2.4", "192.0.2.5"])
        config = SetupConfig.from_args(file_args, "agent_vm")
        self.assertNotIn(str(self.shared), str(config.to_dict()))
        self.assertNotIn("--options-file", " ".join(config.to_remote_args() + config.to_setup_command()))
        self.assertIn("--go", config.to_setup_command())

    def test_file_data_never_runs_as_shell_code_or_changes_the_target(self):
        marker = self.directory / "marker"
        value = f"$(touch {marker}) $USER"
        self.shared.write_text(f'--git-name "{value}"\n--access-source 192.0.2.5\n')
        args = self.setup.parse_args(["--options-file", str(self.shared), "agent_vm", HOST, "operator", "--codex"])
        self.assertEqual(args.git_author_name, value)
        self.assertFalse(marker.exists())
        self.assertEqual((args.host, args.username), (HOST, "operator"))
        self.assertNotIn("--options-file", _parser(for_remote=True)._option_string_actions)

    def test_bad_file_stops_parsing_at_the_offending_line(self):
        for bad in ("--password private-value", "--workspace other", "--dry-run", "--options-file other",
                    "another-host", "--python --go", "--git-access", "--git-name 'open", "--help",
                    "--access-source 192.0.2.2 --shutdown", "--cod", "--unknown"):
            with self.subTest(bad=bad), patch("sys.stderr", new_callable=io.StringIO) as errors:
                self.shared.write_text("--codex\n" + bad)
                with self.assertRaises(SystemExit):
                    self.patch.parse_args([HOST, "--options-file", str(self.shared)])
                self.assertIn(f"{self.shared}:2", errors.getvalue())
                self.assertNotIn("private-value", errors.getvalue())

    def test_invalid_files_and_normal_cli_conflicts_are_rejected(self):
        link = self.directory / "link"
        link.symlink_to(self.shared)
        for data, path, extra in (
            (b"# empty", self.shared, []), (b"\xff", self.shared, []),
            (b"#" * 65537, self.shared, []), (b"--go", link, []),
            (b"--go", self.directory / "missing", []),
            (b"--git-access invalid", self.shared, []),
            (b"--web-interface t3code", self.shared, ["--no-web-interface"]),
        ):
            self.shared.write_bytes(data)
            with self.subTest(path=path, size=len(data)), patch("sys.stderr", new_callable=io.StringIO):
                with self.assertRaises(SystemExit):
                    self.setup.parse_args(["agent_vm", HOST, "--options-file", str(path), *extra])


class SetupArgumentsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.local, cls.remote = _parser(for_remote=False), _parser(for_remote=True)

    def parse(self, system_type: str, *flags: str) -> SetupConfig:
        args = self.local.parse_args([system_type, HOST, "operator", "--timezone", "UTC", *flags])
        return SetupConfig.from_args(args, system_type)

    def rerun(self, config: SetupConfig) -> SetupConfig:
        command = shlex.split(" ".join(config.to_setup_command()))
        self.assertEqual(command[:2], ["basaltw", "setup"])
        return SetupConfig.from_args(self.local.parse_args(command[2:]), config.system_type)

    def on_target(self, config: SetupConfig) -> argparse.Namespace:
        return self.remote.parse_args(shlex.split(" ".join(config.to_remote_args())))

    def test_t3_git_policy_and_timezone_survive_saved_command_and_target(self):
        for profile in ("agent_vm", "agent_code_vm", "server_dev"):
            for policy in (None, "none", "read", "read-write"):
                with self.subTest(profile=profile, policy=policy):
                    flags = ["--git-access", policy] if policy else []
                    initial = self.parse(profile, "--codex", "--t3code-ready", *flags)
                    saved = SetupConfig.from_dict(HOST, profile, initial.to_dict())
                    with patch("lib.system_utils.get_local_timezone", return_value="America/Chicago"):
                        replay = self.rerun(saved)
                    args = self.on_target(replay)
                    args.host = HOST
                    target = SetupConfig.from_args(args, profile)
                    for config in (initial, saved, replay, target):
                        self.assertEqual(config.git_access, policy or "read-write")
                        self.assertEqual(config.timezone, "UTC")

    def test_software_reaches_every_command_and_the_saved_setup(self):
        for option in SOFTWARE_OPTIONS:
            system_type = "agent_cachyos" if option.cachyos_only else "server_dev"
            with self.subTest(flag=option.flag):
                base = self.parse(system_type)
                self.assertFalse(getattr(base, option.field))
                self.assertIs(base.to_dict()[option.field], False)
                config = replace(base, _loading_saved_config=False, **{option.field: True})
                if not getattr(config, option.field):
                    self.assertEqual(option.field, "install_audio_tools")  # Saved as Debian APT packages.
                    config = replace(config, _loading_saved_config=False, system_type="agent_cachyos",
                                     install_audio_tools=True)
                self.assertTrue(getattr(self.rerun(config), option.field))
                self.assertTrue(getattr(self.on_target(config), option.field))
                self.assertIs(config.to_dict()[option.field], True)
                if option.opt_out:
                    opted_out = f"--no-{option.flag.removeprefix('--')}"
                    self.assertFalse(getattr(self.parse(system_type, opted_out), option.field))

    def test_every_switch_survives_a_rerun(self):
        available = vars(self.local.parse_args(["server_dev", HOST, "operator"]))
        checked = set()
        for field in fields(SetupConfig):
            base = self.parse("server_dev", "--no-auto-restart")
            if field.name not in available or not isinstance(field.default, bool):
                continue
            if field.name == "dry_run" or field.name not in base.to_dict():
                continue  # Applies to one run and is not saved.
            value = not getattr(base, field.name)
            try:
                config = replace(base, _loading_saved_config=False, **{**COMPANIONS.get(field.name, {}), field.name: value})
            except ValueError:
                continue  # Not available with this profile, or needs another option.
            if getattr(config, field.name) != value:
                continue  # Saved as another setting on this profile.
            with self.subTest(field=field.name):
                self.assertEqual(getattr(self.rerun(config), field.name), value)
            checked.add(field.name)
        self.assertGreater(len(checked), 40)

    def test_option_values_are_quoted_as_single_arguments(self):
        args = OptionList()
        args.add("--name", "two words")
        args.value("--empty", "")
        args.switch("--off", False)
        args.toggle("--unset", None)
        args.toggle("--backup", False)
        args.each("--dns", ["192.0.2.1", "192.0.2.2"])
        args.specs("--storage", [["data", "pool", 32]])
        args.dashed("--git-name", "-name")
        self.assertEqual(args, [
            "--name 'two words'", "--no-backup", "--dns 192.0.2.1", "--dns 192.0.2.2",
            "--storage data pool 32", "--git-name=-name",
        ])

    def test_rerun_command_omits_passwords(self):
        config = self.parse("server_dev", "--password", "test-only setup password", "--samba", "--share", "read",
                            "media", "/srv/media", "alice:test-only share password,bob")
        with patch.object(config, "smb_mounts", [["/mnt/x", "192.0.2.5", "carol:test-only mount password", "x", "/"]]):
            command = " ".join(config.to_setup_command())
            target = " ".join(config.to_remote_args())
        self.assertNotIn("test-only", command)
        self.assertIn("--credential bob [REDACTED]", command)
        for secret in ("setup", "share", "mount"):
            self.assertIn(f"test-only {secret} password", target)


if __name__ == "__main__":
    unittest.main()
