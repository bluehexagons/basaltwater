"""Tests for the managed Codex and Claude Code session security policies."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from common.agent_security_steps import (
    _check_claude_sandbox,
    configure_agent_user_security,
    configure_claude_security_policy,
    configure_codex_security_policy,
)
from common.agent_steps import AGENT_CLI_SOURCE
from lib.config import SetupConfig
from plugins.common import (
    extend_agent_steps,
    get_common_steps,
    get_custom_step_functions,
)


class TestCodexSecurityPolicy(unittest.TestCase):
    def _config(
        self, *, hardened: bool = False, nopasswd: bool = False
    ) -> SetupConfig:
        return SetupConfig(
            host="testhost",
            username="agent",
            system_type="agent_vm",
            machine_type="vm",
            install_codex=True,
            harden_agent=hardened,
            nopasswd=nopasswd,
        )

    def _configure(
        self, directory: str, *, hardened: bool = False, nopasswd: bool = False
    ) -> None:
        with patch(
            "common.agent_security_steps.CODEX_SYSTEM_CONFIG_DIR", directory
        ), patch("common.agent_security_steps.os.chown"):
            configure_codex_security_policy(
                self._config(hardened=hardened, nopasswd=nopasswd)
            )

    def test_standard_policy_uses_auto_review_and_workspace_permissions(self):
        with tempfile.TemporaryDirectory() as temporary:
            policy_dir = os.path.join(temporary, "codex")
            self._configure(policy_dir)

            with open(
                os.path.join(policy_dir, "config.toml"), "rb"
            ) as file_obj:
                config = tomllib.load(file_obj)
            requirements_path = os.path.join(policy_dir, "requirements.toml")
            self.assertFalse(os.path.exists(requirements_path))

        self.assertEqual(config["approval_policy"], "on-request")
        self.assertEqual(config["approvals_reviewer"], "auto_review")
        self.assertEqual(config["default_permissions"], ":workspace")
        self.assertFalse(config["sandbox_workspace_write"]["network_access"])
        self.assertEqual(config["mcp_servers"]["basaltwater-tasks"], {
            "command": "/usr/bin/python3",
            "args": [AGENT_CLI_SOURCE, "agent", "tasks", "mcp", "--allow-write"],
        })

    def test_nopasswd_keeps_capable_standard_codex_policy(self):
        with tempfile.TemporaryDirectory() as temporary:
            policy_dir = os.path.join(temporary, "codex")
            self._configure(policy_dir, nopasswd=True)

            with open(
                os.path.join(policy_dir, "config.toml"), "rb"
            ) as file_obj:
                config = tomllib.load(file_obj)

            self.assertFalse(
                os.path.exists(os.path.join(policy_dir, "requirements.toml"))
            )

        self.assertEqual(config["approval_policy"], "on-request")
        self.assertEqual(config["approvals_reviewer"], "auto_review")
        self.assertEqual(config["default_permissions"], ":workspace")
        self.assertNotIn("allow_login_shell", config)
        self.assertNotIn("features", config)

    def test_hardened_policy_disables_approval_escalation_and_active_tools(self):
        with tempfile.TemporaryDirectory() as temporary:
            policy_dir = os.path.join(temporary, "codex")
            self._configure(policy_dir, hardened=True)

            with open(
                os.path.join(policy_dir, "config.toml"), "rb"
            ) as file_obj:
                config = tomllib.load(file_obj)
            with open(
                os.path.join(policy_dir, "requirements.toml"), "rb"
            ) as file_obj:
                requirements = tomllib.load(file_obj)

        self.assertEqual(config["approval_policy"], "never")
        self.assertFalse(config["allow_login_shell"])
        profile_name = config["default_permissions"]
        self.assertEqual(profile_name, "basaltwater_hardened_workspace")
        self.assertFalse(
            config["shell_environment_policy"]["ignore_default_excludes"]
        )
        self.assertEqual(requirements["allowed_approval_policies"], ["never"])
        self.assertEqual(requirements["allowed_web_search_modes"], [])
        self.assertTrue(requirements["allow_managed_hooks_only"])
        self.assertFalse(requirements["allow_browser_and_computer_use"])
        self.assertFalse(requirements["allow_remote_control"])
        self.assertTrue(
            requirements["allowed_permission_profiles"][profile_name]
        )
        self.assertNotIn(
            ":workspace", requirements["allowed_permission_profiles"]
        )
        self.assertFalse(
            requirements["permissions"][profile_name]["network"]["enabled"]
        )
        self.assertIn("~/.ssh", requirements["permissions"]["filesystem"]["deny_read"])
        self.assertIn(
            "~/.config/basaltwater/git/credentials",
            requirements["permissions"]["filesystem"]["deny_read"],
        )
        self.assertIn(
            "~/.config/gh",
            requirements["permissions"]["filesystem"]["deny_read"],
        )
        self.assertIn(
            "~/.codex/auth.json",
            requirements["permissions"]["filesystem"]["deny_read"],
        )
        for path in (
            "~/.config/antigravity/byok-secrets.json",
            "~/.gemini/antigravity-acp",
            "~/.gemini/antigravity-cli",
            "~/.gemini/antigravity-ide",
            "~/.t3/userdata/providers/antigravity",
        ):
            self.assertIn(path, requirements["permissions"]["filesystem"]["deny_read"])
        self.assertNotIn("~/.gemini/config/skills", requirements["permissions"]["filesystem"]["deny_read"])
        self.assertNotIn("~/.gemini/AGENTS.md", requirements["permissions"]["filesystem"]["deny_read"])
        self.assertFalse(requirements["features"]["apps"])
        self.assertFalse(requirements["features"]["plugins"])
        self.assertFalse(requirements["features"]["browser_use"])
        self.assertEqual(requirements["mcp_servers"], {})
        self.assertNotIn("mcp_servers", config)

    def test_rerun_can_switch_an_basaltwater_owned_policy(self):
        with tempfile.TemporaryDirectory() as temporary:
            policy_dir = os.path.join(temporary, "codex")
            self._configure(policy_dir)
            self._configure(policy_dir, hardened=True)
            with open(
                os.path.join(policy_dir, "requirements.toml"), "rb"
            ) as file_obj:
                requirements = tomllib.load(file_obj)

        self.assertEqual(requirements["allowed_approval_policies"], ["never"])

    def test_returning_to_standard_removes_managed_requirements(self):
        with tempfile.TemporaryDirectory() as temporary:
            policy_dir = os.path.join(temporary, "codex")
            self._configure(policy_dir, hardened=True)
            self._configure(policy_dir)

            with open(
                os.path.join(policy_dir, "config.toml"), "rb"
            ) as file_obj:
                config = tomllib.load(file_obj)

            self.assertFalse(
                os.path.exists(os.path.join(policy_dir, "requirements.toml"))
            )

        self.assertEqual(config["approval_policy"], "on-request")

    def test_standard_preserves_unmanaged_policy(self):
        with tempfile.TemporaryDirectory() as temporary:
            policy_dir = os.path.join(temporary, "codex")
            os.makedirs(policy_dir)
            os.chmod(policy_dir, 0o755)
            with open(
                os.path.join(policy_dir, "config.toml"), "w", encoding="utf-8"
            ) as file_obj:
                file_obj.write('approval_policy = "never"\n')
            os.chmod(os.path.join(policy_dir, "config.toml"), 0o644)

            self._configure(policy_dir)

            with open(
                os.path.join(policy_dir, "config.toml"),
                "r",
                encoding="utf-8",
            ) as file_obj:
                existing = file_obj.read()

        self.assertEqual(existing, 'approval_policy = "never"\n')

    def test_standard_preserves_unmanaged_requirements(self):
        with tempfile.TemporaryDirectory() as temporary:
            policy_dir = os.path.join(temporary, "codex")
            os.makedirs(policy_dir)
            os.chmod(policy_dir, 0o755)
            requirements_path = os.path.join(policy_dir, "requirements.toml")
            with open(requirements_path, "w", encoding="utf-8") as file_obj:
                file_obj.write('allowed_approval_policies = ["never"]\n')
            os.chmod(requirements_path, 0o644)

            self._configure(policy_dir)

            with open(requirements_path, "r", encoding="utf-8") as file_obj:
                existing = file_obj.read()

        self.assertEqual(existing, 'allowed_approval_policies = ["never"]\n')

    def test_hardened_refuses_to_replace_unmanaged_policy(self):
        with tempfile.TemporaryDirectory() as temporary:
            policy_dir = os.path.join(temporary, "codex")
            os.makedirs(policy_dir)
            os.chmod(policy_dir, 0o755)
            with open(
                os.path.join(policy_dir, "config.toml"), "w", encoding="utf-8"
            ) as file_obj:
                file_obj.write('approval_policy = "never"\n')
            os.chmod(os.path.join(policy_dir, "config.toml"), 0o644)

            with self.assertRaisesRegex(
                RuntimeError, "Refusing to replace unmanaged Codex policy"
            ):
                self._configure(policy_dir, hardened=True)

    def test_preflights_both_policy_files_before_writing(self):
        with tempfile.TemporaryDirectory() as temporary:
            policy_dir = os.path.join(temporary, "codex")
            os.makedirs(policy_dir)
            os.chmod(policy_dir, 0o755)
            with open(
                os.path.join(policy_dir, "requirements.toml"),
                "w",
                encoding="utf-8",
            ) as file_obj:
                file_obj.write('allowed_approval_policies = ["never"]\n')
            os.chmod(os.path.join(policy_dir, "requirements.toml"), 0o644)

            with self.assertRaisesRegex(
                RuntimeError, "Refusing to replace unmanaged Codex policy"
            ):
                self._configure(policy_dir, hardened=True)

            self.assertFalse(
                os.path.exists(os.path.join(policy_dir, "config.toml"))
            )

    def test_refuses_symlinked_policy_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            real_dir = os.path.join(temporary, "real")
            policy_dir = os.path.join(temporary, "codex")
            os.makedirs(real_dir)
            os.symlink(real_dir, policy_dir)

            with self.assertRaisesRegex(
                RuntimeError, "Refusing unsafe Codex policy directory"
            ):
                self._configure(policy_dir)

    def test_refuses_writable_policy_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            policy_dir = os.path.join(temporary, "codex")
            os.makedirs(policy_dir)
            os.chmod(policy_dir, 0o777)

            with self.assertRaisesRegex(
                RuntimeError, "Refusing unsafe Codex policy directory"
            ):
                self._configure(policy_dir)

    def test_refuses_writable_managed_policy_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            policy_dir = os.path.join(temporary, "codex")
            os.makedirs(policy_dir)
            os.chmod(policy_dir, 0o755)
            config_path = os.path.join(policy_dir, "config.toml")
            with open(config_path, "w", encoding="utf-8") as file_obj:
                file_obj.write(
                    "# Managed by basaltwater coding-agent security policy.\n"
                )
            os.chmod(config_path, 0o666)

            with self.assertRaisesRegex(
                RuntimeError, "Refusing unsafe Codex policy path"
            ):
                self._configure(policy_dir, hardened=True)

    def test_hardened_writes_requirements_before_overridable_defaults(self):
        with tempfile.TemporaryDirectory() as temporary:
            policy_dir = os.path.join(temporary, "codex")
            with patch(
                "common.agent_security_steps.CODEX_SYSTEM_CONFIG_DIR",
                policy_dir,
            ), patch(
                "common.agent_security_steps.os.chown"
            ), patch(
                "common.agent_security_steps._write_managed_codex_policy"
            ) as mock_write:
                configure_codex_security_policy(self._config(hardened=True))

        written_names = [
            os.path.basename(invocation.args[0])
            for invocation in mock_write.call_args_list
        ]
        self.assertEqual(written_names, ["requirements.toml", "config.toml"])


def _completed(returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], returncode, stdout="", stderr="")


class TestClaudeSecurityPolicy(unittest.TestCase):
    POLICY = os.path.join("managed-settings.d", "90-basaltwater-hardened.json")

    def _config(self, *, hardened: bool = False) -> SetupConfig:
        return SetupConfig(
            host="testhost",
            username="agent",
            system_type="agent_vm",
            machine_type="vm",
            install_claude=True,
            harden_agent=hardened,
        )

    def _configure(
        self,
        directory: str,
        *,
        hardened: bool = False,
        missing: tuple[list[str], ...] = ([],),
    ):
        with patch(
            "common.agent_security_steps.CLAUDE_MANAGED_SETTINGS_DIR", directory
        ), patch("common.agent_security_steps.os.chown"), patch(
            "common.agent_security_steps.missing_packages", side_effect=list(missing)
        ), patch(
            "common.agent_security_steps.run", return_value=_completed()
        ) as mock_run, redirect_stdout(io.StringIO()):
            configure_claude_security_policy(self._config(hardened=hardened))
        return mock_run

    def _write(self, path: str, content: str, mode: int = 0o644) -> None:
        os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
        with open(path, "w", encoding="utf-8") as file_obj:
            file_obj.write(content)
        os.chmod(path, mode)

    def _read_policy(self, directory: str) -> dict:
        with open(os.path.join(directory, self.POLICY), encoding="utf-8") as file_obj:
            return json.load(file_obj)

    def test_hardened_policy_enforces_sandbox_and_managed_rules(self):
        with tempfile.TemporaryDirectory() as temporary:
            policy_dir = os.path.join(temporary, "claude-code")
            mock_run = self._configure(policy_dir, hardened=True)
            settings = self._read_policy(policy_dir)
            policy_mode = stat.S_IMODE(os.stat(os.path.join(policy_dir, self.POLICY)).st_mode)
            directory_modes = {
                stat.S_IMODE(os.stat(path).st_mode)
                for path in (policy_dir, os.path.join(policy_dir, "managed-settings.d"))
            }

        self.assertEqual(policy_mode, 0o644)
        self.assertEqual(directory_modes, {0o755})
        permissions = settings["permissions"]
        self.assertEqual(permissions["disableBypassPermissionsMode"], "disable")
        self.assertEqual(permissions["disableAutoMode"], "disable")
        for rule in (
            "WebFetch",
            "WebSearch",
            "Read(~/.ssh/**)",
            "Edit(~/.ssh/**)",
            "Read(//run/secrets/**)",
            "Read(//**/*.env)",
            "Read(~/.claude/.credentials.json)",
            "Read(~/.config/antigravity/byok-secrets.json)",
            "Edit(~/.config/antigravity/byok-secrets.json)",
            "Read(~/.gemini/antigravity-acp/**)",
            "Edit(~/.gemini/antigravity-cli/**)",
            "Read(~/.gemini/antigravity-ide/**)",
            "Read(~/.t3/userdata/providers/antigravity/**)",
            "Read(~/.config/basaltwater/git/credentials)",
        ):
            self.assertIn(rule, permissions["deny"])
        self.assertNotIn("Read(~/.gemini/config/skills/**)", permissions["deny"])
        self.assertNotIn("Read(~/.gemini/AGENTS.md)", permissions["deny"])
        self.assertNotIn("Edit(//**/*.env)", permissions["deny"])
        self.assertTrue(settings["allowManagedPermissionRulesOnly"])
        self.assertTrue(settings["allowManagedHooksOnly"])
        self.assertTrue(settings["allowManagedMcpServersOnly"])
        self.assertEqual(settings["allowedMcpServers"], [])
        self.assertTrue(settings["disableRemoteControl"])
        self.assertTrue(settings["disableClaudeAiConnectors"])
        self.assertEqual(settings["env"], {"DISABLE_AUTOUPDATER": "1"})
        # A marketplace allowlist would also block Basaltwater's ~/.claude/skills.
        self.assertNotIn("strictKnownMarketplaces", settings)
        sandbox = settings["sandbox"]
        self.assertTrue(sandbox["enabled"])
        self.assertTrue(sandbox["failIfUnavailable"])
        self.assertFalse(sandbox["allowUnsandboxedCommands"])
        self.assertTrue(sandbox["filesystem"]["allowManagedReadPathsOnly"])
        self.assertIn("~/.ssh", sandbox["filesystem"]["denyRead"])
        self.assertIn("/run/secrets", sandbox["filesystem"]["denyRead"])
        self.assertNotIn("/**/*.env", sandbox["filesystem"]["denyRead"])
        self.assertTrue(sandbox["network"]["allowManagedDomainsOnly"])
        self.assertTrue(sandbox["network"]["strictAllowlist"])
        self.assertNotIn("allowedDomains", sandbox["network"])
        mock_run.assert_called_once()
        self.assertEqual(
            mock_run.call_args.args[0][:6],
            ["runuser", "-u", "agent", "--", "bwrap", "--unshare-all"],
        )

    def test_hardened_rerun_keeps_an_unchanged_policy(self):
        with tempfile.TemporaryDirectory() as temporary:
            policy_dir = os.path.join(temporary, "claude-code")
            self._configure(policy_dir, hardened=True)
            with patch("common.agent_security_steps.write_text_atomic") as mock_write:
                self._configure(policy_dir, hardened=True)

        mock_write.assert_not_called()

    def test_hardened_installs_missing_sandbox_packages(self):
        with tempfile.TemporaryDirectory() as temporary:
            policy_dir = os.path.join(temporary, "claude-code")
            mock_run = self._configure(
                policy_dir, hardened=True, missing=(["bubblewrap"], [])
            )
            self.assertTrue(os.path.exists(os.path.join(policy_dir, self.POLICY)))

        install = mock_run.call_args_list[0]
        self.assertEqual(install.args[0][:2], ["apt-get", "install"])
        self.assertEqual(install.args[0][-1], "bubblewrap")
        self.assertEqual(install.kwargs["env"]["DEBIAN_FRONTEND"], "noninteractive")

    def test_hardened_stops_before_writing_without_sandbox_packages(self):
        with tempfile.TemporaryDirectory() as temporary:
            policy_dir = os.path.join(temporary, "claude-code")
            with self.assertRaisesRegex(RuntimeError, "sandbox packages are unavailable: socat"):
                self._configure(policy_dir, hardened=True, missing=(["socat"], ["socat"]))

            self.assertFalse(os.path.exists(policy_dir))

    def test_standard_removes_only_the_basaltwater_drop_in(self):
        with tempfile.TemporaryDirectory() as temporary:
            policy_dir = os.path.join(temporary, "claude-code")
            self._configure(policy_dir, hardened=True)
            administrator = os.path.join(policy_dir, "managed-settings.json")
            drop_in = os.path.join(policy_dir, "managed-settings.d", "50-site.json")
            self._write(administrator, '{"forceLoginMethod": "console"}\n')
            self._write(drop_in, '{"cleanupPeriodDays": 14}\n')

            self._configure(policy_dir)

            self.assertFalse(os.path.exists(os.path.join(policy_dir, self.POLICY)))
            self.assertTrue(os.path.exists(administrator))
            self.assertTrue(os.path.exists(drop_in))

    def test_standard_without_a_drop_in_leaves_policy_directories_alone(self):
        with tempfile.TemporaryDirectory() as temporary:
            policy_dir = os.path.join(temporary, "claude-code")
            os.makedirs(policy_dir)
            os.chmod(policy_dir, 0o775)

            self._configure(policy_dir)

            self.assertEqual(os.listdir(policy_dir), [])
            self.assertEqual(stat.S_IMODE(os.stat(policy_dir).st_mode), 0o775)

    def test_refuses_symlinked_policy_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            real_dir = os.path.join(temporary, "real")
            policy_dir = os.path.join(temporary, "claude-code")
            os.makedirs(real_dir)
            os.symlink(real_dir, policy_dir)

            with self.assertRaisesRegex(
                RuntimeError, "Refusing unsafe Claude Code policy directory"
            ):
                self._configure(policy_dir, hardened=True)

            self.assertEqual(os.listdir(real_dir), [])

    def test_refuses_writable_drop_in_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            policy_dir = os.path.join(temporary, "claude-code")
            drop_in_dir = os.path.join(policy_dir, "managed-settings.d")
            os.makedirs(drop_in_dir)
            os.chmod(policy_dir, 0o755)
            os.chmod(drop_in_dir, 0o777)

            with self.assertRaisesRegex(
                RuntimeError, "Refusing unsafe Claude Code policy directory"
            ):
                self._configure(policy_dir, hardened=True)

    def test_refuses_writable_policy_file_in_either_posture(self):
        for hardened in (True, False):
            with self.subTest(hardened=hardened), tempfile.TemporaryDirectory() as temporary:
                policy_dir = os.path.join(temporary, "claude-code")
                os.makedirs(policy_dir, mode=0o755)
                os.chmod(policy_dir, 0o755)
                self._write(os.path.join(policy_dir, self.POLICY), "{}\n", mode=0o666)

                with self.assertRaisesRegex(
                    RuntimeError, "Refusing unsafe Claude Code policy path"
                ):
                    self._configure(policy_dir, hardened=hardened)

    def test_dry_run_reports_without_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            policy_dir = os.path.join(temporary, "claude-code")
            output = io.StringIO()
            with patch(
                "common.agent_security_steps.CLAUDE_MANAGED_SETTINGS_DIR", policy_dir
            ), patch("common.agent_security_steps.is_dry_run", return_value=True), patch(
                "common.agent_security_steps.run"
            ) as mock_run, redirect_stdout(output):
                configure_claude_security_policy(self._config(hardened=True))

            self.assertFalse(os.path.exists(policy_dir))
        mock_run.assert_not_called()
        self.assertIn("Would enforce the hardened Claude Code policy", output.getvalue())

    def test_sandbox_check_warns_when_bubblewrap_cannot_start(self):
        errors = io.StringIO()
        with patch(
            "common.agent_security_steps.run", return_value=_completed(1)
        ), redirect_stderr(errors):
            _check_claude_sandbox("agent")

        self.assertIn("bubblewrap cannot create a sandbox for agent", errors.getvalue())

    def test_sandbox_check_rejects_an_invalid_username(self):
        with patch("common.agent_security_steps.run") as mock_run:
            with self.assertRaisesRegex(ValueError, "Invalid setup username"):
                _check_claude_sandbox("agent; true")
        mock_run.assert_not_called()


class TestCodexSecurityPolicySteps(unittest.TestCase):
    def test_policy_is_exported_as_a_custom_step(self):
        self.assertIs(
            get_custom_step_functions()["configure_codex_security_policy"],
            configure_codex_security_policy,
        )

    def test_user_policy_is_exported_and_runs_after_user_setup(self):
        self.assertIs(
            get_custom_step_functions()["configure_agent_user_security"],
            configure_agent_user_security,
        )
        config = SetupConfig(
            host="testhost",
            username="agent",
            system_type="agent_vm",
            machine_type="vm",
        )

        labels = [label for label, _step in get_common_steps(config)]

        self.assertLess(
            labels.index("Setting up user"),
            labels.index("Configuring agent user security"),
        )
        self.assertLess(
            labels.index("Configuring agent user security"),
            labels.index("Generating SSH key for user"),
        )

    def test_policy_runs_before_t3_code_starts(self):
        config = SetupConfig(
            host="testhost",
            username="agent",
            system_type="agent_vm",
            machine_type="vm",
            install_codex=True,
            web_interfaces=["t3code"],
        )
        steps = []

        extend_agent_steps(config, steps)

        labels = [label for label, _step in steps]
        self.assertLess(
            labels.index("Configuring Codex security policy"),
            labels.index("Installing T3 Code web interface"),
        )

    def test_claude_policy_is_exported_as_a_custom_step(self):
        self.assertIs(
            get_custom_step_functions()["configure_claude_security_policy"],
            configure_claude_security_policy,
        )

    def test_claude_policy_runs_before_t3_code_starts(self):
        config = SetupConfig(
            host="testhost",
            username="agent",
            system_type="agent_vm",
            machine_type="vm",
            install_claude=True,
            web_interfaces=["t3code"],
        )
        steps = []

        extend_agent_steps(config, steps)

        labels = [label for label, _step in steps]
        self.assertLess(
            labels.index("Configuring Claude Code security policy"),
            labels.index("Installing T3 Code web interface"),
        )

    def test_claude_policy_step_requires_claude(self):
        config = SetupConfig(
            host="testhost",
            username="agent",
            system_type="agent_vm",
            machine_type="vm",
            install_codex=True,
            web_interfaces=["t3code"],
        )
        steps = []

        extend_agent_steps(config, steps)

        self.assertNotIn(
            "Configuring Claude Code security policy",
            [label for label, _step in steps],
        )


if __name__ == "__main__":
    unittest.main()
