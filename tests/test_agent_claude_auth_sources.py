"""Tests for the name-only Claude Code credential and provider source probe."""

from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from lib.agent_auth import _remote_status_script, run_agent_auth_status
from lib.agent_cli import inspect_agent_tools, run_agent_command
from lib.claude_auth_sources import describe_claude_auth_source, inspect_claude_auth_sources


SECRET = "private-fixture-value"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _write_json(path: Path, value: object) -> Path:
    return _write(path, json.dumps(value))


def _status_script(home: str) -> str:
    """Point the inlined probe at a temporary managed-settings directory."""
    script = _remote_status_script("claude", "github.com")
    default = "CLAUDE_MANAGED_SETTINGS_DIR = '/etc/claude-code'"
    assert script.count(default) == 1
    return script.replace(default, f"CLAUDE_MANAGED_SETTINGS_DIR = {os.path.join(home, 'managed')!r}")


class ClaudeAuthSourceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.home = Path(self._temporary.name) / "home"
        self.managed = Path(self._temporary.name) / "managed"
        self.home.mkdir()
        environment = patch.dict(os.environ, {"HOME": str(self.home)}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def _inspect(self) -> list[dict]:
        return inspect_claude_auth_sources(str(self.home), managed_dir=str(self.managed))

    def test_clean_home_reports_nothing(self) -> None:
        _write_json(self.home / ".claude/settings.json", {"model": "fixture", "env": {"EDITOR": "vi"}})
        self.assertEqual(self._inspect(), [])

    def test_reports_setting_and_environment_names_from_every_source(self) -> None:
        _write_json(self.home / ".claude/settings.json", {
            "apiKeyHelper": f"/usr/local/bin/{SECRET}",
            "env": {"ANTHROPIC_API_KEY": SECRET, "anthropic_api_key": SECRET, "EDITOR": "vi"},
        })
        _write_json(self.managed / "managed-settings.json", {"forceLoginMethod": "console"})
        _write_json(self.managed / "managed-settings.d/20-provider.json", {
            "env": {"CLAUDE_CODE_USE_BEDROCK": "1", "AWS_BEARER_TOKEN_BEDROCK": SECRET},
        })
        _write_json(self.managed / "managed-settings.d/30-plain.json", {"permissions": {"deny": ["WebFetch"]}})
        _write(self.managed / "managed-settings.d/README", "ANTHROPIC_API_KEY=ignored\n")
        _write(self.home / ".t3/service.env",
               f"# comment\nexport ANTHROPIC_AUTH_TOKEN={SECRET}\nPATH=/usr/bin\nnot an assignment\n")
        unit = self.home / ".config/systemd/user"
        _write(unit / "t3code.service",
               f'[Service]\nEnvironment="ANTHROPIC_BASE_URL=https://{SECRET}.example" HOME=/fixture\n')
        _write(unit / "t3code.service.d/10-auth.conf",
               f"[Service]\nEnvironment=CLAUDE_CODE_OAUTH_TOKEN={SECRET}\n")
        _write(self.home / ".config/environment.d/50-claude.conf",
               f"CLAUDE_CODE_MANAGED_SETTINGS_PATH=/{SECRET}\n")

        findings = self._inspect()

        self.assertEqual(findings, [
            {"source": "user_settings", "path": str(self.home / ".claude/settings.json"),
             "settings": ["apiKeyHelper"], "environment": ["ANTHROPIC_API_KEY"]},
            {"source": "managed_settings", "path": str(self.managed / "managed-settings.json"),
             "settings": ["forceLoginMethod"], "environment": []},
            {"source": "managed_settings", "path": str(self.managed / "managed-settings.d/20-provider.json"),
             "settings": [], "environment": ["AWS_BEARER_TOKEN_BEDROCK", "CLAUDE_CODE_USE_BEDROCK"]},
            {"source": "t3_service_env", "path": str(self.home / ".t3/service.env"),
             "environment": ["ANTHROPIC_AUTH_TOKEN"]},
            {"source": "t3_service_unit", "path": str(unit / "t3code.service"),
             "environment": ["ANTHROPIC_BASE_URL"]},
            {"source": "t3_service_unit", "path": str(unit / "t3code.service.d/10-auth.conf"),
             "environment": ["CLAUDE_CODE_OAUTH_TOKEN"]},
            {"source": "user_environment", "path": str(self.home / ".config/environment.d/50-claude.conf"),
             "environment": ["CLAUDE_CODE_MANAGED_SETTINGS_PATH"]},
        ])
        self.assertNotIn(SECRET, json.dumps(findings))
        self.assertNotIn(SECRET, "\n".join(describe_claude_auth_source(finding) for finding in findings))

    def test_selected_configuration_directory_replaces_the_default(self) -> None:
        custom = self.home / "custom-claude"
        _write_json(custom / "settings.json", {"env": {"ANTHROPIC_API_KEY": SECRET}})
        _write_json(self.home / ".claude/settings.json", {"env": {"ANTHROPIC_AUTH_TOKEN": SECRET}})
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(custom)}):
            findings = self._inspect()
        self.assertEqual([finding["path"] for finding in findings], [str(custom / "settings.json")])

    def test_reports_enabled_t3_claude_instances_and_their_settings(self) -> None:
        _write_json(self.home / "work-claude/settings.json", {"env": {"CLAUDE_CODE_USE_VERTEX": "1"}})
        _write_json(self.home / ".t3/userdata/settings.json", {"providerInstances": {
            "claude-work": {
                "driver": "claudeAgent",
                "environment": [{"name": "ANTHROPIC_API_KEY", "value": SECRET, "sensitive": True},
                                {"name": "TZ", "value": "UTC"}],
                "config": {"homePath": "~/work-claude", "launchArgs": f"--settings /{SECRET}"},
            },
            "claude-plain": {"driver": "claudeAgent", "config": {"binaryPath": "claude"}},
            "claude-disabled": {"driver": "claudeAgent", "enabled": False,
                                "environment": [{"name": "ANTHROPIC_API_KEY", "value": SECRET}]},
            "codex-work": {"driver": "codex", "environment": [{"name": "ANTHROPIC_API_KEY", "value": SECRET}]},
        }})

        findings = self._inspect()

        t3_settings = str(self.home / ".t3/userdata/settings.json")
        self.assertEqual(findings, [
            {"source": "t3_instance", "instance": "claude-work", "path": t3_settings,
             "environment": ["ANTHROPIC_API_KEY"], "custom_config_directory": True, "launch_arguments": True},
            {"source": "t3_instance_settings", "instance": "claude-work",
             "path": str(self.home / "work-claude/settings.json"),
             "settings": [], "environment": ["CLAUDE_CODE_USE_VERTEX"]},
        ])
        self.assertEqual(
            [describe_claude_auth_source(finding) for finding in findings],
            ["T3 instance claude-work: ANTHROPIC_API_KEY, custom config directory, launch arguments",
             "T3 instance settings claude-work: CLAUDE_CODE_USE_VERTEX"],
        )
        self.assertNotIn(SECRET, json.dumps(findings))

    def test_unparseable_sources_are_reported_as_unreadable(self) -> None:
        _write(self.home / ".claude/settings.json", "{not json")
        _write_json(self.managed / "managed-settings.json", ["not", "an", "object"])
        _write(self.home / ".t3/service.env", "x" * (4 * 1024 * 1024 + 1))
        _write_json(self.home / ".t3/userdata/settings.json", ["not", "an", "object"])
        (self.home / ".config/environment.d").mkdir(parents=True)
        os.mkfifo(self.home / ".config/environment.d/10-pipe.conf")

        findings = self._inspect()

        self.assertEqual({(finding["source"], finding["status"]) for finding in findings}, {
            ("user_settings", "unreadable"), ("managed_settings", "unreadable"),
            ("t3_service_env", "unreadable"), ("user_environment", "unreadable"), ("t3_instance", "unreadable"),
        })
        self.assertEqual(
            describe_claude_auth_source(findings[0]),
            f"Claude settings unreadable ({self.home / '.claude/settings.json'})",
        )

    def test_unlistable_drop_in_directory_is_reported(self) -> None:
        directory = self.managed / "managed-settings.d"
        directory.mkdir(parents=True)
        real_listdir = os.listdir

        def listdir(path: str) -> list[str]:
            if path == str(directory):
                raise PermissionError("fixture denial")
            return real_listdir(path)

        with patch("os.listdir", side_effect=listdir):
            findings = self._inspect()
        self.assertEqual(findings, [{"source": "managed_settings", "path": str(directory), "status": "unreadable"}])

    def test_description_rejects_malformed_remote_reports(self) -> None:
        self.assertEqual(describe_claude_auth_source("text"), "unrecognized source report")
        self.assertEqual(
            describe_claude_auth_source({"source": ["list"], "environment": ["ANTHROPIC_API_KEY"]}),
            "['list']: ANTHROPIC_API_KEY",
        )
        description = describe_claude_auth_source({
            "source": "t3_instance", "instance": "bad\x1b[2Jid",
            "environment": ["ANTHROPIC_API_KEY", f"{SECRET}=1", 7],
            "settings": "apiKeyHelper", "custom_config_directory": "yes",
        })
        self.assertEqual(description, "T3 instance bad?[2Jid: ANTHROPIC_API_KEY")
        self.assertEqual(
            describe_claude_auth_source({"source": "t3_service_env", "status": "unreadable", "path": "/x\n" + "y" * 200}),
            "T3 service.env unreadable (/x?" + "y" * 154 + "...)",
        )
        self.assertEqual(describe_claude_auth_source({"source": "user_settings"}),
                         "Claude settings: unrecognized override")


