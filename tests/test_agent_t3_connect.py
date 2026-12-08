"""Exercise advisory Connect diagnostics without using a real link."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock

from lib.t3code_connect import inspect_t3_connect


class T3ConnectTests(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(tempfile.TemporaryDirectory())
        self.base_dir = Path(self.home) / ".t3"
        self.binary = self.base_dir / "runtime" / "versions" / "0.1.15" / "t3"
        self.binary.parent.mkdir(parents=True)
        self.environment = {"HOME": self.home}
        self.run_check = Mock()
        self.link = {
            "desired": True, "authenticated": True, "linked": True, "revoked": False,
            "linkMode": "managed", "cloudUserId": "fixture-user",
            "relayUrl": "https://relay.example/fixture",
            "relayClient": {"status": "available", "executable": "/fixture/relay"},
            "reachability": {"status": "reachable", "readyConnections": 3},
        }

    def probe(self, node=None):
        return inspect_t3_connect(self.home, str(self.binary), node, self.run_check, self.environment)

    @staticmethod
    def completed(payload, code=0):
        return subprocess.CompletedProcess([], code, json.dumps(payload), "private diagnostic")

    def test_standalone_relay_probe_uses_managed_state_and_redacts_native_output(self):
        self.run_check.return_value = self.completed(self.link)
        self.assertEqual(self.probe(), {"status": "reachable", "relay_client": "available"})
        self.run_check.assert_called_once_with(
            [str(self.binary), "connect", "status", "--base-dir", str(self.base_dir), "--json"],
            timeout=35, environment=self.environment, cwd=self.home,
        )

    def test_unreachable_relay_keeps_only_troubleshooting_code(self):
        self.link["reachability"] = {
            "status": "unreachable", "cause": "dns_failed", "reason": "relay.example",
            "hint": "private exit node", "fix": "private command",
        }
        self.run_check.return_value = self.completed(self.link)
        self.assertEqual(self.probe(), {
            "status": "unreachable", "relay_client": "available", "cause": "dns_failed",
        })

    def test_unlinked_legacy_runtime_reports_only_enrollment_state(self):
        self.binary = Path(self.home) / "bin" / "t3.js"
        node = "/fixture/bin/node"
        self.link.update(desired=False, authenticated=False, linked=False, reachability=None)
        for status in ("pending", "approved", "expired"):
            with self.subTest(status=status):
                self.run_check.reset_mock()
                self.run_check.side_effect = [self.completed(self.link), self.completed({
                    "status": status, "requestId": "fixture-id", "code": "fixture-code",
                    "for": "enrollment@example.com", "lastError": "private error",
                })]
                self.assertEqual(self.probe(node), {
                    "status": "unlinked", "enrollment": status, "relay_client": "available",
                })
                commands = [call.args[0] for call in self.run_check.call_args_list]
                self.assertEqual(commands, [
                    [node, str(self.binary), "connect", *args, "--base-dir", str(self.base_dir), "--json"]
                    for args in (["status"], ["request", "status"])
                ])
                self.assertEqual(self.run_check.call_args.kwargs["timeout"], 5)

    def test_persistent_modes_do_not_require_an_enrollment_probe(self):
        for status, fields in (
            ("revoked", {"revoked": True}),
            ("disabled", {"desired": False}),
            ("authorization_missing", {"authenticated": False}),
            ("publish_only", {"linkMode": "publish_only"}),
            ("unchecked", {"reachability": None}),
        ):
            with self.subTest(status=status):
                self.run_check.reset_mock()
                self.run_check.return_value = self.completed({**self.link, **fields})
                self.assertEqual(self.probe(), {"status": status, "relay_client": "available"})
                self.assertEqual(self.run_check.call_count, 1)

    def test_disabled_with_no_enrollment(self):
        self.link.update(desired=False, authenticated=False, linked=False, reachability=None)
        self.run_check.side_effect = [self.completed(self.link), self.completed({}, code=1)]
        self.assertEqual(self.probe(), {"status": "disabled", "relay_client": "available"})

    def test_failed_and_invalid_native_probes_are_unavailable(self):
        for result in (
            self.completed(self.link, code=1),
            self.completed({**self.link, "linked": 1}),
            subprocess.CompletedProcess([], 0, "private non-JSON output", ""),
        ):
            with self.subTest(result=result):
                self.run_check.return_value = result
                self.assertEqual(self.probe(), {"status": "unavailable"})
        self.run_check.side_effect = subprocess.TimeoutExpired("t3", 35)
        self.assertEqual(self.probe(), {"status": "unavailable"})
