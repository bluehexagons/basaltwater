"""Claude Code installation and configuration on an existing agent host."""

from __future__ import annotations

import io
import os
from pathlib import Path
import pwd
import shlex
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from common import agent_steps
from lib.config import SetupConfig
from lib.vendor_installer import installer_command


class ClaudeSetupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = SetupConfig(
            host="agent.example", username="agent", system_type="agent_code_vm",
            agent_tools=["codex", "claude", "opencode", "antigravity"], web_interfaces=["t3code"],
        )
        self.binary = self.home / ".local/bin/claude"
        self.binary.parent.mkdir(parents=True)
        self.settings = self.home / ".claude/settings.json"
        self.payload = self.home / "payload"
        self.source = self.payload / "config/claude"
        self.source.mkdir(parents=True)
        self.enterContext(patch.object(agent_steps, "get_user_home", return_value=str(self.home)))
        self.enterContext(patch.object(agent_steps, "REMOTE_AGENT_PAYLOAD_DIR", str(self.payload)))
        self.enterContext(patch.object(agent_steps, "is_dry_run", return_value=False))
        self.enterContext(patch.object(agent_steps, "_ensure_agent_shell_path"))
        user = pwd.getpwuid(os.getuid())
        account = pwd.struct_passwd((*user[:5], str(self.home), user.pw_shell))
        self.enterContext(patch.object(agent_steps.pwd, "getpwnam", return_value=account))
        self.root = self.enterContext(patch.object(agent_steps, "run", return_value=subprocess.CompletedProcess([], 0)))
        self.enterContext(patch.dict(os.environ))

    def test_skills_before_cli_create_private_claude_home_and_preserve_existing_mode(self) -> None:
        args = (self.config.username, ["claude"], ("basaltwater-t3code",))
        self.assertTrue(agent_steps.install_managed_agent_skills(*args))
        self.assertEqual(self.settings.parent.stat().st_mode & 0o777, 0o700)
        self.settings.parent.chmod(0o750)
        self.assertFalse(agent_steps.install_managed_agent_skills(*args))
        self.assertEqual(self.settings.parent.stat().st_mode & 0o777, 0o750)

    def test_native_install_and_reuse_require_a_working_binary(self) -> None:
        calls = []

        def login(user, home, command, *, command_stdout_only=False, **kwargs):
            self.assertEqual((user, home), ("agent", str(self.home)))
            calls.append(command)
            if command == installer_command("claude"):
                self.assertEqual(self.settings.parent.stat().st_mode & 0o777, 0o700)
                self.binary.write_text('#!/bin/sh\n[ "$1" = --version ] || exit 1\necho "2.1.347 (Claude Code)"\n')
                self.binary.chmod(0o700)
                return subprocess.CompletedProcess([], 0)
            self.assertTrue(command_stdout_only)
            return subprocess.run(
                ["/bin/bash", "-c", "echo welcome >&2; claude() { return 99; }; " + command],
                env={"HOME": home, "PATH": home}, text=True, **kwargs,
            )

        with (
            patch.object(agent_steps, "missing_packages", return_value=[]),
            patch.object(agent_steps, "_run_as_login_user", side_effect=login),
            redirect_stdout(io.StringIO()) as output,
        ):
            agent_steps.install_claude(self.config)
            agent_steps.install_claude(self.config)
        self.assertEqual(calls.count(installer_command("claude")), 1)
        self.assertEqual(calls.count(shlex.join([str(self.binary), "--version"])), 2)
        self.assertIn("2.1.347", output.getvalue())
        self.assertNotIn("welcome", output.getvalue())

    def test_failed_probe_does_not_reinstall_or_print_provider_output(self) -> None:
        for result in (
            subprocess.CompletedProcess([], 1, "2.1.347 (Claude Code)", "private-fixture"),
            subprocess.CompletedProcess([], 0, "private-fixture", ""),
            TimeoutError("private-fixture"),
        ):
            with (
                self.subTest(result=type(result)),
                patch.object(agent_steps, "_tool_path", return_value="/opt/vendor tools/claude"),
                patch.object(agent_steps, "_run_as_login_user", side_effect=[result]) as login,
                redirect_stdout(io.StringIO()) as output,
                self.assertRaisesRegex(RuntimeError, "Claude Code version check failed") as error,
            ):
                agent_steps.install_claude(self.config)
            self.assertEqual(login.call_args.args[2], "'/opt/vendor tools/claude' --version")
            self.assertNotIn("private-fixture", str(error.exception) + output.getvalue())
            self.root.assert_not_called()

    def test_broken_launcher_is_preserved(self) -> None:
        self.binary.symlink_to(self.home / "missing")
        with patch.object(agent_steps, "_tool_path", return_value=None), self.assertRaisesRegex(
            RuntimeError, "existing entry",
        ):
            agent_steps.install_claude(self.config)
        self.root.assert_not_called()
        self.assertTrue(self.binary.is_symlink())

    def test_config_refresh_preserves_private_directories_and_unrelated_login(self) -> None:
        self.settings.parent.mkdir(mode=0o700)
        self.settings.write_text("{}")
        credential = self.settings.with_name(".credentials.json")
        credential.write_text("private-fixture")
        self.source.chmod(0o755)
        (self.source / "settings.json").write_text('{"model":"sonnet"}')
        (self.source / "commands").mkdir()
        script = self.source / "commands/review"
        script.write_text("example")
        script.chmod(0o755)
        with patch.object(agent_steps, "_chown_path") as recursive:
            agent_steps.copy_agent_tooling_payload(self.config)
        recursive.assert_not_called()
        self.assertEqual(credential.read_text(), "private-fixture")
        self.assertEqual(self.settings.read_text(), '{"model":"sonnet"}')
        self.assertEqual(self.settings.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.settings.parent / "commands/review").stat().st_mode & 0o777, 0o700)
        self.assertFalse(self.payload.exists())

    def test_preflight_rejects_linked_settings_before_any_payload_write(self) -> None:
        self.settings.parent.mkdir()
        credential = self.settings.with_name(".credentials.json")
        credential.write_text("private-fixture")
        self.settings.hardlink_to(credential)
        (self.source / "CLAUDE.md").write_text("guidance")
        (self.source / "settings.json").write_text("{}")
        with self.assertRaisesRegex(RuntimeError, "unsafe agent destination"):
            agent_steps.copy_agent_tooling_payload(self.config)
        self.assertEqual(credential.read_text(), "private-fixture")
        self.assertFalse(self.settings.with_name("CLAUDE.md").exists())
        self.assertFalse(self.payload.exists())

    def test_credential_seed_leaves_linked_files_untouched(self) -> None:
        self.settings.parent.mkdir()
        self.settings.write_text("{}")
        self.settings.chmod(0o640)
        self.settings.with_name(".credentials.json").hardlink_to(self.settings)
        source = self.payload / "secrets/claude/.credentials.json"
        source.parent.mkdir(parents=True)
        source.write_text("private-fixture")
        with self.assertRaisesRegex(RuntimeError, "unsafe agent credential"):
            agent_steps.copy_agent_tooling_payload(self.config)
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.settings.read_text(), "{}")
        self.assertFalse(self.payload.exists())