class ClaudeAuthSourceReportingTests(unittest.TestCase):
    def test_remote_status_script_reports_file_sources_by_name(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            _write(Path(home) / ".t3/service.env", f"ANTHROPIC_API_KEY={SECRET}\n")
            with patch.dict(os.environ, {"HOME": home}, clear=True), \
                 patch("shutil.which", return_value="/fixture/claude"), \
                 patch("subprocess.run") as run, redirect_stdout(io.StringIO()) as output:
                exec(_status_script(home), {})
            value = json.loads(output.getvalue())
        self.assertEqual(value["override_sources"], [
            {"source": "t3_service_env", "path": os.path.join(home, ".t3/service.env"),
             "environment": ["ANTHROPIC_API_KEY"]},
        ])
        self.assertNotIn(SECRET, output.getvalue())
        run.assert_not_called()

    def test_remote_status_script_survives_an_unexpected_probe_failure(self) -> None:
        marker = "\nimport json, os, shutil, subprocess, sys, time\n"
        script = _remote_status_script("claude", "github.com")
        self.assertEqual(script.count(marker), 1)
        script = script.replace(marker, marker + "def inspect_claude_auth_sources(home):\n"
                                "    raise RuntimeError('fixture')\n")
        with tempfile.TemporaryDirectory() as home:
            with patch.dict(os.environ, {"HOME": home}, clear=True), \
                 patch("shutil.which", return_value=None), redirect_stdout(io.StringIO()) as output:
                exec(script, {})
        self.assertEqual(json.loads(output.getvalue())["override_sources"], [
            {"source": "credential source check", "path": "~", "status": "unreadable"},
        ])

    def test_other_tools_do_not_inline_the_claude_probe(self) -> None:
        for tool in ("gh", "codex", "opencode"):
            with self.subTest(tool=tool):
                self.assertNotIn("def inspect_claude_auth_sources", _remote_status_script(tool, "github.com"))

    def test_auth_status_prints_each_source_below_claude(self) -> None:
        results = [{
            "tool": "claude", "installed": True, "credential": {"present": True}, "authentication": None,
            "environment_overrides": ["ANTHROPIC_API_KEY"],
            "override_sources": [
                {"source": "managed_settings", "path": "/etc/claude-code/managed-settings.json",
                 "settings": ["apiKeyHelper"], "environment": []},
                {"source": "t3_instance", "instance": "claude-work", "path": "/fixture", "environment": [],
                 "custom_config_directory": True},
            ],
        }, {"tool": "codex", "installed": True, "credential": {"present": False}, "override_sources": [{}]}]
        args = SimpleNamespace(agent_auth_host="target", agent_auth_username="agent", agent_auth_tools=None,
                               ssh_key=None, git_host="github.com", json=False)
        with patch("lib.agent_auth.get_agent_auth_status", return_value=results), \
             redirect_stdout(io.StringIO()) as output:
            self.assertEqual(run_agent_auth_status(args), 0)
        self.assertEqual(output.getvalue().splitlines(), [
            "Remote agent credential status",
            "  ✓ claude: installed, credentials present; verify account and billing with /status in Claude Code; "
            "environment overrides: ANTHROPIC_API_KEY; other credential or provider sources:",
            "      ! managed settings: apiKeyHelper",
            "      ! T3 instance claude-work: custom config directory",
            "  ✓ codex: installed, credentials not found",
        ])

    def test_doctor_inspection_records_claude_sources_without_changing_health(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            _write_json(Path(home) / ".claude/settings.json", {"env": {"ANTHROPIC_API_KEY": SECRET}})
            with patch.dict(os.environ, {"HOME": home}, clear=True), \
                 patch("lib.agent_cli._tool_path", return_value="/fixture/claude"), \
                 patch("lib.agent_cli._tool_version", return_value="2.0.0"), \
                 patch("lib.agent_cli.inspect_claude_auth_sources",
                       side_effect=lambda user_home: inspect_claude_auth_sources(
                           user_home, managed_dir=os.path.join(home, "none"))):
                results = inspect_agent_tools(["claude", "codex"], home=home)
        self.assertEqual(results[0]["credential_overrides"], [
            {"source": "user_settings", "path": os.path.join(home, ".claude/settings.json"),
             "settings": [], "environment": ["ANTHROPIC_API_KEY"]},
        ])
        self.assertTrue(results[0]["healthy"])
        self.assertNotIn("credential_overrides", results[1])

    def test_doctor_warns_about_claude_sources_and_stays_healthy(self) -> None:
        args = argparse.Namespace(agent_command="doctor", agent_doctor_host=None, agent_doctor_username=None,
                                  agent_doctor_tools=["claude"], agent_doctor_capabilities=None, ssh_key=None,
                                  fix=False, json=False)
        record = {
            "tool": "claude", "installed": True, "path": "/fixture/claude", "version": "2.0.0",
            "credential": False, "healthy": True,
            "credential_overrides": [{"source": "t3_service_env", "path": "/fixture/service.env",
                                      "environment": ["ANTHROPIC_API_KEY"]}],
        }
        with patch("lib.agent_cli.inspect_agent_tools", return_value=[record]), \
             redirect_stdout(io.StringIO()) as output:
            self.assertEqual(run_agent_command(args), 0)
        lines = output.getvalue().splitlines()
        start = lines.index("  ✓ claude: /fixture/claude (2.0.0)")
        self.assertEqual(lines[start + 1:start + 4], [
            "      credentials: not found; run the tool to sign in",
            "      warning: other credential or provider sources may apply:",
            "        T3 service.env: ANTHROPIC_API_KEY",
        ])


if __name__ == "__main__":
    unittest.main()
