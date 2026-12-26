"""Short-code approval and the controller's reachability report."""

from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import os
import tempfile
import socket
import struct
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lib.headscale import management, pending, reachability
from lib.headscale.admin import AdminError
from lib.headscale.management_cli import add_headscale_management_parser, run_headscale_management_command
from lib.headscale.server import PENDING_LOG_TAG, render_nginx

URL = "https://vpn.example.com"
SERVER_ID = "e23c52b1-1e80-4f91-9a68-f15c530c1d21"
FIRST = "hskey-authreq-" + "a" * 18 + "Xy3_9q"
SECOND = "hskey-authreq-" + "b" * 18 + "xY3_9Q"
OTHER = "hskey-authreq-" + "c" * 18 + "zzzz-1"


class ApprovalTests(unittest.TestCase):
    def setUp(self):
        self.admin = SimpleNamespace(endpoint=URL, users=lambda: [{"id": "1", "name": name} for name in self.people])
        self.people = ["alice"]
        self.journal = self.enterContext(patch.object(pending, "native", return_value="\n".join((FIRST, OTHER, FIRST, "noise"))))
        self.register = self.enterContext(patch.object(
            pending, "execute_admin_action", side_effect=lambda action, values, **options: {"node": {"id": "7", **values}}))

    def test_a_typed_ending_or_pasted_command_selects_one_device(self):
        for code in ("Xy3_9q", "xy3_9Q", FIRST, f"headscale auth register --auth-id {FIRST} --user USERNAME", f"{URL}/register/{FIRST}"):
            with self.subTest(code=code):
                result = pending.approve_pending(self.admin, code, None)
                self.assertEqual(FIRST, result["node"]["auth_id"])
                self.assertEqual("alice", result["user"])
                self.register.assert_called_with("register", {"user": "alice", "auth_id": FIRST}, expected_endpoint=URL)
        command = self.journal.call_args.args[0]
        self.assertIn("--unit=nginx.service", command)
        self.assertIn("--identifier=" + PENDING_LOG_TAG, command)

    def test_an_exact_ending_wins_over_a_case_difference(self):
        self.journal.return_value = f"{FIRST}\n{SECOND}"
        self.assertEqual(SECOND, pending.approve_pending(self.admin, "xY3_9Q", None)["node"]["auth_id"])
        self.assertEqual("ambiguous", pending.approve_pending(self.admin, "xy3_9q", None)["reason"])

    def test_nothing_is_approved_without_one_match_and_owner(self):
        self.assertEqual("missing", pending.approve_pending(self.admin, "nothere", None)["reason"])
        self.people = ["alice", "bob"]
        self.assertEqual(["alice", "bob"], pending.approve_pending(self.admin, "Xy3_9q", None)["users"])
        for code in ("", "3_9q", "Xy3 9q", "x" * 25, None):
            with self.subTest(code=code), self.assertRaises(ValueError):
                pending.approve_pending(self.admin, code, "alice")
        self.register.assert_not_called()
        self.register.side_effect = AdminError("expired")
        self.assertEqual("refused", pending.approve_pending(self.admin, "Xy3_9q", "bob")["reason"])

    def test_only_sign_in_pages_are_logged(self):
        site = render_nginx("vpn.example.com")
        self.assertEqual(1, site.count("access_log syslog:"))
        self.assertIn(f"if=${PENDING_LOG_TAG};", site)
        self.assertIn('"~^/register/(hskey-authreq-[A-Za-z0-9_-]{24})$" $1; default \'\';', site)
        self.assertNotIn("syslog", render_nginx("vpn.example.com", pending_log=False))


