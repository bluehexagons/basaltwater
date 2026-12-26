"""End-to-end local notification management with private fixtures and mock transports."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import ssl
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

import basaltwater
import remote_setup
from common.notification_retry import configure_notification_retry, units
from lib import cachyos_refresh as refresh
from lib import notification_cli as cli
from lib import notification_delivery as delivery
from lib import notifications as sender
from lib.cachyos import cachyos_config_from_args
from lib.cachyos_notification_state import collect_notification_health, record_notification_result
from lib.atomic_io import write_json_atomic

TOKEN = "private_fixture_" + "x" * 32
PANEL = "https://panel.example/api/v1/notifications#" + TOKEN
HOOK = "https://receiver.example/private/path?secret=example"


class DeliveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parser, _, _ = basaltwater.create_basaltwater_parser()

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(refresh, "_account", return_value=SimpleNamespace(
            pw_dir=str(self.home), pw_name="human")))
        self.enterContext(patch.object(cli, "is_cachyos", return_value=True))
        self.enterContext(patch.object(delivery, "is_cachyos", return_value=True))
        self.enterContext(patch("common.cachyos_t3.setup_completion_lock", return_value=contextlib.nullcontext()))
        self.enterContext(patch.object(sender.time, "sleep"))
        self.request = self.enterContext(patch.object(sender, "_open_webhook_request"))
        self.response = MagicMock()
        self.response.__enter__.return_value.status = 202
        self.request.return_value = self.response
        self.config = cachyos_config_from_args(self.parser.parse_args([
            "setup", "agent_cachyos", "localhost", "human", "--node",
            "--notify", "webhook", PANEL, "--notify", "webhook", HOOK,
        ]))
        path = refresh._record_path()
        # Saved setup checks every ancestor below the fixture home.
        directory = self.home
        for part in path.parent.relative_to(self.home).parts:
            directory /= part
            directory.mkdir(mode=0o700)
        write_json_atomic(str(path), refresh.saved_setup_record(self.config))
        self.targets = delivery.saved_targets()
        self.event = sender.Notification("Sample", "sync", "error", "Fixture", event_type="sync.failed")

    def command(self, *args, code=0):
        parsed = self.parser.parse_args(["notify", *args])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            result = basaltwater._dispatch_command(parsed, self.parser)
        output = out.getvalue()
        self.assertEqual(result, code, output)
        for secret in (TOKEN, "private/path", "secret=example"):
            self.assertNotIn(secret, output)
        return output

    def test_concurrent_flush_uses_lock_in_delivery_directory(self):
        with delivery._lock("replay.lock"):
            self.assertTrue((delivery._directory() / "replay.lock").is_file())
            with self.assertRaises(BlockingIOError):
                delivery.flush()

    def test_refresh_rotation_preserves_disabled_panel_and_filter(self):
        self.command("filter", "1", "maintenance.*")
        self.command("disable", "1")
        pinned = PANEL + ".ca-sha256=" + "f" * 64
        with patch("sys.stdin.isatty", return_value=True), patch("getpass.getpass", return_value=pinned):
            self.assertIn("notify replace", self.command("add", "web-panel", code=1))
        saved = self.config.notify_specs
        merged = refresh._merge_webhooks(saved, [["webhook", pinned]])
        new = sender.NotificationConfig("webhook", pinned)
        refresh._preserve_panel_routes(saved, merged, dry_run=True)
        self.assertNotIn(delivery.key(new), delivery.routes())
        with tempfile.TemporaryFile() as lock, \
                patch("common.cachyos_t3.setup_completion_lock", return_value=contextlib.nullcontext(lock.fileno())), \
                patch.object(refresh, "is_cachyos", return_value=True), patch.object(refresh, "preflight_cachyos"), \
                patch.object(refresh, "managed_repository_path", return_value=str(self.home)), \
                patch.object(refresh, "upgrade_channel", return_value={"channel": "dev", "commit": "abc"}), \
                patch.object(refresh, "_exec_private_setup") as execute, contextlib.redirect_stdout(io.StringIO()):
            args = self.parser.parse_args(["refresh", "--notify", "webhook", pinned])
            self.assertEqual(refresh.run_refresh_command(args), 0)
            execute.assert_called_once()
        rules = delivery.routes()
        self.assertEqual(rules[delivery.key(new)], {"enabled": False, "events": ["maintenance.*"]})
        self.assertTrue(sender.NotificationSender([new]).send(self.event))
        self.request.assert_not_called()

    def test_refresh_refuses_to_combine_conflicting_panel_filters(self):
        self.command("disable", "1")
        saved = [*self.config.notify_specs, ["webhook", PANEL + "other"]]
        merged = refresh._merge_webhooks(saved, [["webhook", PANEL + ".ca-sha256=" + "a" * 64]])
        before = delivery.routes()
        with self.assertRaisesRegex(ValueError, "different filters"):
            refresh._preserve_panel_routes(saved, merged)
        self.assertEqual(delivery.routes(), before)

    def test_damaged_history_and_retry_do_not_leak_or_block_other_events(self):
        for target in self.targets:
            delivery.record(target, self.event, sender.WebhookFailure.CONNECTION, retryable=True)
        state = delivery.snapshot()
        state["history"][delivery.key(self.targets[1])]["last_failure"] = TOKEN
        state["pending"][0]["event"].pop("event_id")
        state["pending"].insert(0, None)
        delivery._write(state)
        self.command("status")
        self.assertEqual(delivery.flush(force=True), (1, 0))
        self.request.assert_called_once()
        self.assertEqual(self.request.call_args.args[0].full_url, HOOK)
        self.assertEqual(delivery.snapshot()["discarded"], 2)
        self.assertFalse(delivery.snapshot()["pending"])

    def test_list_status_and_probes_are_secret_free_and_never_post(self):
        self.assertIn("web-panel", self.command("list"))
        self.assertIn("Pending 0", self.command("status"))
        self.command("trust", "list")
        with patch("lib.notification_cli.http.client.HTTPSConnection") as peer:
            peer.return_value.sock.getpeercert.return_value = {"notAfter": "Jan 1 00:00:00 2030 GMT"}
            self.assertIn("expires Jan 1", self.command("test", "1", "--probe-only"))
            peer.return_value.connect.assert_called_once()
            peer.return_value.request.assert_not_called()
            peer.return_value.connect.side_effect = ssl.SSLError(TOKEN)
            probe_err = self.command("test", "1", "--probe-only", code=1)
            self.assertIn("probe failed", probe_err)
            self.assertIn("TLS handshake failed", probe_err)
        self.request.assert_not_called()
        self.assertFalse(delivery._directory().exists())

    def test_notify_test_prints_contextual_http_error_without_secrets(self):
        self.request.side_effect = HTTPError(HOOK, 403, TOKEN, None, None)
        output = self.command("test", "2", code=1)
        self.assertIn("HTTP 403 (Forbidden)", output)
        self.assertIn("basaltw notify replace", output)

    def test_notify_flush_prints_contextual_failure_reason_without_secrets(self):
        delivery.record(self.targets[1], self.event, sender.WebhookFailure.CONNECTION, retryable=True)
        self.request.side_effect = HTTPError(HOOK, 503, TOKEN, None, None)
        output = self.command("flush", "--force", code=1)
        self.assertIn("failed 1", output)
        self.assertIn("HTTP 503 (Service Unavailable)", output)
        self.assertIn("https://receiver.example", output)

    def test_delivery_test_and_disabled_destinations(self):
        self.command("disable", "1")
        self.assertIn("skipped", self.command("test"))
        self.request.assert_called_once()
        self.assertEqual(json.loads(self.request.call_args.args[0].data)["event"]["type"], "notification.test")
        self.assertIn("Last success 20", self.command("status"))
        self.command("enable", "1")
        self.command("test", "1")
        self.assertEqual(self.request.call_count, 2)
        self.assertEqual(self.request.call_args.args[0].get_header("Authorization"), "Bearer " + TOKEN)

    def test_management_preserves_setup_and_filters_without_sending(self):
        self.command("filter", "1", "security.*", "sync.failed")
        self.command("filter", "2", "development.*")
        self.assertTrue(sender.NotificationSender(self.targets).send(self.event))
        self.request.assert_called_once()
        self.assertEqual(self.request.call_args.args[0].full_url, PANEL.partition("#")[0])
        record_notification_result(self.config, success=True, delivered=True)
        self.assertEqual(collect_notification_health(self.config)[0], "deferred")
        self.command("remove", "3", code=1)
        self.command("filter", "1", "*bad", code=1)
        with patch("sys.stdin.isatty", return_value=True), patch("getpass.getpass", return_value="https://new.example/hook"):
            self.command("replace", "1", "webhook")
            self.assertIn("security.*", self.command("list"))
            self.command("add", "webhook", code=1)
            self.command("remove", "1")
            self.command("add", "webhook")
        restored = refresh.load_saved_setup()[1]
        self.assertTrue(restored.install_node)
        self.assertEqual(restored.notify_specs, [["webhook", HOOK], ["webhook", "https://new.example/hook"]])
        self.assertEqual(refresh._record_path().stat().st_mode & 0o777, 0o600)
        self.request.assert_called_once()

    def test_transient_failure_replays_only_failed_target_with_original_event_id(self):
        self.request.side_effect = [URLError(ConnectionRefusedError()) for _ in range(3)] + [self.response]
        self.assertFalse(sender.NotificationSender(self.targets).send(self.event))
        self.assertEqual(len(delivery.snapshot()["pending"]), 1)
        self.assertEqual(delivery.flush(), (0, 0))
        path = delivery._path()
        self.assertNotIn(TOKEN, path.read_text())
        self.assertNotIn(HOOK, path.read_text())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.request.side_effect = None
        self.command("disable", "1")
        self.assertEqual(delivery.flush(force=True), (0, 0))
        self.command("enable", "1")
        self.assertIn("accepted 1", self.command("flush", "--force"))
        self.assertEqual(self.request.call_count, 5)
        payload = json.loads(self.request.call_args.args[0].data)
        self.assertEqual(payload["event"]["id"], self.event.event_id)
        self.assertEqual(payload["data"]["sender_delivery"]["previous_failures"], 1)
        self.assertNotIn("sender_delivery", self.event.data or {})
        self.assertEqual(delivery.snapshot()["pending"], [])

    def test_pending_event_never_moves_to_a_replacement_and_expires(self):
        for target in self.targets:
            delivery.record(target, self.event, sender.WebhookFailure.CONNECTION, retryable=True)
        self.command("remove", "1")
        self.command("disable", "1")
        self.assertEqual(delivery.flush(force=True), (0, 0))
        self.assertEqual(len(delivery.snapshot()["pending"]), 1)
        with patch.object(delivery.time, "time", return_value=self.event_time() + 8 * 86400):
            self.assertEqual(delivery.flush(), (0, 0))
        self.assertEqual(delivery.snapshot()["discarded"], 2)
        self.request.assert_not_called()

    def test_recovery_supersedes_queued_alert_before_replay(self):
        self.event.dedup_key = "fixture"
        delivery.record(self.targets[0], self.event, sender.WebhookFailure.CONNECTION, retryable=True)
        recovered = sender.Notification("Recovery", "sync", "good", "Resolved", state="resolved",
                                        event_type=self.event.event_type, dedup_key="fixture")
        self.assertTrue(sender.NotificationSender(self.targets[:1]).send(recovered))
        self.assertEqual(delivery.flush(force=True), (0, 0))
        self.assertFalse(delivery.snapshot()["pending"])
        self.request.assert_called_once()

    def test_failed_upgrade_uses_maintenance_filter_without_forwarding_error_text(self):
        self.command("filter", "1", "maintenance.*")
        self.command("filter", "2", "setup")
        with patch("lib.cachyos.preflight_cachyos"), \
                patch("common.cachyos_steps.upgrade_cachyos_packages", side_effect=RuntimeError(TOKEN)) as update, \
                patch.object(remote_setup, "get_steps_for_system_type", return_value=[("Upgrade packages", update)]), \
                self.assertRaises(RuntimeError):
            remote_setup.run_cachyos_setup(self.config)
        self.request.assert_called_once()
        request = self.request.call_args.args[0]
        self.assertEqual(json.loads(request.data)["event"]["type"], "maintenance.cachyos.update")
        self.assertNotIn(TOKEN, request.data.decode())
        self.assertEqual(collect_notification_health(self.config)[0], "available")

    def event_time(self):
        return delivery.time.time()

    def test_permanent_failures_are_never_queued_and_transient_retries_back_off(self):
        self.request.side_effect = [HTTPError(HOOK, 403, "", None, None), URLError(ssl.SSLCertVerificationError())]
        self.assertFalse(sender.NotificationSender(self.targets).send(self.event))
        self.assertEqual(delivery.snapshot()["pending"], [])
        self.request.side_effect = HTTPError(HOOK, 503, "", None, None)
        self.assertFalse(sender.NotificationSender(self.targets[:1]).send(self.event))
        self.assertEqual(delivery.flush(force=True), (0, 1))
        item, = delivery.snapshot()["pending"]
        self.assertEqual(item["attempt"], 1)
        self.assertGreater(item["due"], self.event_time() + 590)

    def test_filter_symlink_fails_closed_and_failed_renewal_keeps_selection(self):
        before = refresh._record_path().read_bytes()
        with patch.object(cli, "renew_trust", side_effect=ValueError(TOKEN)):
            self.command("trust", "renew", "1", "--sha256", "f" * 64, code=1)
        self.assertEqual(refresh._record_path().read_bytes(), before)
        delivery._routes_path().symlink_to(refresh._record_path())
        self.assertFalse(sender.NotificationSender(self.targets).send(self.event))
        self.command("disable", "1", code=1)
        self.request.assert_not_called()
        self.assertEqual(refresh._record_path().read_bytes(), before)

    def test_debian_edits_update_only_local_selection(self):
        saved = {"username": "human", "system_type": "server_lite", "notify_specs": self.config.notify_specs}
        with patch.object(cli, "is_cachyos", return_value=False), patch.object(os, "geteuid", return_value=0), \
                patch("lib.operation_state.OperationStateStore") as lock, \
                patch("lib.machine_state.load_setup_config", return_value=saved), \
                patch("lib.machine_state.save_setup_config") as save, \
                patch.object(delivery, "saved_targets", return_value=self.targets), patch.object(delivery, "routes", return_value={}):
            lock.return_value.ownership.return_value.__enter__.return_value.load.return_value = None
            self.command("remove", "1")
            save.assert_called_once_with({**saved, "notify_specs": [["webhook", HOOK]]})

    def test_timer_definitions_use_separate_account_workers(self):
        files = units(desktop=False, username="human")
        self.assertEqual(len(files), 4)
        self.assertIn("User=human", files["basaltwater-notify-retry-user.service"])
        self.assertNotIn("User=", files["basaltwater-notify-retry.service"])
        account = SimpleNamespace(pw_uid=os.geteuid(), pw_name="human", pw_dir=str(self.home))
        with patch("common.notification_retry.pwd.getpwuid", return_value=account), \
                patch("common.notification_retry.can_manage_system_services", return_value=True), \
                patch("common.notification_retry.run") as run:
            if account.pw_uid:
                configure_notification_retry(self.config)
                self.assertIn("--user", run.call_args.args[0])
                self.assertIn("notify flush", (self.home / ".config/systemd/user/basaltwater-notify-retry.service").read_text())
