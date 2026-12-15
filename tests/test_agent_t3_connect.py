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

    def relay_log(self):
        self.run_check.return_value = self.completed(self.link)
        path = self.base_dir / "userdata" / "logs" / "relay-client.ndjson"
        path.parent.mkdir(parents=True)
        return path

    @staticmethod
    def event(label, second, output="", pid=12):
        return json.dumps({
            "timestamp": f"2026-01-01T00:00:{second}Z",
            "message": [f"Relay client {label}", {"pid": pid, "tunnelId": "private", "output": output}],
        }) + "\n"

    def test_only_first_registration_for_latest_process_is_reported(self):
        start = "process started; waiting for tunnel connection"
        registered = "tunnel connection registered"
        warning = "reported a transport warning"
        path = self.relay_log()
        path.write_text(
            self.event(start, "01", pid=10)
            + self.event(registered, "03", "ip=2001:db8::2 protocol=quic", pid=10)
            + self.event(start, "05.250")
            + self.event(warning, "06", "dial tcp [2001:db8::1]:7844: i/o timeout")
            + self.event(registered, "07", "ip=2001:db8::2 protocol=quic", pid=10)
            + self.event(registered, "10.500", "fixture ip=192.0.2.1 location=private protocol=http2")
            + self.event(registered, "13", "ip=2001:db8::2 protocol=quic")
        )
        self.assertEqual(self.probe(), {
            "status": "reachable", "relay_client": "available",
            "relay_startup": {"registration_ms": 5250, "address_family": "ipv4",
                              "protocol": "http2", "ipv6_dial_failed": True, "ipv6_dial_error": "timeout"},
        })
        self.link["reachability"] = {"status": "unchecked"}
        self.run_check.return_value = self.completed(self.link)
        self.assertNotIn("relay_startup", self.probe())

    def test_last_ipv6_error_is_bounded_to_the_current_startup_and_redacted(self):
        path = self.relay_log()
        start = self.event("process started; waiting for tunnel connection", "01")
        warning = "reported a transport warning"
        dial = "dial tcp [2001:db8::1]:7844: connect: "
        registered = self.event("tunnel connection registered", "07", "ip=192.0.2.1 protocol=http2")
        for message, code in (("no route to host", "no_route_to_host"),
                              ("network is unreachable", "network_unreachable"),
                              ("private diagnostics", "other")):
            path.write_text(start + self.event(warning, "02", dial + "i/o timeout")
                            + self.event(warning, "04", dial + message)
                            + self.event(warning, "05", "dial tcp [bad:::]:7844: i/o timeout")
                            + registered + self.event(warning, "08", dial + "i/o timeout"))
            summary = self.probe()["relay_startup"]
            self.assertEqual(summary["ipv6_dial_error"], code)
            self.assertNotIn("private", json.dumps(summary))
            self.assertNotIn("2001:db8", json.dumps(summary))
        path.write_text(start + self.event(warning, "02", dial + "no route to host") + start + registered)
        self.assertNotIn("ipv6_dial_error", self.probe()["relay_startup"])

    def test_incomplete_stopped_and_invalid_log_observations_are_omitted(self):
        path = self.relay_log()
        start = self.event("process started; waiting for tunnel connection", "04")
        route = "ip=2001:db8::2 protocol=quic"
        registered = "tunnel connection registered"
        complete = start + self.event(registered, "07", route)
        path.write_text(complete)
        self.assertEqual(self.probe()["relay_startup"], {
            "registration_ms": 3000, "address_family": "ipv6", "protocol": "quic", "ipv6_dial_failed": False,
        })
        for content in (
            complete + start, complete + self.event("stopped", "09"), complete.rstrip(),
            start + self.event(registered, "02", route), start + self.event(registered, "invalid", route),
            start + self.event(registered, "07", "ip=999.0.0.1 protocol=http2"),
            start + self.event(registered, "07", "ip=192.0.2.1 protocol=private"),
            start + "x" * 65536 + "\n" + self.event(registered, "07", route),
        ):
            with self.subTest(content=content[-100:]):
                path.write_bytes(b"\xff\n[]\n" + content.encode())
                self.assertEqual(self.probe(), {"status": "reachable", "relay_client": "available"})
        source = path.rename(path.with_suffix(".old"))
        source.write_text(complete)
        path.symlink_to(source)
        self.assertNotIn("relay_startup", self.probe())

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
