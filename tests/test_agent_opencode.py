"""OpenCode setup and offline account diagnostics."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from common import agent_steps, t3code_steps as t3
from lib import agent_auth, agent_cli
from lib.agent_probe import ProbeResult
from lib.config import SetupConfig
from lib.agent_credentials import inspect_opencode_auth_file, opencode_auth_summary
from lib.agent_readiness import _sanitize_tool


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
        self.assertIn("Skipping", self.prepare(ProbeResult(self.path), ProbeResult("2.1.0")))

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
            patch.object(agent_steps, "_user_home", return_value=self.home),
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
            patch.object(agent_steps, "_user_home", return_value=self.home),
            patch.object(agent_steps, "is_dry_run", return_value=False),
            patch.object(agent_steps, "_run_as_login_user", return_value=subprocess.CompletedProcess(
                [], 0, "1.18.9\n", ""
            )),
            patch.object(agent_steps, "_update_selected_agent_tools") as update,
        ):
            agent_steps.install_opencode(config)
            update.assert_called_once_with(config, ["opencode"])
            agent_steps.update_managed_agent_tools(config)
            self.assertEqual(update.call_count, 2)
            update.assert_called_with(config, ["codex"])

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
                patch.object(agent_steps, "_user_home", return_value=self.home),
                patch.object(agent_steps, "is_dry_run", return_value=False),
                patch.object(agent_steps, "_run_as_login_user", return_value=subprocess.CompletedProcess(
                    [], 0, "2.0.18\n", ""
                )) as run,
                patch.object(agent_steps, "_update_selected_agent_tools") as update,
            ):
                agent_steps.install_opencode(config)
                update.assert_not_called()
                self.assertEqual(run.called, not fresh and path == self.path)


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

    def test_free_catalog_needs_no_credential_file(self):
        with patch.object(agent_cli, "_tool_path", return_value="/fixture/opencode"), \
                patch.object(agent_cli, "_tool_version", return_value="1.19.6"):
            result, = agent_cli.inspect_agent_tools(["opencode"], home=self.home)
        self.assertTrue(result["healthy"])
        self.assertFalse(result["credential"])
