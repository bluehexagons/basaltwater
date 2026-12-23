"""OpenCode setup and offline account diagnostics."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from common import agent_steps, t3code_steps as t3
from lib import opencode_install, vendor_installer
from lib.agent import auth as agent_auth, cli as agent_cli
from lib.agent.probe import ProbeResult
from lib.config import SetupConfig
from lib.agent.credentials import inspect_opencode_auth_file, opencode_auth_summary
from lib.agent.readiness import _sanitize_tool


class OpenCodeDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(tempfile.TemporaryDirectory())
        self.path = str(Path(self.home, ".opencode/bin/opencode"))
        self.service_path = t3._t3_service_path(self.home, "/node/bin", "/shim")
        self.probe = self.enterContext(patch.object(t3, "run_probe"))

    def prepare(self, *results):
        self.probe.side_effect = results
        with redirect_stdout(io.StringIO()) as output:
            t3._prepare_t3_opencode("fixture", self.home, self.service_path, self.path)
        return output.getvalue()

    def test_loads_plugins_and_catalog_as_service_user_without_a_prompt(self):
        result = self.prepare(ProbeResult(self.path + "\n"), ProbeResult("1.19.6\n"),
                              ProbeResult("opencode/private-model\nopencode-go/private-model\n"))
        self.assertIn("catalog loaded", result)
        self.assertNotIn("private-model", result)
        calls = self.probe.call_args_list
        self.assertEqual(len(calls), 3)
        for call in calls:
            self.assertEqual(call.args[0][:6], ["runuser", "-u", "fixture", "--", "/usr/bin/env", "-i"])
            self.assertIn(f"PATH={self.service_path}", call.args[0])
            self.assertEqual(call.kwargs["cwd"], self.home)
        self.assertEqual(calls[-1].args[0][-2:], [self.path, "models"])
        self.assertEqual(calls[-1].kwargs["timeout"], 180)

    def test_missing_shadowed_or_broken_binary_stops_before_catalog(self):
        for results in ((ProbeResult(issue="probe_failed"),), (ProbeResult("/node/bin/opencode"),),
                        (ProbeResult(self.path), ProbeResult("private-fixture"))):
            with self.subTest(results=results), self.assertRaisesRegex(RuntimeError, "OpenCode") as error:
                self.prepare(*results)
            self.assertNotIn("private-fixture", str(error.exception))
        self.assertIn("Skipping", self.prepare(ProbeResult(self.path), ProbeResult("opencode v3.0.0")))

    def test_v2_loads_the_catalog_without_starting_a_background_server(self):
        result = self.prepare(ProbeResult(self.path), ProbeResult("opencode v2.5.1\n"),
                              ProbeResult("opencode/example-free\n"))
        self.assertIn("catalog loaded", result)
        self.assertEqual(self.probe.call_args.args[0][-3:], [self.path, "models", "--standalone"])

    def test_empty_or_failed_catalog_is_advisory_and_private(self):
        for result in (ProbeResult(), ProbeResult("private-fixture"), ProbeResult(issue="probe_timeout")):
            with self.subTest(result=result):
                message = self.prepare(ProbeResult(self.path), ProbeResult("1.19.6"), result)
                self.assertIn("refresh provider status", message)
                self.assertNotIn("private-fixture", message)

    def test_nonexecutable_vendor_file_is_preserved(self):
        config = SetupConfig(host="fixture", username="fixture", system_type="agent_vm", install_opencode=True)
        path = Path(self.path)
        path.parent.mkdir(parents=True)
        path.write_text("keep")
        with (
            patch.object(agent_steps, "get_user_home", return_value=self.home),
            patch.object(agent_steps, "is_dry_run", return_value=False),
            patch.object(agent_steps, "_tool_path", return_value=None),
            patch.object(agent_steps, "run") as run,
            self.assertRaisesRegex(RuntimeError, "OpenCode cannot run"),
        ):
            agent_steps.install_opencode(config)
        run.assert_not_called()
        self.assertEqual(path.read_text(), "keep")

    def test_t3_refresh_updates_the_vendor_cli_once_before_context_setup(self):
        config = SetupConfig(host="fixture", username="fixture", system_type="agent_vm",
                             agent_tools=["opencode", "codex"], web_interfaces=["t3code"])
        with (
            patch.object(agent_steps, "_install_script_tool"),
            patch.object(agent_steps, "_tool_path", return_value=self.path),
            patch.object(agent_steps, "get_user_home", return_value=self.home),
            patch.object(agent_steps, "is_dry_run", return_value=False),
            patch.object(agent_steps, "_run_as_login_user", return_value=subprocess.CompletedProcess(
                [], 0, "opencode v2.5.1\n", ""
            )),
            patch.object(agent_steps, "_update_selected_agent_tools") as update,
        ):
            agent_steps.install_opencode(config)
            update.assert_called_once_with(config, ["opencode"])
            agent_steps.update_managed_agent_tools(config)
            self.assertEqual(update.call_count, 2)
            update.assert_called_with(config, ["codex"])

    def test_full_setup_switches_v1_to_the_stable_installer_once(self):
        config = SetupConfig(host="fixture", username="fixture", system_type="agent_vm",
                             agent_tools=["opencode"], web_interfaces=["t3code"])
        with (
            patch.object(agent_steps, "_install_script_tool"),
            patch.object(agent_steps, "_tool_path", return_value=self.path),
            patch.object(agent_steps, "get_user_home", return_value=self.home),
            patch.object(agent_steps, "is_dry_run", return_value=False),
            patch.object(agent_steps, "_run_as_login_user", return_value=subprocess.CompletedProcess(
                [], 0, "1.19.6\n", ""
            )) as run,
            patch.object(agent_steps, "_update_selected_agent_tools") as update,
        ):
            agent_steps.install_opencode(config)
            run.assert_called_with("fixture", self.home, vendor_installer.installer_command("opencode"), check=False)
            agent_steps.update_managed_agent_tools(config)
            update.assert_not_called()

    def test_early_refresh_leaves_fresh_external_and_other_major_versions_alone(self):
        for path, fresh in ((self.path, True), ("/usr/bin/opencode", False), (self.path, False)):
            config = SetupConfig(host="fixture", username="fixture", system_type="agent_vm",
                                 agent_tools=["opencode"], web_interfaces=["t3code"])
            if fresh:
                agent_steps._mark_agent_current(config, "opencode")
            with (
                self.subTest(path=path, fresh=fresh),
                patch.object(agent_steps, "_install_script_tool"),
                patch.object(agent_steps, "_tool_path", return_value=path),
                patch.object(agent_steps, "get_user_home", return_value=self.home),
                patch.object(agent_steps, "is_dry_run", return_value=False),
                patch.object(agent_steps, "_run_as_login_user", return_value=subprocess.CompletedProcess(
                    [], 0, "opencode v3.0.0\n", ""
                )) as run,
                patch.object(agent_steps, "_update_selected_agent_tools") as update,
            ):
                agent_steps.install_opencode(config)
                update.assert_not_called()
                self.assertEqual(run.called, not fresh and path == self.path)


class OpenCodeInstallationTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.home / "state"
        self.state.mkdir()
        self.binary = self.home / ".opencode/bin/opencode"
        self.binary.parent.mkdir(parents=True)
        self.binary.write_text("legacy")
        self.binary.chmod(0o700)
        self.database = self.home / ".local/share/opencode/opencode.db"
        self.database.parent.mkdir(parents=True)
        self.version = "opencode v2.5.1"
        self.runner = self.enterContext(patch.object(opencode_install, "run", side_effect=self.execute))
        self.idle = self.enterContext(patch.object(opencode_install, "_require_idle"))

    def execute(self, command, **kwargs):
        candidate = Path(kwargs["env"]["HOME"]) / ".opencode/bin/opencode"
        self.assertNotEqual(candidate, self.binary)
        if command[0] == "/bin/bash":
            self.assertEqual(command[-1], "--no-modify-path")
            self.assertNotIn("VERSION", kwargs["env"])
            self.assertNotIn("NPM_CONFIG_REGISTRY", kwargs["env"])
            candidate.parent.mkdir(parents=True)
            candidate.write_text("current")
            candidate.chmod(0o755)
        else:
            self.assertEqual(command, [str(candidate), "--version"])
        return subprocess.CompletedProcess(command, 0, self.version, "")

    def install(self):
        return opencode_install.install_opencode("fixture.sh", {
            "HOME": str(self.home), "VERSION": "1.19.6", "NPM_CONFIG_REGISTRY": "https://fixture.example",
        }, self.state)

    def test_stable_v2_replaces_only_the_binary_after_private_wal_backup(self):
        self.assertEqual(vendor_installer.POLICIES["opencode"][0], "https://opencode.ai/v2/install")
        db = sqlite3.connect(self.database)
        self.addCleanup(db.close)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE session(id)")
        db.execute("INSERT INTO session VALUES (1)")
        db.commit()
        shim = self.binary.with_name("opencode2")
        shim.write_text("personal")
        self.assertEqual(self.install(), 0)
        self.assertEqual(self.binary.read_text(), "current")
        self.assertEqual(shim.read_text(), "personal")
        recovery, = self.state.iterdir()
        self.assertEqual(recovery.stat().st_mode & 0o777, 0o700)
        self.assertEqual((recovery / self.binary.relative_to(self.home)).read_text(), "legacy")
        saved = recovery / self.database.relative_to(self.home)
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        restored = sqlite3.connect(saved)
        self.addCleanup(restored.close)
        self.assertEqual(restored.execute("SELECT id FROM session").fetchall(), [(1,)])

    def test_unsafe_or_failed_migrations_leave_legacy_install_in_place(self):
        for version in ("1.19.6", "opencode v2.5.1-beta", "opencode v3.0.0"):
            self.version = version
            with self.subTest(version=version), self.assertRaises(RuntimeError):
                self.install()
        self.version = "opencode v2.5.1"
        self.idle.side_effect = RuntimeError("busy")
        with self.assertRaisesRegex(RuntimeError, "busy"):
            self.install()
        self.idle.side_effect = None
        self.database.symlink_to(self.binary)
        with self.assertRaisesRegex(ValueError, "linked"):
            self.install()
        self.assertEqual(self.binary.read_text(), "legacy")
        self.assertEqual(list(self.state.iterdir()), [])

    def test_concurrent_update_does_not_publish(self):
        with agent_cli._agent_update_lock(str(self.home)), self.assertRaisesRegex(RuntimeError, "Another agent"):
            self.install()
        self.runner.assert_not_called()
        self.assertEqual(self.binary.read_text(), "legacy")


class OpenCodeDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(tempfile.TemporaryDirectory())
        self.auth = Path(self.home, ".local/share/opencode/auth.json")
        self.auth.parent.mkdir(parents=True)

    def test_local_and_remote_check_only_zen_and_go_file_keys(self):
        for zen, go in ((False, False), (False, True), (True, False), (True, True)):
            with self.subTest(zen=zen, go=go):
                data = {"private-provider": {"type": "api", "key": "private-fixture"}}
                if zen:
                    data["opencode"] = {"type": "api", "key": "private-fixture"}
                if go:
                    data["opencode-go"] = {"type": "api", "key": "private-fixture"}
                self.auth.write_text(json.dumps(data))
                with (
                    patch.dict(os.environ, {"HOME": self.home, "OPENCODE_AUTH_CONTENT": "private-fixture"}, clear=True),
                    patch.object(sys, "path", sys.path.copy()),
                    patch("shutil.which", return_value="/fixture/opencode"),
                    patch.object(agent_cli, "_tool_version", return_value="1.19.6"),
                    patch("subprocess.run") as run,
                    redirect_stdout(io.StringIO()) as output,
                ):
                    local, = agent_cli.inspect_agent_tools(["opencode"])
                    exec(agent_auth._remote_status_script("opencode", "github.com"), {})
                run.assert_not_called()
                remote = json.loads(output.getvalue())
                self.assertIsNone(remote["authentication"])
                self.assertEqual(remote["environment_overrides"], ["OPENCODE_AUTH_CONTENT"])
                details = remote["credential"]["details"]
                self.assertEqual(details, {"status": "unverified", "zen_api_key_present": zen, "go_api_key_present": go})
                self.assertEqual(_sanitize_tool(local)["credential_status"], details)
                self.assertIn("Model access unverified", opencode_auth_summary(details))
                self.assertNotIn("private-", json.dumps([local, remote]))

    def test_invalid_entries_and_unreadable_files_do_not_claim_access(self):
        self.auth.write_text('{"opencode":{"type":"api","key":"  "},"opencode-go":{"type":"api","key":true}}')
        self.assertEqual(inspect_opencode_auth_file(str(self.auth)), {
            "status": "unverified", "zen_api_key_present": False, "go_api_key_present": False,
        })
        for payload in ("[]", "invalid", '{"opencode":{},"opencode":{}}'):
            self.auth.write_text(payload)
            self.assertEqual(inspect_opencode_auth_file(str(self.auth)), {"status": "invalid"})
        self.auth.unlink()
        self.auth.symlink_to("other")
        self.assertEqual(inspect_opencode_auth_file(str(self.auth)), {"status": "invalid"})

    def test_v2_uses_database_keys_and_refuses_stale_file_rotation(self):
        self.auth.write_text('{"opencode":{"type":"api","key":"stale-key"}}')
        db = sqlite3.connect(self.auth.with_name("opencode.db"))
        self.addCleanup(db.close)
        db.execute("CREATE TABLE session_v2(id)")
        db.execute("CREATE TABLE credential(integration_id, value)")
        db.execute("INSERT INTO credential VALUES ('opencode-go', ?)", ('{"type":"key","key":"private-key"}',))
        db.commit()
        with (
            patch.dict(os.environ, {"HOME": self.home}, clear=True),
            patch.object(sys, "path", sys.path.copy()),
            patch("shutil.which", return_value="/fixture/opencode"),
            patch.object(agent_cli, "_tool_version", return_value="opencode v2.5.1"),
            redirect_stdout(io.StringIO()) as output,
        ):
            local, = agent_cli.inspect_agent_tools(["opencode"])
            with patch.dict(sys.modules, {"lib.agent.credentials": None}):
                exec(agent_auth._remote_status_script("opencode", "github.com"), {})
                with self.assertRaises(SystemExit) as error:
                    exec(agent_auth._remote_set_script("opencode", "github.com"), {})
        self.assertEqual(error.exception.code, 42)
        remote = json.loads(output.getvalue())
        self.assertEqual(remote["credential"]["details"], _sanitize_tool(local)["credential_status"])
        self.assertIn("database API keys: Zen absent, Go present", opencode_auth_summary(local["credential_status"]))
        self.assertNotIn("private-key", json.dumps([local, remote]))
        self.assertIn("stale-key", self.auth.read_text())

    def test_console_device_login_is_distinct_from_api_keys_and_plan_access(self):
        db = sqlite3.connect(self.auth.with_name("opencode.db"))
        self.addCleanup(db.close)
        db.execute("CREATE TABLE session_v2(id)")
        db.execute("CREATE TABLE credential(integration_id, value)")
        db.execute("INSERT INTO credential VALUES ('openai', ?)", ('{"type":"oauth","access":"private-other"}',))
        for tokens, expected in (({"access": "private-access"}, True), ({"refresh": "private-refresh"}, True),
                                 ({"access": True, "refresh": "  "}, False)):
            db.execute("DELETE FROM credential WHERE integration_id = 'opencode'")
            db.execute("INSERT INTO credential VALUES ('opencode', ?)", (json.dumps({"type": "oauth", **tokens}),))
            db.commit()
            with (
                self.subTest(tokens=tokens),
                patch.dict(os.environ, {"HOME": self.home}, clear=True),
                patch.object(sys, "path", sys.path.copy()),
                patch("shutil.which", return_value="/fixture/opencode"),
                patch.object(agent_cli, "_tool_version", return_value="opencode v2.5.1"),
                redirect_stdout(io.StringIO()) as output,
            ):
                local, = agent_cli.inspect_agent_tools(["opencode"])
                with patch.dict(sys.modules, {"lib.agent.credentials": None}):
                    exec(agent_auth._remote_status_script("opencode", "github.com"), {})
            remote = json.loads(output.getvalue())
            self.assertIs(local["credential"], expected)
            self.assertIs(remote["credential"]["present"], expected)
            details = _sanitize_tool(local)["credential_status"]
            self.assertEqual(remote["credential"]["details"], details)
            self.assertEqual(details, {"status": "unverified", "auth_mode": "database",
                                       "console_oauth_present": expected, "zen_api_key_present": False,
                                       "go_api_key_present": False})
            self.assertEqual("Console sign-in saved" in opencode_auth_summary(details), expected)
            self.assertNotIn("private-", json.dumps([local, remote]))

    def test_remote_status_names_an_installation_from_another_version(self):
        self.auth.write_text('{"opencode":{"type":"api","key":"private-key"}}')
        for replacement, warning in (
            (patch.dict(sys.modules, {"lib.agent.credentials": None}), "different_basaltwater_version"),
            (patch("lib.agent.credentials.inspect_opencode_auth_file", side_effect=OSError), "metadata_unavailable"),
        ):
            with self.subTest(warning=warning), patch.dict(os.environ, {"HOME": self.home}, clear=True), \
                 patch.object(sys, "path", sys.path.copy()), patch("shutil.which", return_value=None), \
                 replacement, redirect_stdout(io.StringIO()) as output:
                exec(agent_auth._remote_status_script("opencode", "github.com"), {})
            self.assertNotIn("private-key", output.getvalue())
            self.assertEqual(json.loads(output.getvalue())["credential"]["details"],
                             {"status": "unavailable", "warnings": [warning]})

    def test_unreadable_database_does_not_fall_back_to_stale_key(self):
        self.auth.write_text('{"opencode":{"type":"api","key":"stale-key"}}')
        self.auth.with_name("opencode.db").write_bytes(b"invalid database")
        with patch.object(agent_cli, "_tool_path", return_value="/fixture/opencode"), \
                patch.object(agent_cli, "_tool_version", return_value="opencode v2.5.1"):
            result, = agent_cli.inspect_agent_tools(["opencode"], home=self.home)
        self.assertEqual(result["credential_status"], {"status": "unavailable"})
        self.assertIsNone(result["credential"])

    def test_setup_skips_seeding_an_existing_database_and_removes_the_payload(self):
        self.auth.with_name("opencode.db").touch()
        payload = Path(self.home) / "payload"
        seed = payload / "secrets/opencode/auth.json"
        seed.parent.mkdir(parents=True)
        seed.write_text("fixture")
        config = SetupConfig(host="fixture", username="fixture", system_type="agent_vm", install_opencode=True)
        with (
            patch.object(agent_steps, "get_user_home", return_value=self.home),
            patch.object(agent_steps, "REMOTE_AGENT_PAYLOAD_DIR", str(payload)),
            patch.object(agent_steps, "is_dry_run", return_value=False),
            patch.object(agent_steps, "_copy_payload_directory"),
            patch.object(agent_steps, "_copy_secret_file") as copy,
        ):
            agent_steps.copy_agent_tooling_payload(config)
            copy.assert_not_called()
        self.assertFalse(payload.exists())

    def test_free_catalog_needs_no_credential_file(self):
        with patch.object(agent_cli, "_tool_path", return_value="/fixture/opencode"), \
                patch.object(agent_cli, "_tool_version", return_value="1.19.6"):
            result, = agent_cli.inspect_agent_tools(["opencode"], home=self.home)
        self.assertTrue(result["healthy"])
        self.assertFalse(result["credential"])
