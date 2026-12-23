"""Tests for the name-only Antigravity credential and routing source probe."""

from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from lib.agent.auth import (
    _remote_status_script,
    run_agent_auth_status,
    set_agent_credential,
)
from lib.agent.cli import add_agent_subparser, inspect_agent_tools, run_agent_command
from lib.antigravity_auth_sources import (
    describe_antigravity_auth_source,
    inspect_antigravity_auth_sources,
)


SECRET = "private-fixture-value"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _write_json(path: Path, value: object) -> Path:
    return _write(path, json.dumps(value))


def _status_script(home: str) -> str:
    """Point the inlined probe at a temporary admin_settings.json path."""
    script = _remote_status_script("antigravity", "github.com")
    default = "ANTIGRAVITY_ADMIN_SETTINGS_PATH = '/etc/antigravity/admin_settings.json'"
    assert script.count(default) == 1
    return script.replace(
        default,
        f"ANTIGRAVITY_ADMIN_SETTINGS_PATH = {os.path.join(home, 'etc-admin.json')!r}",
    )


class AntigravityAuthSourceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.home = Path(self._temporary.name) / "home"
        self.admin = Path(self._temporary.name) / "admin_settings.json"
        self.home.mkdir()
        environment = patch.dict(os.environ, {"HOME": str(self.home)}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def _inspect(self) -> list[dict]:
        return inspect_antigravity_auth_sources(str(self.home), admin_settings_path=str(self.admin))

    def test_clean_home_and_inactive_defaults_report_nothing(self) -> None:
        _write_json(self.home / ".gemini/antigravity-cli/settings.json", {
            "model": "gemini-4-neon",
            "modelProvider": "",
            "useG1Credits": False,
            "gcp": {},
            "customModelsConfig": {},
            "sandboxProxy": {},
        })
        _write_json(self.home / ".gemini/config/config.json", {"enableAdc": False})
        _write_json(self.admin, {})
        _write_json(self.home / ".t3/userdata/settings.json", {"providerInstances": {
            "agy-default": {"driver": "antigravity", "config": {"authMethod": "oauth-personal"}},
            "agy-disabled": {"driver": "antigravity", "enabled": False,
                             "config": {"authMethod": "gemini-api-key", "apiKey": SECRET}},
            "claude-work": {"driver": "claudeAgent",
                            "environment": [{"name": "GEMINI_API_KEY", "value": SECRET}]},
        }})
        self.assertEqual(self._inspect(), [])

    def test_reports_setting_and_environment_names_from_every_source(self) -> None:
        _write_json(self.home / ".gemini/antigravity-cli/settings.json", {
            "modelProvider": "gemini",
            "useG1Credits": True,
            "gcp": {"project": SECRET},
            "customModelsConfig": {"models": [SECRET]},
            "sandboxProxy": {"http": {"password": SECRET}},
            "editor": "vim",
        })
        _write_json(self.home / ".gemini/config/config.json", {"enableAdc": True, "theme": "dark"})
        _write_json(self.admin, {"gateway": {"url": f"https://{SECRET}.example"}})
        byok = _write(self.home / ".config/antigravity/byok-secrets.json", f'{{"key":"{SECRET}"}}')
        _write(self.home / ".t3/service.env",
               f"# comment\nexport GEMINI_API_KEY={SECRET}\nAGY_LLM_GATEWAY_URL=https://{SECRET}.example\nPATH=/usr/bin\n")
        unit = self.home / ".config/systemd/user"
        _write(unit / "t3code.service",
               f'[Service]\nEnvironment="GOOGLE_GEMINI_BASE_URL=https://{SECRET}.example" HOME=/fixture\n')
        _write(unit / "t3code.service.d/10-auth.conf",
               f"[Service]\nEnvironment=AGY_ADC_AUTH=true GOOGLE_CLOUD_PROJECT={SECRET}\n")
        _write(self.home / ".config/environment.d/50-agy.conf",
               f"GOOGLE_GENAI_USE_ENTERPRISE=true\nGEMINI_HOME=/{SECRET}\n")
        _write(self.home / ".config/environment.d/README", f"GEMINI_API_KEY={SECRET}\n")

        real_open = os.open

        def guarded_open(path, *args, **kwargs):
            if str(path) == str(byok):
                raise AssertionError("byok-secrets.json must not be opened")
            return real_open(path, *args, **kwargs)

        with patch("os.open", side_effect=guarded_open):
            findings = self._inspect()

        self.assertEqual(findings, [
            {"source": "cli_settings", "path": str(self.home / ".gemini/antigravity-cli/settings.json"),
             "settings": ["customModelsConfig", "gcp", "modelProvider", "sandboxProxy", "useG1Credits"]},
            {"source": "config_settings", "path": str(self.home / ".gemini/config/config.json"),
             "settings": ["enableAdc"]},
            {"source": "admin_settings", "path": str(self.admin), "configured": True},
            {"source": "byok_secrets", "path": str(byok), "present": True},
            {"source": "t3_service_env", "path": str(self.home / ".t3/service.env"),
             "environment": ["AGY_LLM_GATEWAY_URL", "GEMINI_API_KEY"]},
            {"source": "t3_service_unit", "path": str(unit / "t3code.service"),
             "environment": ["GOOGLE_GEMINI_BASE_URL"]},
            {"source": "t3_service_unit", "path": str(unit / "t3code.service.d/10-auth.conf"),
             "environment": ["AGY_ADC_AUTH", "GOOGLE_CLOUD_PROJECT"]},
            {"source": "user_environment", "path": str(self.home / ".config/environment.d/50-agy.conf"),
             "environment": ["GEMINI_HOME", "GOOGLE_GENAI_USE_ENTERPRISE"]},
        ])
        self.assertNotIn(SECRET, json.dumps(findings))
        self.assertNotIn(SECRET, "\n".join(describe_antigravity_auth_source(finding) for finding in findings))

    def test_gemini_home_replaces_default_directory(self) -> None:
        custom = self.home / "custom-gemini"
        _write_json(custom / "config/config.json", {"enableAdc": True})
        _write_json(self.home / ".gemini/config/config.json", {"enableAdc": True})
        with patch.dict(os.environ, {"GEMINI_HOME": str(custom)}):
            findings = self._inspect()
        self.assertEqual(findings, [
            {"source": "process_environment", "environment": ["GEMINI_HOME"]},
            {"source": "config_settings", "path": str(custom / "config/config.json"), "settings": ["enableAdc"]},
        ])

    def test_reports_enabled_t3_antigravity_instances(self) -> None:
        _write_json(self.home / ".t3/userdata/settings.json", {"providerInstances": {
            "agy-api": {
                "driver": "antigravity",
                "environment": [{"name": "AGY_LLM_GATEWAY_TOKEN", "value": SECRET},
                                {"name": "TZ", "value": "UTC"}],
                "config": {
                    "authMethod": "gemini-api-key",
                    "apiKey": SECRET,
                    "binaryPath": f"/{SECRET}/agy",
                    "customModels": [{"slug": SECRET}],
                },
            },
            "agy-secret-ref": {
                "driver": "antigravity",
                "config": {
                    "authMethod": "agent-platform",
                    "apiKey": {"$secret": SECRET},
                    "gcpProject": SECRET,
                    "gcpLocation": "us-central1",
                },
            },
            "agy-unknown-method": {
                "driver": "antigravity",
                "config": {"authMethod": f"secret-{SECRET}"},
            },
        }})
        findings = self._inspect()
        t3_settings = str(self.home / ".t3/userdata/settings.json")
        self.assertEqual(findings, [
            {"source": "t3_instance", "instance": "agy-api", "path": t3_settings,
             "environment": ["AGY_LLM_GATEWAY_TOKEN"], "auth_method": "gemini-api-key",
             "api_key": True, "custom_binary_path": True, "custom_models": True},
            {"source": "t3_instance", "instance": "agy-secret-ref", "path": t3_settings,
             "environment": [], "auth_method": "agent-platform", "api_key": True,
             "gcp_configured": True},
            {"source": "t3_instance", "instance": "agy-unknown-method", "path": t3_settings,
             "environment": [], "auth_method": "custom"},
        ])
        self.assertEqual(
            [describe_antigravity_auth_source(finding) for finding in findings],
            [
                "T3 instance agy-api: AGY_LLM_GATEWAY_TOKEN, authMethod=gemini-api-key, API key configured, custom binary path, custom models",
                "T3 instance agy-secret-ref: authMethod=agent-platform, API key configured, GCP settings configured",
                "T3 instance agy-unknown-method: custom auth method",
            ],
        )
        self.assertNotIn(SECRET, json.dumps(findings))

    def test_unparseable_and_non_regular_sources_are_reported_unreadable(self) -> None:
        _write(self.home / ".gemini/antigravity-cli/settings.json", "{bad")
        _write_json(self.home / ".gemini/config/config.json", ["not", "an", "object"])
        _write_json(self.admin, ["not", "an", "object"])
        byok = self.home / ".config/antigravity/byok-secrets.json"
        byok.parent.mkdir(parents=True)
        byok.symlink_to("/nonexistent")
        _write(self.home / ".t3/service.env", "x" * (4 * 1024 * 1024 + 1))
        _write_json(self.home / ".t3/userdata/settings.json", ["not", "an", "object"])
        (self.home / ".config/environment.d").mkdir(parents=True)
        os.mkfifo(self.home / ".config/environment.d/10-pipe.conf")

        findings = self._inspect()
        self.assertEqual({(finding["source"], finding["status"]) for finding in findings}, {
            ("cli_settings", "unreadable"), ("config_settings", "unreadable"),
            ("admin_settings", "unreadable"), ("byok_secrets", "unreadable"),
            ("t3_service_env", "unreadable"), ("user_environment", "unreadable"),
            ("t3_instance", "unreadable"),
        })

    def test_description_rejects_malformed_remote_reports(self) -> None:
        self.assertEqual(describe_antigravity_auth_source("text"), "unrecognized source report")
        description = describe_antigravity_auth_source({
            "source": "t3_instance",
            "instance": "bad\x1b[2Jid",
            "environment": ["GEMINI_API_KEY", "AGY_LLM_GATEWAY_URL", "AGY_LLM_GATEWAY_" + "X" * 200, f"{SECRET}=1"],
            "settings": ["modelProvider", SECRET],
            "auth_method": SECRET,
            "api_key": "yes",
        })
        self.assertEqual(
            description,
            "T3 instance bad?[2Jid: modelProvider, GEMINI_API_KEY, AGY_LLM_GATEWAY_URL",
        )
        self.assertNotIn(SECRET, description)
        self.assertEqual(describe_antigravity_auth_source({"source": "cli_settings"}),
                         "Antigravity CLI settings: unrecognized override")


class AntigravityAuthSourceReportingTests(unittest.TestCase):
    def test_remote_status_script_runs_standalone_without_secrets_or_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            _write(Path(home) / ".t3/service.env", f"GEMINI_API_KEY={SECRET}\n")
            env = {
                "HOME": home,
                "GOOGLE_GEMINI_BASE_URL": f"https://{SECRET}.example",
                "AGY_LLM_GATEWAY_HOST": SECRET,
                "AGY_ADC_AUTH": "",
                "UNRELATED_SECRET": SECRET,
            }
            with patch.dict(os.environ, env, clear=True), \
                 patch("shutil.which", return_value="/fixture/agy") as which, \
                 patch("subprocess.run") as run, redirect_stdout(io.StringIO()) as output:
                exec(_status_script(home), {})
            value = json.loads(output.getvalue())
        self.assertEqual(which.call_args.args[0], "agy")
        self.assertTrue(value["installed"])
        self.assertEqual(value["credential"], {"path": None, "present": None})
        self.assertIsNone(value["authentication"])
        self.assertEqual(value["environment_overrides"], ["AGY_LLM_GATEWAY_HOST", "GOOGLE_GEMINI_BASE_URL"])
        self.assertEqual(value["override_sources"], [
            {"source": "t3_service_env", "path": os.path.join(home, ".t3/service.env"),
             "environment": ["GEMINI_API_KEY"]},
        ])
        self.assertNotIn(SECRET, output.getvalue())
        run.assert_not_called()

    def test_remote_status_script_survives_probe_failure(self) -> None:
        marker = "\nimport json, os, shutil, subprocess, sys, time\n"
        script = _remote_status_script("antigravity", "github.com")
        self.assertEqual(script.count(marker), 1)
        script = script.replace(marker, marker + "def inspect_antigravity_auth_sources(home, *, include_environment):\n"
                                "    raise RuntimeError('fixture')\n")
        with tempfile.TemporaryDirectory() as home:
            with patch.dict(os.environ, {"HOME": home}, clear=True), \
                 patch("shutil.which", return_value=None), redirect_stdout(io.StringIO()) as output:
                exec(script, {})
        self.assertEqual(json.loads(output.getvalue())["override_sources"], [
            {"source": "credential source check", "path": "~", "status": "unreadable"},
        ])

    def test_probes_are_inlined_only_for_their_own_tool(self) -> None:
        for tool in ("gh", "codex", "claude", "opencode"):
            with self.subTest(tool=tool):
                self.assertNotIn("def inspect_antigravity_auth_sources", _remote_status_script(tool, "github.com"))
        self.assertNotIn("def inspect_claude_auth_sources", _remote_status_script("antigravity", "github.com"))

    def test_auth_set_rejects_antigravity_while_auth_status_accepts_it_explicitly(self) -> None:
        with self.assertRaisesRegex(ValueError, "Unsupported agent auth tool: antigravity"):
            set_agent_credential(
                host="target", username="agent", tool="antigravity",
                ssh_key=None, source="/fixture", use_active=False,
            )
        parser = argparse.ArgumentParser()
        add_agent_subparser(parser.add_subparsers())
        parsed = parser.parse_args(["agent", "auth", "status", "target", "agent", "--tool", "antigravity"])
        self.assertEqual(parsed.agent_auth_tools, ["antigravity"])
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(["agent", "auth", "set", "target", "agent", "--tool", "antigravity"])

        default_args = SimpleNamespace(
            agent_auth_host="target", agent_auth_username="agent", agent_auth_tools=None,
            ssh_key=None, git_host="github.com", json=False,
        )
        with patch("lib.agent.auth.get_agent_auth_status", return_value=[]) as fetch, \
             redirect_stdout(io.StringIO()):
            run_agent_auth_status(default_args)
        self.assertNotIn("antigravity", fetch.call_args.kwargs["tools"])

    def test_auth_status_prints_antigravity_state_and_sources(self) -> None:
        results = [{
            "tool": "antigravity", "installed": True,
            "credential": {"path": None, "present": None}, "authentication": None,
            "environment_overrides": ["GEMINI_API_KEY"],
            "override_sources": [
                {"source": "admin_settings", "path": "/etc/antigravity/admin_settings.json", "configured": True},
                {"source": "t3_instance", "instance": "agy-work", "path": "/fixture",
                 "environment": [], "auth_method": "oauth-business", "gcp_configured": True},
            ],
        }]
        args = SimpleNamespace(
            agent_auth_host="target", agent_auth_username="agent", agent_auth_tools=["antigravity"],
            ssh_key=None, git_host="github.com", json=False,
        )
        with patch("lib.agent.auth.get_agent_auth_status", return_value=results), \
             redirect_stdout(io.StringIO()) as output:
            self.assertEqual(run_agent_auth_status(args), 0)
        self.assertEqual(output.getvalue().splitlines(), [
            "Remote agent credential status",
            "  ✓ antigravity: installed, credentials managed natively; unverified; "
            "check agy login --status in the target terminal or T3 Code provider settings; "
            "environment overrides: GEMINI_API_KEY; other credential or provider sources:",
            "      ! Antigravity admin settings: configured",
            "      ! T3 instance agy-work: authMethod=oauth-business, GCP settings configured",
        ])

    def test_doctor_records_and_warns_about_antigravity_sources_without_changing_health(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            _write_json(Path(home) / ".gemini/config/config.json", {"enableAdc": True})
            environment = {"HOME": home, "GEMINI_API_KEY": SECRET, "AGY_ADC_AUTH": "", "UNRELATED_SECRET": SECRET}
            with patch.dict(os.environ, environment, clear=True), \
                 patch("lib.agent.cli._tool_path", return_value="/fixture/agy"), \
                 patch("lib.agent.cli._tool_version", return_value="1.5.32"), \
                 patch("lib.agent.cli.inspect_antigravity_auth_sources",
                       side_effect=lambda user_home: inspect_antigravity_auth_sources(
                           user_home, admin_settings_path=os.path.join(home, "none.json"))):
                results = inspect_agent_tools(["antigravity", "codex"], home=home)
        self.assertEqual(results[0]["credential_overrides"], [
            {"source": "process_environment", "environment": ["GEMINI_API_KEY"]},
            {"source": "config_settings", "path": os.path.join(home, ".gemini/config/config.json"),
             "settings": ["enableAdc"]},
        ])
        self.assertNotIn(SECRET, json.dumps(results))
        self.assertTrue(results[0]["healthy"])
        self.assertNotIn("credential_overrides", results[1])

        args = argparse.Namespace(
            agent_command="doctor", agent_doctor_host=None, agent_doctor_username=None,
            agent_doctor_tools=["antigravity"], agent_doctor_capabilities=None,
            ssh_key=None, fix=False, json=False,
        )
        record = {
            "tool": "antigravity", "installed": True, "path": "/fixture/agy", "version": "1.5.32",
            "credential": None, "healthy": True,
            "credential_overrides": results[0]["credential_overrides"],
        }
        with patch("lib.agent.cli.inspect_agent_tools", return_value=[record]), \
             redirect_stdout(io.StringIO()) as output:
            self.assertEqual(run_agent_command(args), 0)
        lines = output.getvalue().splitlines()
        start = lines.index("  ✓ antigravity: /fixture/agy (1.5.32)")
        self.assertEqual(lines[start + 1:start + 5], [
            "      authentication: unverified; check in agy or T3 Code",
            "      warning: other credential or provider sources may apply:",
            "        Current process environment: GEMINI_API_KEY",
            "        Antigravity config: enableAdc",
        ])


if __name__ == "__main__":
    unittest.main()
