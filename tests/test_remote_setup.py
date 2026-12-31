"""Tests for remote_setup.py argument-file handling."""

from __future__ import annotations

import io
import json
import os
import ssl
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import MagicMock, mock_open, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import remote_setup
from lib.config import SetupConfig
from lib.machine_state import get_machine_type
from lib.operation_state import OperationStateError, OperationStateStore
from lib.admin_status import JOB_ID_ENV
from lib.remote_utils import set_dry_run


def setUpModule():
    # These remote Debian fixtures must not inherit the workstation's distro.
    distro = patch("lib.cachyos.is_cachyos", return_value=False)
    distro.start()
    unittest.addModuleCleanup(distro.stop)


class TestRemoteSetupArgsFile(unittest.TestCase):
    def tearDown(self):
        if remote_setup._active_setup_operation is not None:
            remote_setup._active_setup_operation[0].close()
        remote_setup._active_setup_operation = None

    def test_refresh_job_identity_is_replaced_on_recovery_and_retained_through_failure(self):
        config = SetupConfig(host="localhost", username="root", system_type="server_lite")
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(remote_setup, "SETUP_OPERATION_FILE", os.path.join(directory, "operation.json")), \
                patch.object(remote_setup, "record_setup_activity"):
            with patch.dict(os.environ, {JOB_ID_ENV: "a" * 32}):
                remote_setup._begin_setup_operation(config)
            remote_setup._record_setup_failure(RuntimeError("private details"))
            first = remote_setup._active_setup_operation[1]
            self.assertEqual(first.context["setup_stage"], "pre_steps")
            remote_setup._active_setup_operation[0].close()
            remote_setup._active_setup_operation = None
            with patch.dict(os.environ, {JOB_ID_ENV: "b" * 32}):
                remote_setup._begin_setup_operation(config)
            remote_setup._transition_setup_operation("applying", {"step_index": 1, "step_count": 3})
            remote_setup._record_setup_failure(PermissionError("private details"))
            second = remote_setup._active_setup_operation[1]
            self.assertEqual(second.operation_id, first.operation_id)
            self.assertEqual(second.context["maintenance_job_id"], "b" * 32)
            self.assertEqual(second.context["setup_stage"], "steps")
            self.assertEqual(second.context["error_type"], "PermissionError")

    def test_failed_main_releases_ownership_and_allows_matching_retry_in_process(self):
        config = SetupConfig(host="localhost", username="root", system_type="server_lite")
        with tempfile.TemporaryDirectory() as directory, patch.object(
            remote_setup, "SETUP_OPERATION_FILE", os.path.join(directory, "operation.json"),
        ), patch.object(remote_setup, "record_setup_activity"), patch.object(
            remote_setup, "_remove_secret_payloads",
        ):
            def failure():
                remote_setup._begin_setup_operation(config)
                raise RuntimeError("original step failure")

            with patch.object(remote_setup, "_run_main", side_effect=failure):
                with self.assertRaisesRegex(RuntimeError, "original step failure"):
                    remote_setup.main()
            self.assertIsNone(remote_setup._active_setup_operation)

            def recovery():
                remote_setup._begin_setup_operation(config)
                remote_setup._complete_setup_operation()
                return 0

            with patch.object(remote_setup, "_run_main", side_effect=recovery):
                self.assertEqual(remote_setup.main(), 0)

    def test_failure_annotation_error_preserves_original_exception_and_marker(self):
        config = SetupConfig(host="localhost", username="root", system_type="server_lite")
        original = OperationStateStore.transition

        def transition(store, operation_id, phase, **kwargs):
            if phase == "recovery":
                raise OSError("marker storage failed")
            return original(store, operation_id, phase, **kwargs)

        with tempfile.TemporaryDirectory() as directory:
            marker = os.path.join(directory, "operation.json")

            def failure():
                remote_setup._begin_setup_operation(config)
                raise RuntimeError("original step failure")

            with patch.object(remote_setup, "SETUP_OPERATION_FILE", marker), patch.object(
                remote_setup, "record_setup_activity",
            ), patch.object(remote_setup, "_remove_secret_payloads"), patch.object(
                remote_setup, "_run_main", side_effect=failure,
            ), patch.object(OperationStateStore, "transition", transition):
                with self.assertRaisesRegex(RuntimeError, "original step failure"):
                    remote_setup.main()
            self.assertIsNone(remote_setup._active_setup_operation)
            store = OperationStateStore(marker)
            record = store.load()
            self.assertEqual(record.status, "in_progress")
            store.transition(record.operation_id, "recovery", status="recovery_required")
            store.close()

    def test_failed_completion_cannot_record_successful_security_activity(self):
        config = SetupConfig(host="localhost", username="root", system_type="server_lite")
        with tempfile.TemporaryDirectory() as directory, patch.object(
            remote_setup, "SETUP_OPERATION_FILE", os.path.join(directory, "operation.json"),
        ), patch.object(remote_setup, "record_setup_activity") as audit:
            remote_setup._begin_setup_operation(config)
            with patch.object(OperationStateStore, "complete", side_effect=OSError("completion failed")):
                with self.assertRaises(OSError):
                    remote_setup._complete_setup_operation()
            self.assertEqual([call.args[1] for call in audit.call_args_list], ["in_progress"])

    def test_changed_recovery_marker_is_rejected_and_failed_begin_releases_lock(self):
        config = SetupConfig(host="localhost", username="root", system_type="server_lite")
        with tempfile.TemporaryDirectory() as directory, patch.object(
            remote_setup, "SETUP_OPERATION_FILE", os.path.join(directory, "operation.json"),
        ), patch.object(remote_setup, "record_setup_activity"):
            store = OperationStateStore(remote_setup.SETUP_OPERATION_FILE)
            started = store.begin("target_setup", config.system_type, "applying", context={
                "system_type": config.system_type, "username": config.username, "machine_type": config.machine_type,
            })
            store.transition(started.operation_id, "recovery", status="recovery_required")
            store.close()
            original = OperationStateStore.transition

            def raced_transition(owner, operation_id, phase, **kwargs):
                competing = OperationStateStore(owner.path)
                original(competing, operation_id, "applying")
                competing.close()  # Simulate a competing recovery that died.
                return original(owner, operation_id, phase, **kwargs)

            with patch.object(OperationStateStore, "transition", raced_transition):
                with self.assertRaisesRegex(OperationStateError, "changed before recovery"):
                    remote_setup._begin_setup_operation(config)
            self.assertIsNone(remote_setup._active_setup_operation)
            # The rejected begin must not hold ownership via its traceback.
            store.transition(started.operation_id, "recovery", status="recovery_required")
            store.close()

    def test_main_prints_run_notes_after_success(self):
        def fake_run() -> int:
            print("  ⚠ optional browser check was skipped")
            return 0

        with patch.object(remote_setup, "_run_main", side_effect=fake_run), patch.object(
            remote_setup, "_remove_secret_payloads"
        ), patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(remote_setup.main(), 0)

        self.assertIn("Run notes:", output.getvalue())
        self.assertIn("optional browser check was skipped", output.getvalue())

    @patch("remote_setup.send_setup_notification", side_effect=ValueError("private delivery details"))
    def test_setup_notification_delivery_failure_is_visible(self, _send):
        output = io.StringIO()
        with redirect_stdout(output), patch("sys.stderr", new_callable=io.StringIO) as error_output:
            delivered = remote_setup._send_setup_notification(
                notify_specs=[["webhook", "https://panel.example/hook"]],
                system_type="server_lite",
                host="agent-vm",
                success=True,
            )

        self.assertFalse(delivered)
        self.assertIn("delivery was incomplete", error_output.getvalue())
        self.assertNotIn("private delivery details", error_output.getvalue())

    @patch("lib.notifications._open_webhook_request", side_effect=urllib.error.URLError(
        ssl.SSLCertVerificationError(1, "private TLS details"),
    ))
    def test_setup_reports_webhook_certificate_failure_without_receiver_details(self, request):
        webhook = "https://receiver.example/private-path#" + "a" * 32
        with patch("sys.stderr", new_callable=io.StringIO) as output:
            delivered = remote_setup._send_setup_notification(
                notify_specs=[["webhook", webhook]], system_type="agent_code_vm",
                host="agent-vm", success=True,
            )

        self.assertFalse(delivered)
        rendered = output.getvalue()
        self.assertIn("https://receiver.example", rendered)
        self.assertIn("HTTPS certificate verification failed", rendered)
        self.assertIn("--notification-ca-file", rendered)
        for detail in ("private-path", "a" * 32, "private TLS details"):
            self.assertNotIn(detail, rendered)
        request.assert_called_once()

    def test_setup_reports_per_target_http_and_connection_context_without_secrets(self):
        ha_url = "http://192.168.0.64:8123/api/webhook/secret_ha_id_12345"
        panel_token = "t" * 43
        panel_url = f"https://192.168.0.44/api/v1/notifications#{panel_token}"
        response = MagicMock()
        response.__enter__.return_value.status = 200
        response.__exit__.return_value = False
        http_err = urllib.error.HTTPError(panel_url.partition("#")[0], 401, "secret server msg", None, None)
        with patch("lib.notifications._panel_context_for_target", return_value=None), \
                patch("lib.notifications._open_webhook_request", side_effect=[response, http_err]), \
                patch("sys.stderr", new_callable=io.StringIO) as output:
            delivered = remote_setup._send_setup_notification(
                notify_specs=[["webhook", ha_url], ["webhook", panel_url]],
                system_type="agent_vm",
                host="agent-vm",
                success=True,
            )

        self.assertFalse(delivered)
        rendered = output.getvalue()
        self.assertIn("https://192.168.0.44", rendered)
        self.assertIn("HTTP 401 (Unauthorized)", rendered)
        self.assertNotIn("192.168.0.64", rendered)
        for secret in ("secret_ha_id_12345", panel_token, "secret server msg"):
            self.assertNotIn(secret, rendered)

    def test_setup_prints_self_signed_warning_on_successful_delivery(self):
        from lib.notifications import DeliveryIssue, WebhookFailure

        def fake_send(**kwargs):
            kwargs["delivery_issues"].append(
                DeliveryIssue(
                    target="https://192.168.0.64:8123",
                    category=WebhookFailure.CERTIFICATE_WARNING,
                    summary="self-signed certificate fingerprint changed (was sha256:1111, now sha256:2222)",
                    guidance="Confirm this was an intentional certificate renewal.",
                    warning=True,
                )
            )
            return True

        with patch("remote_setup.send_setup_notification", side_effect=fake_send), \
                patch("sys.stderr", new_callable=io.StringIO) as output:
            delivered = remote_setup._send_setup_notification(
                notify_specs=[["webhook", "https://192.168.0.64:8123/api/webhook/secret"]],
                system_type="agent_vm",
                host="agent-vm",
                success=True,
            )

        self.assertTrue(delivered)
        rendered = output.getvalue()
        self.assertIn("Setup notification warning (https://192.168.0.64:8123)", rendered)
        self.assertIn("fingerprint changed", rendered)
        self.assertNotIn("secret", rendered)

    def test_remembered_state_is_finalized_only_after_steps_succeed(self):
        args = SimpleNamespace(
            deploy_latest=False,
            dry_run=False,
            custom_steps=None,
            system_type="server_lite",
        )
        config = SetupConfig(
            host="localhost",
            username="root",
            system_type="server_lite",
            machine_type="unprivileged",
        )
        save_machine = MagicMock()
        save_config = MagicMock()

        def step(_config):
            self.assertEqual(get_machine_type(), "unprivileged")
            save_machine.assert_not_called()
            save_config.assert_not_called()

        def get_steps(_config):
            self.assertEqual(get_machine_type(), "unprivileged")
            return [("Apply", step)]

        with remote_setup.SetupReport().activate() as report, patch.object(
            report, "include_disk_usage",
        ) as disk_usage, tempfile.TemporaryDirectory() as tmpdir, patch.object(
            remote_setup,
            "SETUP_OPERATION_FILE",
            os.path.join(tmpdir, "setup-operation.json"),
        ), patch.object(
            remote_setup, "create_setup_argument_parser"
        ) as create_parser, patch.object(
            remote_setup, "config_from_remote_args", return_value=config
        ), patch.object(
            remote_setup, "detect_os", return_value="Debian"
        ), patch.object(
            remote_setup, "print_setup_summary"
        ), patch.object(
            remote_setup, "get_steps_for_system_type", side_effect=get_steps
        ), patch.object(
            remote_setup, "save_machine_state", save_machine
        ), patch.object(
            remote_setup, "save_setup_config", save_config
        ), patch.object(
            remote_setup, "record_setup_activity"
        ), patch(
            "lib.machine_state.load_machine_state",
            return_value={
                "machine_type": "hardware",
                "system_type": "server_lite",
                "username": "root",
            },
        ):
            create_parser.return_value.parse_args.return_value = args
            self.assertEqual(remote_setup._run_main(), 0)
            self.assertIsNone(OperationStateStore(remote_setup.SETUP_OPERATION_FILE).load())
            self.assertEqual(get_machine_type(), "hardware")

        save_machine.assert_called_once()
        save_config.assert_called_once()
        disk_usage.assert_called_once_with(config.username)

    def test_main_records_failed_setup_for_next_invocation(self):
        config = SetupConfig(
            host="localhost",
            username="root",
            system_type="server_lite",
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            marker_path = os.path.join(tmpdir, "setup-operation.json")

            def fail_after_begin():
                remote_setup._begin_setup_operation(config)
                remote_setup._transition_setup_operation(
                    "applying",
                    {"step": "Firewall", "step_index": 2, "step_count": 4},
                )
                raise RuntimeError("failed")

            with patch.object(remote_setup, "SETUP_OPERATION_FILE", marker_path), patch.object(
                remote_setup, "record_setup_activity"
            ), patch.object(
                remote_setup, "_run_main", side_effect=fail_after_begin
            ), patch.object(remote_setup, "_remove_secret_payloads"):
                with self.assertRaisesRegex(RuntimeError, "failed"):
                    remote_setup.main()

            record = OperationStateStore(marker_path).load()
            self.assertIsNotNone(record)
            self.assertEqual(record.status, "recovery_required")
            self.assertEqual(record.context["step"], "Firewall")
            self.assertEqual(record.context["error_type"], "RuntimeError")

    def test_matching_failed_setup_is_resumed_for_idempotent_rerun(self):
        config = SetupConfig(
            host="localhost",
            username="agent",
            system_type="agent_code_vm",
            machine_type="vm",
        )
        with tempfile.TemporaryDirectory() as tmpdir, patch.object(
            remote_setup,
            "SETUP_OPERATION_FILE",
            os.path.join(tmpdir, "setup-operation.json"),
        ), patch.object(
            remote_setup, "record_setup_activity"
        ):
            store = OperationStateStore(remote_setup.SETUP_OPERATION_FILE)
            started = store.begin(
                "target_setup",
                "agent_code_vm",
                "applying",
                context={
                    "machine_type": "vm",
                    "system_type": "agent_code_vm",
                    "username": "agent",
                    "step": "Installing agent browser automation",
                },
            )
            failed = store.transition(
                started.operation_id,
                "recovery",
                status="recovery_required",
                context={
                    **started.context,
                    "step": "Installing agent browser automation",
                    "error_type": "CommandExecutionError",
                },
            )

            store.close()  # The previous invocation has exited.
            remote_setup._begin_setup_operation(config)

            resumed = store.load()
            self.assertIsNotNone(resumed)
            self.assertEqual(resumed.operation_id, failed.operation_id)
            self.assertEqual(resumed.status, "in_progress")
            self.assertEqual(resumed.phase, "applying")
            self.assertEqual(resumed.context["recovery_attempt"], 1)
            self.assertEqual(
                resumed.context["recovered_from"],
                {
                    "error_type": "CommandExecutionError",
                    "phase": "recovery",
                    "step": "Installing agent browser automation",
                },
            )

    def test_successful_setup_recovery_is_reported_as_warning(self):
        config = SetupConfig(
            host="localhost",
            username="agent",
            system_type="agent_code_vm",
            machine_type="vm",
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            marker_path = os.path.join(tmpdir, "setup-operation.json")
            with patch.object(remote_setup, "SETUP_OPERATION_FILE", marker_path), patch.object(
                remote_setup, "record_setup_activity"
            ):
                store = OperationStateStore(marker_path)
                started = store.begin(
                    "target_setup",
                    "agent_code_vm",
                    "applying",
                    context={
                        "machine_type": "vm",
                        "system_type": "agent_code_vm",
                        "username": "agent",
                    },
                )
                store.transition(
                    started.operation_id,
                    "recovery",
                    status="recovery_required",
                    context={
                        **started.context,
                        "step": "Installing T3 Code web interface",
                        "error_type": "RuntimeError",
                    },
                )
                store.close()  # The previous invocation has exited.

                def recover() -> int:
                    remote_setup._begin_setup_operation(config)
                    remote_setup._complete_setup_operation()
                    return 0

                with patch.object(remote_setup, "_run_main", side_effect=recover), patch.object(
                    remote_setup, "_remove_secret_payloads"
                ), patch("sys.stdout", new_callable=io.StringIO) as output:
                    self.assertEqual(remote_setup.main(), 0)

        rendered = output.getvalue()
        self.assertIn("Warnings (1):", rendered)
        self.assertIn("Resuming interrupted setup operation", rendered)
        self.assertNotIn("Errors (1):", rendered)

    def test_failed_setup_for_different_identity_remains_blocked(self):
        config = SetupConfig(
            host="localhost",
            username="other-user",
            system_type="agent_code_vm",
            machine_type="vm",
        )
        with tempfile.TemporaryDirectory() as tmpdir, patch.object(
            remote_setup,
            "SETUP_OPERATION_FILE",
            os.path.join(tmpdir, "setup-operation.json"),
        ):
            store = OperationStateStore(remote_setup.SETUP_OPERATION_FILE)
            started = store.begin(
                "target_setup",
                "agent_code_vm",
                "applying",
                context={
                    "machine_type": "vm",
                    "system_type": "agent_code_vm",
                    "username": "agent",
                },
            )
            store.transition(
                started.operation_id,
                "recovery",
                status="recovery_required",
            )

            store.close()  # The previous invocation has exited.
            with self.assertRaisesRegex(OperationStateError, started.operation_id):
                remote_setup._begin_setup_operation(config)

    def test_in_progress_setup_remains_blocked(self):
        config = SetupConfig(
            host="localhost",
            username="agent",
            system_type="agent_code_vm",
            machine_type="vm",
        )
        with tempfile.TemporaryDirectory() as tmpdir, patch.object(
            remote_setup,
            "SETUP_OPERATION_FILE",
            os.path.join(tmpdir, "setup-operation.json"),
        ):
            store = OperationStateStore(remote_setup.SETUP_OPERATION_FILE)
            started = store.begin(
                "target_setup",
                "agent_code_vm",
                "applying",
                context={
                    "machine_type": "vm",
                    "system_type": "agent_code_vm",
                    "username": "agent",
                },
            )

            store.close()  # The previous invocation has exited.
            with self.assertRaisesRegex(OperationStateError, started.operation_id):
                remote_setup._begin_setup_operation(config)

    def test_dry_run_prints_plan_without_invoking_setup_steps(self):
        self.addCleanup(lambda: set_dry_run(False))
        args = SimpleNamespace(
            deploy_latest=False,
            dry_run=True,
            custom_steps=None,
            system_type="server_lite",
        )
        config = SetupConfig(
            host="localhost",
            username="root",
            system_type="server_lite",
            dry_run=True,
        )
        step = MagicMock()

        with patch.object(
            remote_setup, "create_setup_argument_parser"
        ) as create_parser, patch.object(
            remote_setup, "config_from_remote_args", return_value=config
        ), patch.object(
            remote_setup, "detect_os", return_value="Debian"
        ), patch.object(
            remote_setup, "print_setup_summary"
        ), patch.object(
            remote_setup,
            "get_steps_for_system_type",
            return_value=[("Mutating step", step)],
        ):
            create_parser.return_value.parse_args.return_value = args
            self.assertEqual(remote_setup._run_main(), 0)

        step.assert_not_called()

    def test_backup_only_setup_handles_missing_sync_specs(self):
        args = SimpleNamespace(
            deploy_latest=False,
            dry_run=False,
            custom_steps=None,
            system_type="server_lite",
        )
        config = SetupConfig(
            host="localhost",
            username="root",
            system_type="server_lite",
            backup_specs=[["/srv/projects", "/srv/backups/projects", "daily"]],
        )

        with patch.object(
            remote_setup, "create_setup_argument_parser"
        ) as create_parser, patch.object(
            remote_setup, "config_from_remote_args", return_value=config
        ), patch.object(
            remote_setup, "print_setup_summary"
        ), patch.object(
            remote_setup, "detect_os", return_value="Debian"
        ), patch.object(
            remote_setup, "save_machine_state"
        ), patch.object(
            remote_setup, "save_setup_config"
        ), patch.object(
            remote_setup, "_begin_setup_operation"
        ), patch.object(
            remote_setup, "_transition_setup_operation"
        ), patch.object(
            remote_setup, "_complete_setup_operation"
        ), patch.object(
            remote_setup, "get_steps_for_system_type", return_value=[]
        ), patch(
            "sync.sync_steps.install_rsync"
        ) as install_rsync, patch(
            "sync.storage_ops_steps.create_storage_ops_service"
        ) as create_service, patch(
            "sync.storage_ops_steps.schedule_storage_ops_update"
        ) as schedule_update:
            create_parser.return_value.parse_args.return_value = args
            self.assertEqual(remote_setup._run_main(), 0)

        install_rsync.assert_called_once_with(config)
        create_service.assert_called_once_with(config)
        schedule_update.assert_called_once_with()

    def test_custom_steps_cannot_change_sudo_policy(self):
        for option in ("--no-sudo", "--sudo"):
            with self.subTest(option=option), redirect_stdout(io.StringIO()) as output, \
                    patch("lib.cachyos.is_cachyos", return_value=False):
                self.assertEqual(remote_setup._run_setup_args([
                    "--steps", "setup_user", "--username", "agent", "--machine", "vm", option,
                ]), 1)
                self.assertIn("require a full VM setup", output.getvalue())

    def test_fresh_controller_cannot_silently_lift_target_restrictions(self):
        with (tempfile.TemporaryDirectory() as directory,
              patch.object(remote_setup, "SETUP_CONFIG_FILE", os.path.join(directory, "setup.json")),
              patch("common.privilege_broker_steps.POLKIT_PATH", os.path.join(directory, "rule")),
              patch.object(remote_setup, "enable_detected_build_runtimes"),
              patch.object(remote_setup, "detect_os", return_value="Debian"),
              patch.object(remote_setup, "get_steps_for_system_type", side_effect=RuntimeError("plan built")),
              redirect_stdout(io.StringIO())):
            for saved, expected in (({"brokered_agent": True}, True), ({"privilege_broker_port": 9444}, True),
                                    ({"no_sudo": True}, True), ({"no_sudo": None, "privilege_broker_port": 9444}, None),
                                    ({"username": "other", "no_sudo": True}, None)):
                with self.subTest(saved=saved):
                    with open(remote_setup.SETUP_CONFIG_FILE, "w", encoding="utf-8") as file:
                        json.dump({"system_type": "agent_vm", "username": "agent", **saved}, file)
                    for override in (None, False):
                        config = SetupConfig(host="localhost", username="agent", system_type="agent_vm",
                                             machine_type="vm", no_sudo=override)
                        args = SimpleNamespace(dry_run=False, account_policy_request="a" * 32)
                        with redirect_stdout(io.StringIO()) as output, self.assertRaisesRegex(RuntimeError, "plan built"):
                            remote_setup._run_configured_setup_locked(config, args)
                        self.assertIs(config.no_sudo, expected if override is None else False)
                        self.assertEqual("BASALTWATER_NO_SUDO=" + args.account_policy_request in output.getvalue(),
                                         config.no_sudo is True)

    def test_pairing_auth_is_preflighted_before_any_setup_step(self):
        from common import t3code_steps

        config = SetupConfig(host="localhost", username="agent", system_type="agent_vm",
                             machine_type="vm", t3code_ready=True, install_codex=True,
                             device_pairing_providers=["t3code"])
        args = SimpleNamespace(dry_run=False)
        package_step = MagicMock()
        self.assertIn("t3code", config.device_pairing_providers)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(remote_setup, "SETUP_CONFIG_FILE", os.path.join(directory, "setup.json")), \
                patch("common.privilege_broker_steps.POLKIT_PATH", os.path.join(directory, "rule")), \
                patch("common.privilege_broker_steps.preflight_vm_operator"), \
                patch.object(t3code_steps, "DEVICE_PAIRING_AUTH_FILE", os.path.join(directory, "saved")), \
                patch.object(t3code_steps, "DEVICE_PAIRING_PAYLOAD_FILE", os.path.join(directory, "uploaded")), \
                patch.object(remote_setup, "detect_os", return_value="Debian"), \
                patch.object(remote_setup, "get_steps_for_system_type", return_value=[
                    ("Packages", package_step), ("T3 Code", t3code_steps.install_t3code_web),
                ]), \
                patch.object(remote_setup, "_begin_setup_operation") as begin, \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(remote_setup._run_configured_setup_locked(config, args), 1)
            self.assertIn("--device-pairing-auth-file on first setup", output.getvalue())
            with open(t3code_steps.DEVICE_PAIRING_AUTH_FILE, "w", encoding="utf-8") as saved:
                saved.write("agent:$6$fixture\n")
            with open(t3code_steps.DEVICE_PAIRING_PAYLOAD_FILE, "w", encoding="utf-8") as uploaded:
                uploaded.write("invalid\n")
            self.assertEqual(remote_setup._run_configured_setup_locked(config, args), 1)
            self.assertIn("invalid record", output.getvalue())
            os.unlink(t3code_steps.DEVICE_PAIRING_PAYLOAD_FILE)
            args.dry_run = True
            self.assertEqual(remote_setup._run_configured_setup_locked(config, args), 0)
            os.replace(t3code_steps.DEVICE_PAIRING_AUTH_FILE, t3code_steps.DEVICE_PAIRING_PAYLOAD_FILE)
            self.assertEqual(remote_setup._run_configured_setup_locked(config, args), 0)
        begin.assert_not_called()
        package_step.assert_not_called()

    def test_post_profile_failure_records_named_step_and_sends_failure(self):
        args = SimpleNamespace(
            deploy_latest=False, dry_run=False, custom_steps=None,
            system_type="server_lite",
        )
        config = SetupConfig(
            host="localhost", username="root", system_type="server_lite",
            backup_specs=[["/srv/projects", "/srv/backups/projects", "daily"]],
            notify_specs=[["webhook", "https://example.test/hook"]],
        )
        with tempfile.TemporaryDirectory() as directory:
            marker = os.path.join(directory, "setup-operation.json")
            with patch.object(remote_setup, "SETUP_OPERATION_FILE", marker), \
                 patch.object(remote_setup, "create_setup_argument_parser") as parser, \
                 patch.object(remote_setup, "config_from_remote_args", return_value=config), \
                 patch.object(remote_setup, "detect_os", return_value="Debian"), \
                 patch.object(remote_setup, "print_setup_summary"), \
                 patch.object(remote_setup, "get_steps_for_system_type", return_value=[]), \
                 patch.object(remote_setup, "record_setup_activity"), \
                 patch.object(remote_setup, "send_setup_notification", return_value=True) as notify, \
                 patch.object(remote_setup, "save_machine_state") as save_machine, \
                 patch.object(remote_setup, "_remove_secret_payloads"), \
                 patch("sync.sync_steps.install_rsync", side_effect=RuntimeError("apt failed: private fixture")):
                parser.return_value.parse_args.return_value = args
                with self.assertRaisesRegex(RuntimeError, "apt failed"):
                    remote_setup.main()
            record = OperationStateStore(marker).load()
            self.assertIsNotNone(record)
            self.assertEqual(record.status, "recovery_required")
            self.assertEqual(record.context["step"], "Configuring storage operations service")
            save_machine.assert_not_called()
            self.assertTrue(notify.call_args.kwargs["success"] is False)
            self.assertNotIn("private fixture", str(notify.call_args))
            self.assertRegex(notify.call_args.kwargs["errors"][0], r"Step 1 of \d+ failed \(RuntimeError\)")

    def test_resolve_cli_args_loads_and_removes_args_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            args_path = os.path.join(tmpdir, "args.json")
            with open(args_path, "w", encoding="utf-8") as file_obj:
                file_obj.write('["--system-type", "server_lite", "--credential", "mediauser", "supersecret"]\n')

            resolved = remote_setup._resolve_cli_args(["--args-file", args_path, "--dry-run"])

            self.assertEqual(
                resolved,
                ["--system-type", "server_lite", "--credential", "mediauser", "supersecret", "--dry-run"],
            )
            self.assertFalse(os.path.exists(args_path))

    def test_remote_config_resolves_auto_machine_type(self):
        args = SimpleNamespace(custom_steps=None, system_type='server_lite')
        config = SetupConfig(
            host='localhost',
            username='root',
            system_type='server_lite',
            machine_type='auto',
        )
        with patch.object(remote_setup.SetupConfig, 'from_args', return_value=config), \
             patch.object(remote_setup, 'resolve_machine_type', return_value='unprivileged') as resolve:
            resolved = remote_setup.config_from_remote_args(args)

        self.assertIs(resolved, config)
        self.assertEqual(config.machine_type, 'unprivileged')
        resolve.assert_called_once_with('auto')

    def test_remote_config_validates_samba_share_paths(self):
        args = SimpleNamespace(custom_steps=None, system_type='server_lite')
        config = SetupConfig(
            host='localhost',
            username='root',
            system_type='server_lite',
            samba_shares=[['read', 'docs', '/srv/docs,/srv/media', 'shareuser:secret']],
        )
        with patch.object(remote_setup.SetupConfig, 'from_args', return_value=config), \
             patch.object(remote_setup, 'resolve_machine_type', return_value='hardware'):
            with self.assertRaisesRegex(ValueError, 'exactly one path'):
                remote_setup.config_from_remote_args(args)

    def test_load_args_file_rejects_non_list_payload(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            args_path = os.path.join(tmpdir, "args.json")
            with open(args_path, "w", encoding="utf-8") as file_obj:
                file_obj.write('{"bad": "payload"}\n')

            with self.assertRaisesRegex(ValueError, "JSON list"):
                remote_setup._load_args_file(args_path)


class TestRepositorySourcePath(unittest.TestCase):
    def test_default_mode_uses_uploaded_repository_without_remote_clone(self):
        from lib.deploy_utils import repository_stage_name

        git_url = "git@github.com:owner/private-repo.git"
        repo_path = f"/opt/basaltwater/deployments/{repository_stage_name(git_url)}"

        def exists(path: str) -> bool:
            return path == repo_path

        with patch.object(remote_setup.os.path, "exists", side_effect=exists):
            result = remote_setup.get_repository_source_path(git_url, "default")

        self.assertEqual(result, (repo_path, ""))

    def test_full_mode_uses_uploaded_repository_commit(self):
        from lib.deploy_utils import repository_stage_name

        git_url = "https://github.com/owner/app.git"
        repo_path = f"/opt/basaltwater/deployments/{repository_stage_name(git_url)}"
        commit_path = f"{repo_path}.commit"

        def exists(path: str) -> bool:
            return path in {repo_path, commit_path}

        with patch.object(remote_setup.os.path, "exists", side_effect=exists), \
             patch("builtins.open", mock_open(read_data="abc123\n")):
            result = remote_setup.get_repository_source_path(git_url, "full")

        self.assertEqual(result, (repo_path, "abc123"))

    def test_missing_uploaded_repository_aborts_without_clone(self):
        with patch.object(remote_setup.os.path, "exists", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "Uploaded repository files not found"):
                remote_setup.get_repository_source_path(
                    "https://github.com/owner/app.git",
                    "default",
                )


class TestBuildRuntimeDetection(unittest.TestCase):
    def test_artifact_mode_never_inspects_source_or_adds_runtime_flags(self):
        for explicit in (False, True):
            with self.subTest(explicit=explicit):
                config = SetupConfig(
                    host="localhost", username="root", system_type="server_lite",
                    artifact_deployments=True,
                    deploy_specs=[["app.example.com", "https://example.com/app.git"]],
                    install_go=explicit, install_node=explicit, install_python=explicit,
                )
                with patch.object(remote_setup, "_find_project_runtime_files") as detect, \
                     patch.object(remote_setup, "load_manifest") as manifest, \
                     patch.dict(os.environ, {"BASALTWATER_GO_VERSION": "existing"}):
                    remote_setup.enable_detected_build_runtimes(config)
                    self.assertEqual(os.environ["BASALTWATER_GO_VERSION"], "existing")
                detect.assert_not_called()
                manifest.assert_not_called()
                self.assertEqual((config.install_go, config.install_node, config.install_python),
                                 (explicit, explicit, explicit))

    def test_finds_runtime_markers_in_monorepo_children(self):
        with tempfile.TemporaryDirectory() as repo_path:
            os.makedirs(os.path.join(repo_path, "frontend"))
            os.makedirs(os.path.join(repo_path, "services", "api"))
            os.makedirs(os.path.join(repo_path, "node_modules", "ignored"))
            for relative_path in (
                "frontend/package.json",
                "services/api/pyproject.toml",
                "node_modules/ignored/go.mod",
            ):
                path = os.path.join(repo_path, relative_path)
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write("{}")

            found = remote_setup._find_project_runtime_files(repo_path)

        self.assertEqual(found["node"], [os.path.join(repo_path, "frontend", "package.json")])
        self.assertEqual(
            found["python"],
            [os.path.join(repo_path, "services", "api", "pyproject.toml")],
        )
        self.assertEqual(found["go"], [])

    def test_enables_go_for_uploaded_go_module(self):
        config = SetupConfig(
            host="localhost",
            username="root",
            system_type="server_lite",
            deploy_specs=[["api.example.com", "https://github.com/example/sampleapi.git"]],
        )
        with patch.dict(os.environ, {}, clear=False), \
             patch.object(remote_setup.os.path, "isfile", return_value=True), \
             patch("builtins.open", mock_open(read_data="module example.com/app\n\ngo 1.25.0\n")):
            remote_setup.enable_detected_build_runtimes(config)
            self.assertEqual(os.environ["BASALTWATER_GO_VERSION"], "1.25.0")

        self.assertTrue(config.install_go)

    def test_does_not_enable_go_without_uploaded_module(self):
        config = SetupConfig(
            host="localhost",
            username="root",
            system_type="server_lite",
            deploy_specs=[["site.example.com", "https://github.com/example/site.git"]],
        )
        with patch.object(remote_setup.os.path, "isfile", return_value=False):
            remote_setup.enable_detected_build_runtimes(config)

        self.assertFalse(config.install_go)

    def test_enables_node_and_python_from_uploaded_source(self):
        config = SetupConfig(
            host="localhost",
            username="root",
            system_type="server_lite",
            deploy_specs=[["app.example.com", "https://github.com/example/polyglot.git"]],
        )

        def isfile(path: str) -> bool:
            return os.path.basename(path) in {"package.json", "pyproject.toml"}

        with patch.object(remote_setup.os.path, "isfile", side_effect=isfile):
            remote_setup.enable_detected_build_runtimes(config)

        self.assertTrue(config.install_node)
        self.assertTrue(config.install_python)


class TestPostSetupArtifactReplay(unittest.TestCase):
    def test_artifact_mode_selects_only_retained_reconciliation_with_or_without_specs(self):
        from plugins.post_setup import build_post_setup_steps

        for specs in (None, [["app.example.com", "https://example.com/app.git"]]):
            with self.subTest(specs=specs):
                config = SetupConfig(
                    host="localhost", username="root", system_type="server_lite",
                    artifact_deployments=True, deploy_specs=specs,
                )
                source = MagicMock(side_effect=AssertionError("uploaded source accessed"))
                with patch("common.build_target_refresh.reconcile_artifact_deployments") as reconcile, \
                     patch("deploy.deploy_steps.deploy_repository") as deploy, \
                     patch("lib.project_manifest.load_manifest") as manifest, \
                     patch("lib.project_manifest.collect_public_udp") as collect_udp, \
                     patch("deploy.network_steps.configure_public_udp") as udp, \
                     patch("lib.nginx_config.create_nginx_sites_for_groups") as nginx:
                    steps = build_post_setup_steps(config, source)
                    self.assertEqual([name for name, _step in steps], ["Reconciling retained target artifacts"])
                    for _name, step in steps:
                        step(config)
                    reconcile.assert_called_once_with(config)
                    for forbidden in (source, deploy, manifest, collect_udp, udp, nginx):
                        forbidden.assert_not_called()

    def test_missing_retained_state_propagates_without_fallback_to_uploaded_source(self):
        from plugins.post_setup import build_post_setup_steps

        config = SetupConfig(
            host="localhost", username="root", system_type="server_lite",
            artifact_deployments=True,
            deploy_specs=[["app.example.com", "https://example.com/app.git"]],
        )
        source = MagicMock()
        with patch("common.build_target_refresh.reconcile_artifact_deployments", side_effect=RuntimeError(
            "run deployment from the controller",
        )), patch("deploy.deploy_steps.deploy_repository") as deploy:
            steps = build_post_setup_steps(config, source)
            with self.assertRaisesRegex(RuntimeError, "controller"):
                for _name, step in steps:
                    step(config)
        source.assert_not_called()
        deploy.assert_not_called()

    def test_serving_options_preserve_cloudflare_steps_around_artifact_replay(self):
        from plugins.post_setup import build_post_setup_steps

        for option in ("enable_cloudflare", "enable_ssl"):
            with self.subTest(option=option):
                config = SetupConfig(
                    host="localhost", username="root", system_type="server_lite",
                    artifact_deployments=True, **{option: True},
                )
                names = [name for name, _step in build_post_setup_steps(config, MagicMock())]
                expected = ["Reconciling retained target artifacts"]
                if option == "enable_cloudflare":
                    expected = ["Preparing Cloudflare tunnel support", *expected,
                                "Verifying Cloudflare tunnel activation"]
                self.assertEqual(names, expected)
                setattr(config, option, "invalid")
                with self.assertRaisesRegex(ValueError, "booleans"):
                    build_post_setup_steps(config, MagicMock())

    def test_artifact_remote_dry_run_reports_reconcile_without_accessing_target_inputs(self):
        self.addCleanup(lambda: set_dry_run(False))
        config = SetupConfig(
            host="localhost", username="root", system_type="server_lite",
            artifact_deployments=True, dry_run=True,
            deploy_specs=[["app.example.com", "https://example.com/app.git"]],
        )
        args = SimpleNamespace(deploy_latest=False, dry_run=True, custom_steps=None, system_type="server_lite")
        with patch.object(remote_setup, "create_setup_argument_parser") as parser, \
             patch.object(remote_setup, "config_from_remote_args", return_value=config), \
             patch.object(remote_setup, "detect_os", return_value="Debian"), \
             patch.object(remote_setup, "print_setup_summary"), \
             patch.object(remote_setup, "get_steps_for_system_type", return_value=[]), \
             patch.object(remote_setup, "_find_project_runtime_files") as detect, \
             patch.object(remote_setup, "get_repository_source_path") as source, \
             patch("common.build_target_refresh.reconcile_artifact_deployments") as reconcile, \
             patch("sys.stdout", new_callable=io.StringIO) as output:
            parser.return_value.parse_args.return_value = args
            self.assertEqual(remote_setup._run_main(), 0)
        self.assertIn("Reconciling retained target artifacts", output.getvalue())
        for forbidden in (detect, source, reconcile):
            forbidden.assert_not_called()

    def test_ordinary_setup_still_deploys_uploaded_source_and_configures_routes(self):
        from plugins.post_setup import build_post_setup_steps

        config = SetupConfig(
            host="localhost", username="root", system_type="server_lite",
            deploy_specs=[["app.example.com", "https://example.com/app.git"]],
        )
        source = MagicMock(return_value=("/uploaded/app", "commit"))
        deployment = {"domain": "app.example.com"}
        with patch("common.build_target_refresh.reconcile_artifact_deployments") as reconcile, \
             patch("deploy.deploy_steps.deploy_repository", return_value=[deployment]) as deploy, \
             patch("lib.project_manifest.load_manifest", return_value=None), \
             patch("deploy.network_steps.configure_public_udp") as udp, \
             patch("lib.nginx_config.create_nginx_sites_for_groups") as nginx:
            for _name, step in build_post_setup_steps(config, source):
                step(config)
        source.assert_called_once_with("https://example.com/app.git", config.deployment_mode, False)
        deploy.assert_called_once_with(
            source_path="/uploaded/app", deploy_spec="app.example.com", git_url="https://example.com/app.git",
            commit_hash="commit", full_deploy=config.full_deploy, keep_source=True,
        )
        nginx.assert_called_once_with({"app.example.com": [deployment]}, enable_https_redirect=True)
        udp.assert_called_once_with([])
        reconcile.assert_not_called()


class TestAgentPayloadCleanup(unittest.TestCase):
    def test_main_removes_agent_payload_after_setup_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            payload_dir = os.path.join(directory, "agent_payload")
            os.makedirs(payload_dir)
            with patch.object(remote_setup, "REMOTE_AGENT_PAYLOAD_DIR", payload_dir), \
                 patch.object(remote_setup, "REMOTE_DEVICE_PAIRING_PAYLOAD_DIR", os.path.join(directory, "pairing")), \
                 patch.object(remote_setup, "REMOTE_WEB_PANEL_PAYLOAD_DIR", os.path.join(directory, "panel")), \
                 patch.object(remote_setup, "_run_main", side_effect=RuntimeError("failed")):
                with self.assertRaisesRegex(RuntimeError, "failed"):
                    remote_setup.main()

            self.assertFalse(os.path.exists(payload_dir))


if __name__ == "__main__":
    unittest.main()
