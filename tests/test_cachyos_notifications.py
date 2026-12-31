"""Webhook-only CachyOS setup and refresh; no real host or network changes."""

from __future__ import annotations

from contextlib import ExitStack, nullcontext
import getpass
import io
import json
import os
from pathlib import Path
import shlex
import ssl
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

import basaltwater
import remote_setup
from lib import cachyos_refresh as refresh
from lib import notifications
from lib import cachyos_notification_state as notification_state
from lib.arg_parser import create_setup_argument_parser
from lib.cachyos import cachyos_config_from_args, validate_cachyos_config
from lib.remote_utils import is_dry_run, set_dry_run


TOKEN = "fixture_token_012345678901234567890123456789"
TARGET = "https://panel.example/api/v1/notifications#" + TOKEN


class CachyOSNotificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parser, _, _ = basaltwater.create_basaltwater_parser()

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        # A Debian host would otherwise run urllib under the panel TLS mocks.
        stack.enter_context(patch("lib.setup_release_notice.release_notices", return_value=[]))
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        account = SimpleNamespace(pw_dir=str(self.home), pw_name="human")
        stack.enter_context(patch.object(refresh, "_account", return_value=account))
        stack.enter_context(patch.object(refresh, "is_cachyos", return_value=True))
        stack.enter_context(patch.object(refresh, "is_dry_run", return_value=False))
        stack.enter_context(patch.object(refresh, "preflight_cachyos"))
        stack.enter_context(patch.object(refresh, "managed_repository_path", return_value=str(self.home / "installation")))
        stack.enter_context(patch.object(refresh, "get_channel_info", return_value={"channel": "dev"}))
        self.upgrade = stack.enter_context(patch.object(refresh, "upgrade_channel", return_value={
            "commit": "abcdef0123456789", "channel": "dev",
        }))
        self.execute = stack.enter_context(patch.object(refresh.os, "execv"))
        lock_file = stack.enter_context(tempfile.TemporaryFile())
        stack.enter_context(patch("common.cachyos_t3.setup_completion_lock",
            side_effect=lambda config: nullcontext(lock_file.fileno())))
        stack.enter_context(patch("common.cachyos_reboot.report_reboot_notice"))
        self.preflight = stack.enter_context(patch("lib.cachyos.preflight_cachyos"))
        self.doctor = stack.enter_context(patch("lib.cachyos_doctor.collect_cachyos_doctor", return_value={"capabilities": []}))
        stack.enter_context(patch("lib.cachyos_health.source_metadata", return_value={"commit": "fixture"}))
        stack.enter_context(patch.object(remote_setup.socket, "gethostname", return_value="workstation"))
        self.step = MagicMock()
        self.plan = stack.enter_context(patch.object(remote_setup, "get_steps_for_system_type", return_value=[
            ("Installing tools", self.step), ("Saving selection", refresh.save_successful_setup),
        ]))
        response = MagicMock()
        response.__enter__.return_value.status = 204
        self.request = stack.enter_context(patch.object(notifications, "_open_webhook_request", return_value=response))
        # Quiet setup can verify TLS without going through the HTTP transport.
        self.peer = stack.enter_context(patch("http.client.HTTPSConnection"))
        stack.enter_context(patch.object(notifications.time, "sleep"))
        self.record = self.home / ".local/state/basaltwater/cachyos/last-setup.json"
        previous_dry_run = is_dry_run()
        self.addCleanup(set_dry_run, previous_dry_run)
        set_dry_run(False)

    def config(self, *options):
        return cachyos_config_from_args(self.parser.parse_args([
            "setup", "agent_cachyos", "localhost", "human", *options,
        ]))

    def webhook_config(self, *options):
        return self.config("--notify", "webhook", TARGET, *options)

    def test_success_sends_shared_payload_after_private_selection_is_saved(self):
        config = self.webhook_config("--notification-ca-file", "/fixture/private-ca.pem", "--node")
        response = self.request.return_value

        def open_request(request, **kwargs):
            self.assertTrue(self.record.exists())
            return response

        self.request.side_effect = open_request
        self.assertEqual(remote_setup.run_cachyos_setup(config), 0)
        request = self.request.call_args.args[0]
        self.assertEqual(request.full_url, "https://panel.example/api/v1/notifications")
        self.assertEqual(request.get_header("Authorization"), "Bearer " + TOKEN)
        self.assertTrue(self.request.call_args.kwargs["strict_https"])
        self.assertEqual(self.request.call_args.kwargs["ca_file"], "/fixture/private-ca.pem")
        payload = json.loads(request.data)
        self.assertEqual(payload["schema_version"], 2)
        self.assertEqual(payload["event"]["status"], "good")
        self.assertEqual(payload["event"]["type"], "setup")
        self.assertEqual(payload["operator"]["system"], "workstation")
        self.assertIn("workstation", payload["operator"]["subject"])
        self.assertNotIn(TOKEN, request.data.decode())
        restored = refresh.load_saved_setup()[1]
        self.assertEqual(restored.notify_specs, [["webhook", TARGET]])
        self.assertEqual(restored.notification_ca_file, "/fixture/private-ca.pem")
        self.assertEqual(stat.S_IMODE(self.record.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.record.parent.stat().st_mode), 0o700)
        evidence = self.record.with_name("last-notification.json")
        self.assertEqual(stat.S_IMODE(evidence.stat().st_mode), 0o600)
        self.assertNotIn(TOKEN, evidence.read_text())
        self.assertNotIn("panel.example", evidence.read_text())
        self.assertEqual(notification_state.collect_notification_health(config)[0], "available")

    def test_failure_notifies_once_without_forwarding_exception_secrets_or_saving(self):
        refresh.save_successful_setup(self.config("--node"))
        before = self.record.read_bytes()
        error = RuntimeError("secret exception " + TARGET)
        self.step.side_effect = error
        with self.assertRaises(RuntimeError) as caught:
            remote_setup.run_cachyos_setup(self.webhook_config())
        self.assertIs(caught.exception, error)
        self.request.assert_called_once()
        payload = json.loads(self.request.call_args.args[0].data)
        self.assertEqual(payload["event"]["status"], "error")
        self.assertIn("Installing tools", payload["operator"]["details"])
        self.assertIn("RuntimeError", payload["operator"]["details"])
        self.assertNotIn("secret exception", json.dumps(payload))
        self.assertNotIn(TOKEN, json.dumps(payload))
        self.assertEqual(self.record.read_bytes(), before)

    def test_preflight_failure_notifies_without_executing_steps(self):
        self.preflight.side_effect = ValueError("wrong session")
        with self.assertRaisesRegex(ValueError, "wrong session"):
            remote_setup.run_cachyos_setup(self.webhook_config())
        self.step.assert_not_called()
        self.assertFalse(self.record.exists())
        self.assertIn("prerequisites", json.loads(self.request.call_args.args[0].data)["operator"]["details"])

    def test_delivery_failure_never_changes_setup_outcome_or_discloses_target(self):
        for transport in (False, RuntimeError("secret transport " + TARGET)):
            for setup_fails in (False, True):
                with self.subTest(transport=type(transport), setup_fails=setup_fails):
                    self.step.side_effect = RuntimeError("original failure") if setup_fails else None
                    with patch.object(remote_setup, "send_setup_notification", return_value=transport,
                                      side_effect=transport if isinstance(transport, Exception) else None), \
                            patch("sys.stderr", new_callable=io.StringIO) as output:
                        if setup_fails:
                            with self.assertRaisesRegex(RuntimeError, "original failure"):
                                remote_setup.run_cachyos_setup(self.webhook_config())
                        else:
                            self.assertEqual(remote_setup.run_cachyos_setup(self.webhook_config()), 0)
                    self.assertIn("delivery was incomplete", output.getvalue())
                    self.assertNotIn(TOKEN, output.getvalue())
                    self.assertNotIn("secret transport", output.getvalue())

    def test_doctor_reports_safe_categories_for_multiple_webhook_failures(self):
        config = self.webhook_config("--notification-strict-https", "--notify", "webhook", "https://other.example/hook")
        self.request.side_effect = [
            URLError(ssl.SSLCertVerificationError(1, "secret certificate detail " + TARGET)),
            HTTPError(TARGET, 403, "secret response", None, None),
        ]

        self.assertEqual(remote_setup.run_cachyos_setup(config), 0)
        self.assertEqual(self.request.call_count, 2)
        receipt = self.record.with_name("last-notification.json").read_text()
        self.assertEqual(json.loads(receipt)["failure_categories"], ["certificate", "http"])
        state, reason = notification_state.collect_notification_health(config)
        self.assertEqual(state, "failed")
        self.assertIn("HTTPS certificate verification failed", reason)
        self.assertIn("--notification-ca-file", reason)
        self.assertIn("unsuccessful HTTP status", reason)
        for private in ("secret", "panel.example", "other.example", TOKEN):
            self.assertNotIn(private, receipt + reason)

    def test_saved_workstation_selection_preserves_default_and_explicit_tls_policy(self):
        for flags, strict in (
            ((), True),
            (("--notification-strict-https",), True),
            (("--notification-allow-unverified-https",), False),
        ):
            with self.subTest(flags=flags):
                config = self.webhook_config(*flags)
                refresh.save_successful_setup(config)
                restored = refresh.load_saved_setup()[1]
                self.assertEqual(remote_setup.run_cachyos_setup(restored), 0)
                self.assertIs(self.request.call_args.kwargs["strict_https"], strict)

    def test_default_certificate_warning_never_claims_delivery_or_masks_other_failures(self):
        for flags, state in (
            ((), "deferred"),
            (("--notification-strict-https",), "failed"),
            (("--notification-ca-file", "/fixture/ca.pem"), "failed"),
            (("--notify", "webhook", "https://other.example/hook"), "failed"),
        ):
            with self.subTest(flags=flags):
                config = self.webhook_config(*flags)
                self.request.reset_mock()
                self.request.side_effect = [
                    URLError(ssl.SSLCertVerificationError(1, TARGET)),
                    HTTPError(TARGET, 403, "private", None, None),
                ]
                with patch("sys.stderr", new_callable=io.StringIO) as output:
                    self.assertEqual(remote_setup.run_cachyos_setup(config), 0)
                self.assertEqual("Notification error:" in output.getvalue(),
                                 bool(config.notification_strict_https or config.notification_ca_file))
                self.assertNotIn(TOKEN, output.getvalue())
                self.assertEqual(self.request.call_count, len(config.notify_specs))
                self.assertTrue(self.request.call_args.kwargs["strict_https"])
                receipt = self.record.with_name("last-notification.json").read_text()
                self.assertEqual(json.loads(receipt)["delivery"], "failed")
                actual, reason = notification_state.collect_notification_health(config)
                self.assertEqual(actual, state)
                self.assertEqual("Warning" in reason, state == "deferred")
                self.assertNotIn(TOKEN, receipt + reason)
                if not flags:
                    strict = self.webhook_config("--notification-strict-https")
                    self.assertIn("different", notification_state.collect_notification_health(strict)[1])

    def test_saved_lan_webhook_enrolls_once_and_reuses_verified_origin(self):
        from lib import notification_trust as trust

        target = TARGET.replace("panel.example", "192.168.1.42:9443")
        config = self.config("--notify", "webhook", target)
        refresh.save_successful_setup(config)
        saved = refresh.load_saved_setup()[1]
        state = self.home / "trust" / "pin.json"
        unknown = ssl.SSLCertVerificationError(1, "unknown issuer")
        unknown.verify_code = 20
        with patch.object(trust, "_lan_pin_path", return_value=(state, os.geteuid())), \
                patch.object(trust, "resource_lock", return_value=nullcontext()), \
                patch.object(trust, "_download", return_value=b"fixture CA") as download, \
                patch.object(trust.http.client, "HTTPSConnection") as peer, \
                patch.object(ssl.SSLContext, "load_verify_locations"):
            peer.return_value.connect.side_effect = [unknown, None]
            self.assertEqual(remote_setup.run_cachyos_setup(saved), 0)
            self.assertTrue(state.exists())
            self.assertNotIn(TOKEN, state.read_text())
            self.assertEqual(peer.return_value.connect.call_count, 2)
            peer.return_value.request.assert_not_called()
            self.assertEqual(notification_state.collect_notification_health(saved)[0], "available")
            configs = notifications.notification_configs_from_state(saved.to_dict())
            self.assertEqual(configs[0].type, "web-panel")
            event = notifications.Notification("test", "sync", "warning", "fixture")
            self.assertTrue(notifications.NotificationSender(configs).send(event))
            download.assert_called_once_with("192.168.1.42")
            self.assertEqual(self.request.call_count, 2)
            for call in self.request.call_args_list:
                self.assertEqual(call.args[0].get_header("Authorization"), "Bearer " + TOKEN)
                self.assertEqual(call.args[0].full_url, target.partition("#")[0])
                self.assertEqual(call.kwargs["panel_tls"].verify_mode, ssl.CERT_REQUIRED)

    def test_automatic_enrollment_skips_working_tls_and_rejects_wrong_hostname(self):
        from lib import notification_trust as trust

        target = TARGET.replace("panel.example", "[fd12::1]")
        config = self.config("--notify", "webhook", target, "--notification-level", "warning")
        mismatch = ssl.SSLCertVerificationError(1, "wrong hostname")
        mismatch.verify_code = 62
        with patch.object(trust, "_lan_pin_path", return_value=(self.home / "pin", os.geteuid())), \
                patch.object(trust, "resource_lock", return_value=nullcontext()), \
                patch.object(trust, "_download") as download, \
                patch.object(trust.http.client, "HTTPSConnection") as peer:
            self.assertEqual(remote_setup.run_cachyos_setup(config), 0)
            request = self.request.call_args.args[0]
            self.assertEqual(request.get_method(), "HEAD")
            self.assertEqual(request.header_items(), [])
            peer.return_value.connect.side_effect = mismatch
            self.assertEqual(remote_setup.run_cachyos_setup(config), 0)
            self.assertIn("Warning", notification_state.collect_notification_health(config)[1])
            self.request.assert_called_once()
            download.assert_not_called()

    def test_panel_detection_respects_explicit_policy_and_exact_link_shape(self):
        target = TARGET.replace("panel.example", "192.168.1.42")
        for link, kind in ((target, "web-panel"), (TARGET, "web-panel"),
                           (target.replace("#", "?secret=yes#"), "webhook"),
                           (target.replace("notifications", "notifications/"), "webhook"),
                           (target.partition("#")[0], "webhook")):
            config, = notifications.parse_notification_args([["webhook", link]])
            self.assertEqual(config.type, kind)
            self.assertEqual(config.auto_enroll, link == target)
        for policy in ({"strict_https": True}, {"strict_https": False}, {"ca_file": "/fixture/ca.pem"}):
            config, = notifications.parse_notification_args([["webhook", target]], **policy)
            self.assertFalse(config.auto_enroll)
        args = self.parser.parse_args(["refresh", "--notify", "web-panel", "-"])
        with patch("sys.stdin.isatty", return_value=True), patch("getpass.getpass", return_value=target):
            _, merged = refresh._merge_overrides(
                refresh._replay_arguments(self.config("--notify", "webhook", target)), args.setup_overrides,
            )
        self.assertEqual(merged.notify_specs, [["webhook", target]])
        explicit = self.config("--notify", "web-panel", target, "--notify", "webhook", target)
        self.assertEqual(len(notifications.parse_notification_args(explicit.notify_specs)), 1)
        with self.assertRaisesRegex(ValueError, "panel link"):
            self.config("--notify", "web-panel", "https://other.example/hook")
        self.request.assert_not_called()

    def test_legacy_failed_receipt_keeps_generic_guidance(self):
        config = self.webhook_config()
        remote_setup.run_cachyos_setup(config)
        evidence = self.record.with_name("last-notification.json")
        legacy = json.loads(evidence.read_text())
        legacy.pop("failure_categories")
        legacy.update(schema_version=1, delivery="failed")
        evidence.write_text(json.dumps(legacy))

        state, reason = notification_state.collect_notification_health(config)
        self.assertEqual(state, "failed")
        self.assertIn("Check receiver connectivity", reason)

    def test_dry_run_and_no_targets_send_nothing(self):
        self.assertEqual(remote_setup.run_cachyos_setup(self.webhook_config("--dry-run")), 0)
        self.assertFalse(self.record.exists())
        self.assertFalse(self.record.with_name("last-notification.json").exists())
        self.step.assert_not_called()
        self.assertEqual(remote_setup.run_cachyos_setup(self.config()), 0)
        self.request.assert_not_called()
        self.assertFalse(is_dry_run())

    def test_receipt_writer_failure_preserves_setup_result_and_hides_exception(self):
        for setup_fails in (False, True):
            with self.subTest(setup_fails=setup_fails):
                error = ValueError("original setup failure")
                self.step.side_effect = error if setup_fails else None
                with patch.object(notification_state, "record_notification_result",
                                  side_effect=RuntimeError("secret receipt error " + TARGET)), \
                        patch("sys.stderr", new_callable=io.StringIO) as output:
                    if setup_fails:
                        with self.assertRaises(ValueError) as caught:
                            remote_setup.run_cachyos_setup(self.webhook_config())
                        self.assertIs(caught.exception, error)
                    else:
                        self.assertEqual(remote_setup.run_cachyos_setup(self.webhook_config()), 0)
                self.assertIn("Could not record", output.getvalue())
                self.assertNotIn("secret receipt", output.getvalue())
                self.assertNotIn(TOKEN, output.getvalue())

    def test_setup_report_marks_its_notification_pending_until_delivery(self):
        self.doctor.return_value = {"capabilities": [{
            "name": "notifications.webhook", "state": "available", "reason": "Prior setup accepted.",
        }]}
        remote_setup.run_cachyos_setup(self.webhook_config())
        report = json.loads(self.record.with_name("last-report.json").read_text())
        observation = report["observations"][0]
        self.assertEqual(observation["state"], "deferred")
        self.assertIn("pending", observation["reason"])
        self.assertEqual(notification_state.collect_notification_health(self.webhook_config())[0], "available")

    def test_levels_and_identical_targets_use_shared_delivery_policy(self):
        for level, success_calls, failure_calls in (("normal", 1, 1), ("verbose", 1, 1),
                                                  ("warning", 0, 1), ("error", 0, 1), ("off", 0, 0)):
            with self.subTest(level=level):
                config = self.webhook_config("--notify", "webhook", TARGET, "--notification-level", level)
                self.step.side_effect = None
                self.request.reset_mock()
                self.peer.reset_mock()
                self.assertEqual(remote_setup.run_cachyos_setup(config), 0)
                self.assertEqual(self.request.call_count, success_calls)
                self.assertEqual(self.peer.return_value.connect.call_count, int(level in {"warning", "error"}))
                self.peer.return_value.request.assert_not_called()
                evidence = json.loads(self.record.with_name("last-notification.json").read_text())
                self.assertEqual(evidence["target_count"], 1)
                self.assertEqual(evidence["delivery"], "delivered" if success_calls else "suppressed")
                self.request.reset_mock()
                self.step.side_effect = RuntimeError("fixture failure")
                with self.assertRaises(RuntimeError):
                    remote_setup.run_cachyos_setup(config)
                self.assertEqual(self.request.call_count, failure_calls)

    def test_deferred_upstream_update_sends_warning_notification_at_warning_and_normal_levels(self):
        from lib.package_update_errors import classify_pacman_failure, record_deferred_update

        def defer_step(config):
            record_deferred_update(
                config,
                scope="system_packages",
                step="Updating CachyOS system packages (pacman -Syu)",
                failure=classify_pacman_failure(
                    'error: cachyos-extra-v3: signature from "CachyOS <admin@cachyos.org>" is invalid\n', 1,
                ),
            )

        for level, expected_calls in (("normal", 1), ("warning", 1), ("error", 0), ("off", 0)):
            with self.subTest(level=level):
                config = self.webhook_config("--notify", "webhook", TARGET, "--notification-level", level)
                self.step.side_effect = defer_step
                self.request.reset_mock()
                self.peer.reset_mock()
                self.assertEqual(remote_setup.run_cachyos_setup(config), 0)
                self.assertEqual(self.request.call_count, expected_calls)
                self.assertEqual(self.peer.return_value.connect.call_count, int(level == "error"))
                self.peer.return_value.request.assert_not_called()
                evidence = json.loads(self.record.with_name("last-notification.json").read_text())
                self.assertEqual(evidence["delivery"], "delivered" if expected_calls else "suppressed")
                if expected_calls:
                    payload = json.loads(self.request.call_args.args[0].data.decode())
                    self.assertEqual(payload["event"]["status"], "warning")
                    self.assertIn("cachyos-extra-v3", payload["operator"]["details"])

    def test_notification_receipts_do_not_qualify_other_targets_or_later_setups(self):
        config = self.webhook_config()
        self.assertEqual(notification_state.collect_notification_health(config)[0], "deferred")
        remote_setup.run_cachyos_setup(config)
        changed = self.config("--notify", "webhook", "https://other.example/hook")
        self.assertEqual(notification_state.collect_notification_health(changed)[0], "deferred")
        refresh.save_successful_setup(config)
        state, reason = notification_state.collect_notification_health(config)
        self.assertEqual(state, "deferred")
        self.assertIn("predates", reason)
        notification_state.record_notification_result(config, success=False, delivered=False)
        self.assertEqual(notification_state.collect_notification_health(config)[0], "failed")

    def test_quiet_tls_failure_surfaces_in_health_without_posting_or_exposing_target(self):
        config = self.webhook_config("--notification-level", "warning")
        self.peer.return_value.connect.side_effect = ConnectionRefusedError(TARGET)
        self.assertEqual(remote_setup.run_cachyos_setup(config), 0)
        self.request.assert_not_called()
        self.peer.return_value.request.assert_not_called()
        self.peer.return_value.close.assert_called_once()
        evidence = self.record.with_name("last-notification.json").read_text()
        self.assertEqual(json.loads(evidence)["failure_categories"], ["connection"])
        state, reason = notification_state.collect_notification_health(config)
        self.assertEqual(state, "failed")
        for private in (TOKEN, "panel.example"):
            self.assertNotIn(private, reason + evidence)

    def test_warning_only_setup_reports_failed_ca_enrollment_without_posting(self):
        link = TARGET + ".ca-sha256=" + "a" * 64
        config = self.config("--notify", "webhook", link, "--notification-level", "warning")
        with patch.object(notifications, "panel_context", side_effect=notifications.PanelTrustError("fixture")) as enroll:
            self.assertEqual(remote_setup.run_cachyos_setup(config), 0)
            enroll.assert_called_once_with("panel.example", "a" * 64)
        self.request.assert_not_called()
        state, reason = notification_state.collect_notification_health(config)
        self.assertEqual(state, "failed")
        self.assertIn("Panel CA enrollment failed", reason)
        self.assertNotIn(TOKEN, reason)

    def test_invalid_and_unsafe_delivery_receipts_never_claim_success(self):
        config = self.webhook_config()
        remote_setup.run_cachyos_setup(config)
        evidence = self.record.with_name("last-notification.json")
        before = json.loads(evidence.read_text())
        for field, invalid in (("schema_version", True), ("delivery", "secret invalid"),
                               ("recorded_at", "secret invalid"), ("recorded_at", "2000-01-01T00:00:00"),
                               ("target_count", True), ("configuration_digest", "secret invalid"),
                               ("failure_categories", ["secret invalid"]), ("failure_categories", {})):
            evidence.write_text(json.dumps({**before, field: invalid}))
            state, reason = notification_state.collect_notification_health(config)
            self.assertEqual(state, "failed")
            self.assertNotIn("secret", reason)
        evidence.write_text(json.dumps(before))
        evidence.chmod(0o644)
        self.assertEqual(notification_state.collect_notification_health(config)[0], "failed")
        evidence.unlink()
        outside = self.home / "outside.json"
        outside.write_text("preserve")
        evidence.symlink_to(outside)
        with patch("sys.stderr", new_callable=io.StringIO) as output:
            self.assertEqual(remote_setup.run_cachyos_setup(config), 0)
        self.assertIn("Could not record", output.getvalue())
        self.assertEqual(outside.read_text(), "preserve")

    def test_mailbox_mixed_targets_and_invalid_urls_fail_before_any_action(self):
        for options in (("--notify", "mailbox", "ops@example.com"),
                        ("--notify", "webhook", TARGET, "--notify", "mailbox", "ops@example.com"),
                        ("--notify", "webhook", "file:///tmp/secret"),
                        ("--notify", "webhook", "https://user:secret@panel.example/hook")):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.config(*options)
        config = self.config()
        config.notify_specs = [["mailbox", "ops@example.com"]]
        with self.assertRaisesRegex(ValueError, "webhook notifications only"):
            remote_setup.run_cachyos_setup(config)
        self.preflight.assert_not_called()
        self.step.assert_not_called()
        self.request.assert_not_called()

    def test_direct_config_revalidates_targets_levels_and_tls(self):
        for field, value in (("notify_specs", [["webhook"]]), ("notify_specs", [["webhook", "bad"]]),
                             ("notification_level", "bad"), ("notification_strict_https", "yes")):
            config = self.config()
            setattr(config, field, value)
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_cachyos_config(config)

    def test_remote_argument_surface_preserves_webhook_level_and_tls(self):
        config = self.webhook_config("--notification-level", "warning", "--notification-strict-https")
        parser = create_setup_argument_parser("Remote setup test", for_remote=True, allow_steps=True)
        restored = cachyos_config_from_args(parser.parse_args(shlex.split(" ".join(config.to_remote_args()))), for_remote=True)
        self.assertEqual(restored.notify_specs, config.notify_specs)
        self.assertEqual(restored.notification_level, "warning")
        self.assertTrue(restored.notification_strict_https)

    def test_refresh_rotates_pinned_panel_without_retaining_stale_links(self):
        other = "https://other.example/api/v1/notifications#" + TOKEN
        config = self.webhook_config("--notify", "webhook", other, "--notification-ca-file", "/fixture/ca.pem")
        for digit in ("b", "c"):
            link = TARGET.replace(TOKEN, digit * 43).replace("panel.example", "PANEL.example:443")
            link += ".ca-sha256=" + digit * 64
            args = self.parser.parse_args(["refresh", "--notify", "webhook", "-", "--notification-ca-file", ""])
            with patch("sys.stdin.isatty", return_value=True), patch("getpass.getpass", return_value=link):
                _, config = refresh._merge_overrides(refresh._replay_arguments(config), args.setup_overrides)
            self.assertEqual(config.notify_specs, [["webhook", other], ["webhook", link]])
            self.assertIsNone(config.notification_ca_file)
        args = self.parser.parse_args(["refresh", "--notify", "webhook", TARGET])
        with self.assertRaisesRegex(ValueError, "panel CA hash"):
            refresh._merge_overrides(refresh._replay_arguments(config), args.setup_overrides)
        self.request.assert_not_called()

    def test_prompt_resolves_setup_and_patch_before_dispatch_without_printing_links(self):
        for command, arguments in (("setup", ["server_lite", "vm.example", "human"]),
                                   ("patch", ["vm.example", "human"])):
            args = self.parser.parse_args([command, *arguments, "--notify", "webhook", "-",
                                           "--notify", "mailbox", "ops@example.com"])
            with patch("sys.stdin.isatty", return_value=True), patch("getpass.getpass", return_value=TARGET), \
                    patch.object(basaltwater, f"run_{command}_command", return_value=0) as dispatch, \
                    patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(basaltwater._dispatch_command(args, self.parser), 0)
            self.assertEqual(dispatch.call_args.args[0].notify_specs,
                             [["webhook", TARGET], ["mailbox", "ops@example.com"]])
            self.assertNotIn(TOKEN, output.getvalue())

    def test_prompt_refuses_echo_fallback_and_invalid_links_before_setup(self):
        for terminal, result in ((False, TARGET), (True, getpass.GetPassWarning()),
                                 (True, "invalid-" + TOKEN), (True, EOFError())):
            args = self.parser.parse_args(["setup", "agent_cachyos", "localhost", "human", "--notify", "webhook", "-"])
            with patch("sys.stdin.isatty", return_value=terminal), patch("getpass.getpass", side_effect=[result]) as prompt, \
                    patch.object(basaltwater, "run_setup_command") as setup, patch("sys.stderr", new_callable=io.StringIO) as errors:
                self.assertEqual(basaltwater._dispatch_command(args, self.parser), 1)
                setup.assert_not_called()
                self.assertEqual(prompt.called, terminal)
                self.assertNotIn(TOKEN, errors.getvalue())

    def test_private_handoff_rejects_foreign_command_and_closes_descriptor(self):
        with tempfile.TemporaryFile() as stream:
            stream.write(json.dumps(["setup", "server_lite", "localhost", TOKEN]).encode())
            stream.seek(0)
            fd = os.dup(stream.fileno())
            with patch.object(sys, "argv", ["basaltwater.py", "--cachyos-refresh-fd", str(fd)]), \
                    patch("sys.stderr", new_callable=io.StringIO) as error:
                self.assertEqual(basaltwater.main(), 1)
            self.assertNotIn(TOKEN, error.getvalue())
            with self.assertRaises(OSError):
                os.fstat(fd)

    def test_refresh_merges_targets_and_keeps_secrets_only_in_record_and_execution(self):
        refresh.save_successful_setup(self.webhook_config("--node", "--notification-strict-https"))
        before = self.record.read_bytes()
        other = "https://other.example/private_path?secret=private_query"
        received = []

        def restart(_executable, argv):
            self.assertEqual(argv[2], "--cachyos-refresh-fd")
            self.assertNotIn(TOKEN, str(argv))
            self.assertNotIn("private_query", str(argv))
            fd = int(argv[3])
            self.assertTrue(os.get_inheritable(fd))
            self.assertEqual(stat.S_IMODE(os.fstat(fd).st_mode), 0o600)
            with patch.object(sys, "argv", [argv[1], argv[2], str(os.dup(fd))]), \
                    patch.object(basaltwater, "run_setup_command", return_value=0) as setup, \
                    patch.object(basaltwater, "track_command", side_effect=lambda args, action: action()):
                self.assertEqual(basaltwater.main(), 0)
                received.append(cachyos_config_from_args(setup.call_args.args[0]))

        self.execute.side_effect = restart
        for dry_run in (True, False):
            args = self.parser.parse_args(["refresh", "--notify", "webhook", TARGET,
                "--notify", "webhook", other, "--notification-level", "error",
                "--no-notification-strict-https", *(["--dry-run"] if dry_run else [])])
            with patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(refresh.run_refresh_command(args), 0)
            visible = output.getvalue()
            for secret in (TOKEN, "private_path", "private_query", "/api/v1/notifications"):
                self.assertNotIn(secret, visible)
            self.assertIn("REPLACE_WITH_WEBHOOK_URL", visible)
            self.assertEqual(self.record.read_bytes(), before)
            if dry_run:
                self.execute.assert_not_called()
                self.upgrade.assert_not_called()
            else:
                merged, = received
                self.assertEqual(merged.notify_specs, [["webhook", TARGET], ["webhook", other]])
                self.assertEqual(merged.notification_level, "error")
                self.assertFalse(merged.notification_strict_https)
                self.assertTrue(merged.install_node)
                refresh.save_successful_setup(merged)
                self.assertEqual(refresh.load_saved_setup()[1].notify_specs, merged.notify_specs)
        self.request.assert_not_called()

    def test_refresh_rejects_mailbox_before_upgrade_or_replacing_selection(self):
        refresh.save_successful_setup(self.config("--node"))
        before = self.record.read_bytes()
        args = self.parser.parse_args(["refresh", "--notify", "mailbox", "ops@example.com"])
        self.assertEqual(refresh.run_refresh_command(args), 1)
        self.upgrade.assert_not_called()
        self.execute.assert_not_called()
        self.assertEqual(self.record.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
