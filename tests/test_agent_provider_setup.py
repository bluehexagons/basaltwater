"""Provider installation, controller configuration and credential boundaries."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from common import agent_steps
from lib import setup_common
from lib.config import SetupConfig
from lib.vendor_installer import installer_command


class ProviderSetupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.payload = self.home / "payload"
        self.config = SetupConfig(
            host="agent.example", username="fixture", system_type="agent_vm",
            agent_tools=["codex", "opencode", "claude"], copy_agent_config=True,
            git_identity_source="none",
        )
        self.enterContext(patch.object(setup_common, "_local_user_home", return_value=str(self.home)))
        self.enterContext(patch.object(agent_steps, "get_user_home", return_value=str(self.home)))
        self.enterContext(patch.object(agent_steps, "is_dry_run", return_value=False))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))

    def stage(self) -> None:
        setup_common.prepare_agent_payload(self.config, str(self.payload))

    def test_codex_config_skips_provider_secrets_and_keeps_guidance(self) -> None:
        source = self.home / ".codex"
        source.mkdir()
        (source / "AGENTS.md").write_text("guidance")
        settings = source / "config.toml"
        target = self.payload / "config/codex"
        for key in (
            "model_providers.fixture.experimental_bearer_token", "profiles.demo.model_provider",
            "mcp_servers.demo.http_headers.Authorization", "mcp_servers.demo.oauth.client_secret",
            "mcp_servers.demo.env.SERVICE_KEY", "shell_environment_policy.set.SERVICE_KEY",
            "forced_login_workspace_id", "openai_base_url", "otel.exporter.otlp-http.headers.key",
        ):
            with self.subTest(key=key):
                settings.write_text(f'{key} = "private-fixture"\n')
                self.stage()
                self.assertFalse((target / "config.toml").exists())
                self.assertEqual((target / "AGENTS.md").read_text(), "guidance")
                self.assertNotIn("private-fixture", self.output.getvalue())
        settings.write_text('model = "example"\nmodel_auto_compact_token_limit = 100000\n')
        self.stage()
        self.assertEqual((target / "config.toml").read_bytes(), settings.read_bytes())
        self.assertEqual((target / "config.toml").stat().st_mode & 0o777, 0o600)

    def test_codex_and_opencode_mcp_urls_with_embedded_credentials_stay_local(self) -> None:
        codex = self.home / ".codex/config.toml"
        opencode = self.home / ".config/opencode/opencode.json"
        for path in (codex, opencode):
            path.parent.mkdir(parents=True)
        for url in (
            "https://user:private-fixture@mcp.example/",
            "https://mcp.example/?key=private-fixture",
            "https://mcp.example/#private-fixture",
            "https://[private-fixture",
            "https://mcp.example/",
        ):
            with self.subTest(url=url):
                codex.write_text(f'mcp_servers.demo.url = "{url}"')
                opencode.write_text(json.dumps({"mcp": {"servers": {"demo": {"url": url}}}}))
                self.stage()
                for tool, source in (("codex", codex), ("opencode", opencode)):
                    target = self.payload / "config" / tool / source.name
                    self.assertEqual(target.exists(), url == "https://mcp.example/")
                self.assertNotIn("private-fixture", self.output.getvalue())

    def test_invalid_or_linked_codex_source_stops_before_transfer(self) -> None:
        source = self.home / ".codex"
        source.mkdir()
        (source / "config.toml").write_text('model = "private-fixture"\nmodel = 1')
        with self.assertRaisesRegex(ValueError, "Invalid Codex config") as error:
            self.stage()
        self.assertNotIn("private-fixture", str(error.exception))
        source.rename(self.home / "other")
        source.symlink_to(self.home / "other")
        with self.assertRaisesRegex(ValueError, "symlinked source"):
            self.stage()
        self.assertFalse((self.payload / "config/codex/config.toml").exists())

    def test_personal_skills_exclude_controller_logins_and_managed_bundles(self) -> None:
        for folder in (".codex", ".claude", ".config/opencode"):
            skills = self.home / folder / "skills"
            personal = skills / "personal"
            personal.mkdir(parents=True)
            (personal / "SKILL.md").write_text("guidance")
            for name in (".env", ".env.local", "auth.json", ".credentials.json", ".npmrc", "hosts.yml"):
                (personal / name).write_text("private-fixture")
            (skills / "managed").mkdir()
            (skills / "managed/SKILL.md").write_text("---\nmetadata:\n  managed-by: basaltwater\n---\n")
        system = self.home / ".codex/skills/.system"
        system.mkdir()
        (system / "SKILL.md").write_text("system")
        self.stage()
        for tool in ("codex", "claude", "opencode"):
            skills = self.payload / "config" / tool / "skills"
            self.assertEqual(list(skills.iterdir()), [skills / "personal"])
            self.assertEqual(list((skills / "personal").iterdir()), [skills / "personal/SKILL.md"])

    def test_setup_filters_provider_environment_without_changing_the_controller(self) -> None:
        overrides = dict.fromkeys((
            "OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_BASE_URL", "CODEX_HOME",
            "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_CONFIG_DIR",
            "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS",
            "GOOGLE_GEMINI_BASE_URL", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION",
            "GOOGLE_CLOUD_QUOTA_PROJECT", "GOOGLE_GENAI_USE_VERTEXAI",
            "GOOGLE_GENAI_USE_ENTERPRISE", "GCLOUD_PROJECT", "CLOUDSDK_CORE_PROJECT",
            "GEMINI_HOME", "AGY_ADC_AUTH", "AGY_ACP_CCPA_PROJECT",
            "AGY_ACP_ENABLE_OAUTH", "AGY_ACP_FORCE_FILE_STORAGE",
            "AGY_CLI_DISABLE_AUTO_UPDATE", "AGY_LLM_GATEWAY_URL",
        ), "private-fixture")
        with (
            patch.dict(os.environ, {"BASALTWATER_WORKSPACE": str(self.home), **overrides}),
            patch.object(setup_common, "copy_project_files"),
            patch.object(setup_common, "ensure_remote_sudo", return_value=True),
            patch.object(setup_common, "build_ssh_command", return_value=["ssh"]),
            patch("lib.setup_releases.stage_release_pages"),
            patch.object(setup_common, "run_streamed", return_value=0) as stream,
        ):
            self.assertEqual(setup_common.run_remote_setup(self.config), 0)
            self.assertTrue(overrides.keys().isdisjoint(stream.call_args.kwargs["env"]))
            self.assertTrue(all(os.environ[k] == v for k, v in overrides.items()))

    def test_active_github_host_token_does_not_bypass_expiry_check(self) -> None:
        hosts = self.home / "hosts.yml"
        hosts.write_text("github.com:\n    user: example\n    oauth_token: private-fixture\n"
                         "    users:\n        example:\n            refreshable_oauth_token: private-fixture\n")
        hosts.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "expiring credentials") as error:
            setup_common._github_auth_payload_from_active(str(hosts), "github.com")
        self.assertNotIn("private-fixture", str(error.exception))

    def test_codex_install_checks_real_binary_even_with_shell_function(self) -> None:
        binary = self.home / ".local/bin/codex"
        binary.parent.mkdir(parents=True)
        installs = []

        def login(user, home, command, *, command_stdout_only=False, **kwargs):
            if command == installer_command("codex"):
                installs.append(command)
                binary.write_text('#!/bin/sh\n[ "$1" = --version ] || exit 1\necho "codex-cli 0.177.4"\n')
                binary.chmod(0o700)
                return subprocess.CompletedProcess([], 0)
            self.assertTrue(command_stdout_only)
            return subprocess.run(
                ["/bin/bash", "-c", "codex() { return 99; }; " + command],
                env={"HOME": home, "PATH": home}, text=True, **kwargs,
            )

        with (
            patch.dict(os.environ),
            patch.object(agent_steps, "missing_packages", return_value=[]),
            patch.object(agent_steps, "_run_as_login_user", side_effect=login),
            patch.object(agent_steps, "run"),
            patch.object(agent_steps, "_prepare_agent_local_bin"),
            patch.object(agent_steps, "_ensure_agent_shell_path"),
        ):
            agent_steps.install_codex(self.config)
            agent_steps.install_codex(self.config)
            self.assertIn("0.177.4", self.output.getvalue())
            binary.write_text("#!/bin/sh\necho private-fixture\n")
            with self.assertRaisesRegex(RuntimeError, "Codex CLI version check failed") as error:
                agent_steps.install_codex(self.config)
            self.assertNotIn("private-fixture", str(error.exception) + self.output.getvalue())
            binary.unlink()
            binary.symlink_to(self.home / "missing")
            with self.assertRaisesRegex(RuntimeError, "existing entry"):
                agent_steps.install_codex(self.config)
            self.assertTrue(binary.is_symlink())
            self.assertEqual(len(installs), 1)
