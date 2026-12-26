"""The control server notices problems before devices lose access."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import ssl
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from common.service_tools import headscale_watch as tool
from lib.config import SetupConfig
from lib.headscale import status, watch
from lib.headscale.machine_certificate import Certificate
from lib.headscale.server import INSTALL_VERSION, ServerPaths
from lib.headscale.watch import Problem
from web import headscale_watch_steps as steps

NAMES = ["vpn.example.com", "join.example.com"]
DAY = 86400
NOW = 1_800_000_000
DOWN = Problem("headscale", "error", "Headscale is not running")
EXPIRING = Problem("certificate:vpn.example.com", "warning", "expires in 9 days")


class InspectionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.root / "state.json"
        self.state.write_text("{}")
        os.utime(self.state, (NOW - 60, NOW - 60))
        self.health = self.enterContext(patch.object(watch, "health"))
        self.relay = self.enterContext(patch.object(watch, "stun_answers", return_value=True))
        self.enterContext(patch.object(watch.socket, "create_connection"))
        self.context = self.enterContext(patch.object(watch.ssl, "create_default_context")).return_value
        self.stream = self.context.wrap_socket.return_value.__enter__.return_value
        self.connection = self.enterContext(patch.object(watch.http.client, "HTTPSConnection")).return_value
        self.connection.getresponse.return_value.status = 200
        self.certificate(80)
        self.machines = {}
        self.enterContext(patch.object(watch, "registered", side_effect=lambda directory: sorted(self.machines)))
        self.enterContext(patch.object(watch, "read_certificate", side_effect=lambda path: self.machines[path.stem]))

    def certificate(self, days_left: float, lifetime: int = 90) -> None:
        form = "%b %d %H:%M:%S %Y GMT"
        self.stream.getpeercert.return_value = {
            key: time.strftime(form, time.gmtime(NOW + days * DAY))
            for key, days in (("notBefore", days_left - lifetime), ("notAfter", days_left))}

    def keys(self, **options):
        return [f"{problem.severity}:{problem.key}" for problem in
                watch.inspect(NAMES, managed_dns=True, now=NOW, dns_state=self.state, **options)]

    def test_a_working_server_has_no_problem(self):
        self.assertEqual([], self.keys())
        self.connection.getresponse.return_value.status = 403
        self.assertEqual(["error:site:vpn.example.com"], self.keys(), "a page limited to chosen networks still works")

    def test_a_certificate_that_missed_its_renewal_is_reported_in_time(self):
        for days, lifetime, reported in ((20, 90, False), (17, 90, True), (10, 45, False), (8, 45, True), (0.5, 90, True)):
            with self.subTest(days=days, lifetime=lifetime):
                self.certificate(days, lifetime)
                self.assertEqual([f"warning:certificate:{name}" for name in NAMES] if reported else [], self.keys())
        rejected = ssl.SSLCertVerificationError("expired")
        rejected.verify_message = "certificate has expired"
        self.context.wrap_socket.side_effect = rejected
        self.assertEqual([f"error:certificate:{name}" for name in NAMES], self.keys())
        self.context.wrap_socket.side_effect = ConnectionRefusedError
        self.assertEqual([f"error:site:{name}" for name in NAMES], self.keys())

    def test_a_machine_that_cannot_keep_its_certificate_is_reported(self):
        good, late = (Certificate(frozenset(), "", NOW - (90 - left) * DAY, NOW + left * DAY) for left in (80, 17))
        self.machines = {"agent-1.mesh.example.com": good, "agent-2.mesh.example.com": good}
        self.assertEqual([], self.keys())
        for unrenewed in (late, None):
            self.machines["agent-2.mesh.example.com"] = unrenewed
            self.assertEqual(["warning:machine-certificate:agent-2.mesh.example.com"], self.keys())
        self.machines["agent-2.mesh.example.com"] = good
        paths = []
        self.connection.request.side_effect = lambda method, path, **options: paths.append(path)
        self.connection.getresponse.side_effect = lambda: SimpleNamespace(
            status=404 if paths[-1].endswith(".pem") else 200, read=lambda *size: b"")
        self.assertEqual(["warning:machine-certificates"], self.keys())
        self.assertEqual("/basaltwater/certificates/agent-1.mesh.example.com.pem", paths[-1])

    def test_a_stopped_server_is_one_problem(self):
        self.health.side_effect = RuntimeError("failed")
        self.relay.return_value = False
        self.assertEqual(["error:headscale"], self.keys())
        self.health.side_effect = None
        self.assertEqual(["error:relay"], self.keys())

    def test_address_updates_that_stopped_are_reported(self):
        os.utime(self.state, (NOW - 3 * 3600,) * 2)
        self.assertEqual(["warning:public-dns"], self.keys())
        self.assertEqual([], watch.inspect(NAMES, managed_dns=False, now=NOW, dns_state=self.state))
        self.state.unlink()
        self.assertEqual([], self.keys())


class NotificationTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = ServerPaths(private=root)
        self.now = NOW
        self.enterContext(patch.object(tool.time, "time", side_effect=lambda: self.now))
        self.sleep = self.enterContext(patch.object(tool.time, "sleep"))
        self.inspect = self.enterContext(patch.object(tool, "inspect", return_value=[]))
        self.targets = self.enterContext(patch.object(tool, "load_notification_configs_from_state", return_value=["target"]))
        self.send = self.enterContext(patch.object(tool, "send_notification_safe", return_value=True))

    def run_at(self, minutes: int, problems: list[Problem]) -> list[tuple[str, str]]:
        self.now = NOW + minutes * 60
        self.inspect.return_value = problems
        self.send.reset_mock()
        tool.watch(NAMES, managed_dns=True, paths=self.paths)
        return [(call.kwargs["state"], call.kwargs["status"]) for call in self.send.call_args_list]

    def test_each_change_is_sent_once_with_a_daily_reminder(self):
        self.assertEqual([], self.run_at(0, []))
        self.sleep.assert_not_called()
        self.assertEqual([("firing", "warning")], self.run_at(15, [EXPIRING]))
        self.assertEqual([], self.run_at(30, [EXPIRING]))
        self.assertEqual([("firing", "error")], self.run_at(45, [DOWN]))
        self.assertEqual([("firing", "error")], self.run_at(45 + 24 * 60, [DOWN]))
        self.assertEqual([("resolved", "good")], self.run_at(60 + 24 * 60, []))
        self.assertEqual([], self.run_at(75 + 24 * 60, []))
        self.assertEqual(0o600, (self.paths.private / watch.REPORT).stat().st_mode & 0o777)

    def test_a_brief_interruption_is_not_reported(self):
        self.inspect.side_effect = [[DOWN], []]
        self.assertEqual([], tool.watch(NAMES, managed_dns=True, paths=self.paths))
        self.sleep.assert_called_once_with(tool.CONFIRM_SECONDS)
        self.send.assert_not_called()

    def test_an_undelivered_problem_is_sent_again(self):
        self.send.return_value = False
        self.assertEqual(1, len(self.run_at(0, [DOWN])))
        self.assertEqual(1, len(self.run_at(15, [DOWN])))
        self.targets.return_value = []
        self.assertEqual([], self.run_at(30, [DOWN]))
        self.assertEqual("Headscale is not running", watch.read_report(self.paths)["problems"][0]["message"])

    def test_the_command_waits_for_a_fresh_boot(self):
        for uptime, checked in ((60, False), (3600, True)):
            with self.subTest(uptime=uptime), patch("sys.argv", ["watch", "--managed-dns", *NAMES]), \
                    patch.object(tool, "watch", return_value=[DOWN]) as run, redirect_stdout(io.StringIO()) as output, \
                    patch.object(tool, "Path", return_value=MagicMock(read_text=lambda: f"{uptime}.5 1.0")):
                self.assertEqual(0, tool.main())
                self.assertEqual(checked, run.called)
                self.assertEqual("error: Headscale is not running\n" if checked else "", output.getvalue())

    def test_the_summary_carries_display_values_only(self):
        self.run_at(0, [DOWN])
        admin = SimpleNamespace(paths=self.paths, endpoint="https://vpn.example.com", version="0.29.8")
        with patch.object(status, "inspect_access", return_value={"mode": "personal"}), \
                patch.object(status, "load_notification_configs_from_state", return_value=[]):
            summary = status.server_status(admin)
            self.assertEqual({
                "endpoint": "https://vpn.example.com", "version": "0.29.8", "newest": INSTALL_VERSION, "access": "personal",
                "checked": NOW, "problems": [{"severity": "error", "message": DOWN.message}], "backup": None, "certificates": None, "alerts": False,
            }, summary)
            (self.paths.private / "last-backup.json").write_text(json.dumps({"schema": 1, "time": "2027-01-15T08:00:00+00:00"}))
            self.assertEqual(NOW, status.server_status(admin)["backup"])


class InstallationTests(unittest.TestCase):
    def config(self, **changes):
        return SetupConfig(**{"host": "192.0.2.10", "username": "agent", "system_type": "server_lite", "headscale": True,
                              "headscale_dns": True, "headscale_domain": NAMES[0], "headscale_onboarding_domain": NAMES[1],
                              "headscale_base_domain": "mesh.example.com", **changes})

    def test_the_timer_follows_the_server(self):
        with patch.object(steps, "configure_maintenance_timer", return_value=True) as install, \
                patch.object(steps, "snapshot_unit_file", return_value=b""), patch.object(steps, "remove_units") as remove:
            steps.configure_headscale_watch(self.config(headscale=None))
            install.assert_not_called()
            steps.configure_headscale_watch(self.config())
            self.assertEqual(("--managed-dns", *NAMES), install.call_args.kwargs["script_args"])
            steps.configure_headscale_watch(self.config(headscale_dns=None, headscale_onboarding_domain=None))
            self.assertEqual((NAMES[0],), install.call_args.kwargs["script_args"])
            remove.assert_not_called()
            steps.configure_headscale_watch(self.config(headscale=False))
            remove.assert_called_once_with((f"{steps.NAME}.timer", f"{steps.NAME}.service"))
            install.return_value = False
            with self.assertRaisesRegex(RuntimeError, "not installed"):
                steps.configure_headscale_watch(self.config())


if __name__ == "__main__":
    unittest.main()
