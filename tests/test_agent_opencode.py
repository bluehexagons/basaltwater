"""OpenCode setup and offline account diagnostics."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from lib import agent_auth, agent_cli
from lib.agent_credentials import inspect_opencode_auth_file, opencode_auth_summary
from lib.agent_readiness import _sanitize_tool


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