class CommandTests(unittest.TestCase):
    def run_command(self, *arguments):
        parser = argparse.ArgumentParser()
        add_headscale_management_parser(parser.add_subparsers())
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
            code = run_headscale_management_command(parser.parse_args(["headscale-manage", *arguments]))
        return code, output.getvalue(), errors.getvalue()

    def setUp(self):
        workspace = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"BASALTWATER_WORKSPACE": workspace}))
        self.binding = SimpleNamespace(endpoint=URL, ssh=SimpleNamespace(host="192.0.2.10"))
        self.enterContext(patch.object(management, "resolve_management", return_value=self.binding))
        self.control = self.enterContext(patch.object(management, "_control"))

    def test_approve_explains_each_refusal(self):
        for response, message in (({"reason": "user", "users": ["alice", "bob"]}, "--user: alice, bob"),
                                  ({"reason": "missing"}, "expire after 15 minutes"),
                                  ({"reason": "ambiguous"}, "more characters"), ({"reason": "refused"}, "nodes-list")):
            self.control.return_value = {"node": None, **response}
            with self.subTest(message=message):
                code, output, errors = self.run_command("approve", "mesh", "--code", "Xy3_9q")
                self.assertEqual((1, ""), (code, output))
                self.assertIn(message, errors)
        self.control.return_value = {"node": {"id": "7"}, "user": "alice"}
        self.assertEqual(0, self.run_command("approve", "mesh", "--code", "Xy3_9q")[0])
        self.control.assert_called_with(self.binding, "approve", {"code": "Xy3_9q", "user": None})
        self.control.reset_mock()
        self.assertIn("at least the last 6", self.run_command("approve", "mesh", "--code", "abc")[2])
        with patch("sys.stdin", io.StringIO()):
            self.assertIn("--code", self.run_command("approve", "mesh")[2])
        self.control.assert_not_called()

    def test_check_reports_each_path_and_fails_for_any_problem(self):
        nodes = {"nodes": [{"id": "1", "online": True}, {"id": "2", "online": False}]}
        status = {"problems": [], "checked": 1, "backup": None, "alerts": True, "version": "0.29.9", "newest": "0.29.9"}
        self.control.side_effect = lambda _binding, action, _parameters: status if action == "status" else nodes
        server = SimpleNamespace(id=SERVER_ID, name="mesh", url=URL, onboarding_url=None)
        for ok in (True, False):
            with self.subTest(ok=ok), patch("lib.headscale.registry.resolve_server", return_value=server), \
                    patch.object(reachability, "check_reachability", return_value=[reachability.Check(ok, "vpn")]):
                code, output, _errors = self.run_command("check", "mesh")
            self.assertEqual(0 if ok else 1, code)
            self.assertIn("1 of 2 enrolled systems online", output)
            self.assertIn("No backup of this server on this controller: basaltw headscale-manage backup mesh", output)
            self.assertIn("The server's own checks pass", output)
        status.update(problems=[{"severity": "warning", "message": "The certificate expires"}], alerts=False, version="0.29.8")
        with patch("lib.headscale.registry.resolve_server", return_value=server), \
                patch.object(reachability, "check_reachability", return_value=[reachability.Check(True, "vpn")]):
            code, output, _errors = self.run_command("check", "mesh")
            self.assertEqual(1, code)
            for message in ("The certificate expires", "with --notify", "with --headscale-upgrade for 0.29.9"):
                self.assertIn(message, output)
            # An earlier server has no such report, which is no failure.
            self.control.side_effect = lambda _binding, action, _parameters: nodes if action == "admin" else exec("raise RuntimeError()")
            code, output, _errors = self.run_command("check", "mesh")
            self.assertEqual(0, code)
            self.assertIn("patch it to install them", output)


class ReachabilityTests(unittest.TestCase):
    def check(self, *, dns=("198.51.100.34",), public=True, direct=True, relay_public=True, relay_direct=True):
        reachable = {address: public for address in dns} | {"192.0.2.10": direct}
        relay = {address: relay_public for address in dns} | {"192.0.2.10": relay_direct}
        with patch.object(reachability, "_addresses", return_value=list(dns)), \
                patch.object(reachability, "_https_ok", side_effect=lambda name, address, path: reachable[address]), \
                patch.object(reachability, "stun_answers", side_effect=relay.get):
            return reachability.check_reachability(URL, "https://join.example.com", "192.0.2.10")

    def test_each_failure_names_the_step_that_fixes_it(self):
        self.assertTrue(all(result.ok for result in self.check()))
        for options, messages in (
            ({"public": False}, ["NAT loopback", "NAT loopback", "answers on UDP"]),
            ({"dns": ()}, ["does not resolve here", "does not resolve here", "forward UDP 3478"]),
            ({"public": False, "direct": False}, ["on the server itself"] * 2 + ["answers on UDP"]),
            ({"relay_public": False}, ["answers over HTTPS"] * 2 + ["forward UDP 3478 to 192.0.2.10"]),
            ({"relay_public": False, "relay_direct": False}, ["answers over HTTPS"] * 2 + ["does not answer on UDP"]),
        ):
            with self.subTest(options=options):
                for result, message in zip(self.check(**options), messages, strict=True):
                    self.assertIn(message, result.message)

    def test_relay_probe_accepts_only_its_own_reply(self):
        for valid in (True, False):
            with self.subTest(valid=valid), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server:
                server.bind(("127.0.0.1", 0))

                def answer():
                    request, peer = server.recvfrom(2048)
                    self.assertEqual(len(request) - 20, struct.unpack(">H", request[2:4])[0])
                    self.assertIn(b"tailnode", request)
                    server.sendto(b"\x01\x01\x00\x00" + (request[4:20] if valid else bytes(16)), peer)

                thread = threading.Thread(target=answer)
                thread.start()
                with patch.object(reachability, "STUN_PORT", server.getsockname()[1]):
                    self.assertEqual(valid, reachability.stun_answers("127.0.0.1"))
                thread.join(5)


if __name__ == "__main__":
    unittest.main()
