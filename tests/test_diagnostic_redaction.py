"""Credential fixtures for terminal diagnostics, service logs, and SSH errors."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
import json
import logging
from pathlib import Path
import shlex
import subprocess
import tempfile
import traceback
import unittest
from unittest.mock import patch

import run_tests
from common import common_steps
from common.service_tools.t3code_log_filter import filter_stream, redact_line, sanitize_existing_log
from lib import logging_utils, remote_utils
from lib.agent import auth as agent_auth
from lib.diagnostic_redaction import redact_diagnostic_text


class DiagnosticRedactionTests(unittest.TestCase):
    def test_prefixed_headers_hide_all_values_and_keep_following_lines(self):
        for header in (
            "Cookie: session=fixture-first; other=fixture-second",
            "Set-Cookie: session=fixture-first; other=fixture-second",
            'Proxy-Authorization: Digest username="fixture-user", nonce="fixture-nonce"',
            "Authorization: token fixture-value",
        ):
            with self.subTest(header=header):
                original = f"[trace] {header}\r\nconnection closed\n"
                safe = redact_diagnostic_text(original)
                self.assertEqual(safe, f"[trace] {header.split(':')[0]}: [redacted]\r\nconnection closed\n")
                self.assertEqual(redact_diagnostic_text(safe), safe)
                self.assertNotIn("fixture", redact_line(original.splitlines()[0]))

    def test_event_discards_sensitive_context_before_rendering_values(self):
        logger = logging.getLogger(self.id())
        with self.assertLogs(logger, level="INFO") as logs:
            logging_utils.log_event(
                logger, "provider failed", credentials={"value": "fixture-secret"},
                auth_token=b"fixture-token with spaces", status="retry",
            )
        self.assertIn("auth_token=[redacted] credentials=[redacted] status='retry'", logs.output[0])
        self.assertNotIn("fixture", logs.output[0])

    def test_bare_tokens_and_structured_credentials_are_hidden(self):
        token = "gho_" + "Z" * 36
        original = json.dumps({
            "token": "opaque token with spaces",
            "oauth_token": "quoted \"credential\"",
            "accessToken": "opaque camelCase credential",
            "idToken": "opaque identity",
            "sessionToken": "opaque session",
            "AWS_SECRET_ACCESS_KEY": "opaque cloud fixture",
            "message": f"API failure for {token}",
            "access_token_expired": True,
        })
        safe = redact_diagnostic_text(original)
        self.assertEqual(json.loads(safe), {
            "token": "[redacted]", "oauth_token": "[redacted]",
            "accessToken": "[redacted]",
            "idToken": "[redacted]", "sessionToken": "[redacted]",
            "AWS_SECRET_ACCESS_KEY": "[redacted]",
            "message": "API failure for [redacted]", "access_token_expired": True,
        })
        self.assertEqual(redact_diagnostic_text(safe), safe)

    def test_embedded_and_signed_url_credentials_are_hidden(self):
        original = (
            "Fetching https://operator:fixture-password@example.test/file?"
            "X-Amz-Signature=fixture-signature&download=yes#fixture-fragment and "
            "https://hooks.slack.com/services/fixture/private/path"
        )
        self.assertEqual(redact_diagnostic_text(original), (
            "Fetching https://example.test/file?X-Amz-Signature=[redacted]&download=yes#[redacted] and "
            "https://hooks.slack.com/services/[redacted]"
        ))

        command = ["git", "fetch", "https://operator:fixture'password@example.test/repo"]
        self.assertEqual(
            redact_diagnostic_text(shlex.join(command), shell_command=True),
            "git fetch 'https://example.test/repo'",
        )
        self.assertEqual(redact_diagnostic_text("file:///tmp/setup.log"), "file:///tmp/setup.log")

    def test_deploy_selectors_stay_readable(self):
        for selector in ("branch=release/app-1.2", "tag=v1.2.3&public-udp=off", "public-udp=off"):
            source = f"https://example.test/app.git#{selector}"
            with self.subTest(selector=selector):
                self.assertEqual(redact_diagnostic_text(f"Deploy: {source}"), f"Deploy: {source}")
                self.assertEqual(
                    redact_diagnostic_text(f"https://operator:fixture-password@example.test/app.git#{selector}"),
                    source,
                )
        for fragment in ("branch=main&access_token=fixture", "branch=", "public-udp=fixture", "fixture"):
            with self.subTest(fragment=fragment):
                self.assertEqual(redact_diagnostic_text(f"https://example.test/app.git#{fragment}"),
                                 "https://example.test/app.git#[redacted]")
        self.assertNotIn("a" * 36, redact_diagnostic_text(f"https://example.test/app.git#branch=ghp_{'a' * 36}"))

    def test_command_masks_an_equals_option_quoted_as_a_single_argument(self):
        command = ["setup", "--git-auth-token=fixture token with spaces", "--label", "working"]
        stderr = b"> Cookie: first=fixture-first; second=fixture-second\npermission denied"
        output = StringIO()
        with patch("lib.remote_utils.subprocess.Popen") as popen, redirect_stdout(output):
            process = popen.return_value
            process.returncode = 1
            process.communicate.return_value = (b"", stderr)
            with self.assertRaises(remote_utils.CommandExecutionError) as raised:
                remote_utils.run(command, capture_output=True, text=False)
        displayed = output.getvalue() + str(raised.exception)
        self.assertNotIn("fixture", displayed)
        self.assertIn("--git-auth-token=<redacted>", displayed)
        self.assertIn("permission denied", displayed)
        self.assertEqual(popen.call_args.args[0], command)
        self.assertEqual(raised.exception.result.stderr, stderr)
        self.assertEqual(redact_diagnostic_text(shlex.join(command)), "setup '--git-auth-token=[redacted]' --label working")

    def test_timeout_traceback_hides_original_child_arguments(self):
        command = ["setup", "--token", "opaque-timeout-fixture"]
        timeout = subprocess.TimeoutExpired(command, 1, stderr=b"permission denied")
        with (
            patch("lib.remote_utils.subprocess.Popen") as popen,
            patch("lib.remote_utils._terminate_timed_out_process"),
        ):
            popen.return_value.communicate.side_effect = [timeout, (b"", b"")]
            try:
                remote_utils.run(command, timeout=1, capture_output=True)
            except remote_utils.CommandTimeoutError as error:
                displayed = "".join(traceback.format_exception(error))
            else:
                self.fail("Expected CommandTimeoutError")
        self.assertIn("--token <redacted>", displayed)
        self.assertIn("permission denied", displayed)
        self.assertNotIn(command[-1], displayed)

    def test_managed_logger_redacts_before_writing_and_before_stderr_truncation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "service.log"
            logger = logging_utils.get_rotating_logger(self.id(), str(path))
            try:
                logger.warning("Cookie: one=%s; two=%s", "fixture-first", "fixture-second")
                logging_utils.log_subprocess_result(
                    logger, "Child exited",
                    subprocess.CompletedProcess([], 1, "", (
                        "-----BEGIN PRIVATE KEY-----\n"
                        "fixture-private-material\n"
                        "fixture-more-private-material\n"
                        "-----END PRIVATE KEY-----\n"
                        "permission denied"
                    )),
                )
                contents = path.read_text()
            finally:
                for handler in list(logger.handlers):
                    logger.removeHandler(handler)
                    handler.close()
        self.assertNotIn("fixture", contents)
        self.assertIn("Cookie: [redacted]", contents)
        self.assertIn("[private key redacted] | permission denied", contents)

    def test_managed_logger_redacts_record_in_write_failure_diagnostics(self):
        token = "gho_" + "R" * 36
        output = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            logger = logging_utils.get_rotating_logger(self.id(), str(Path(directory) / "service.log"))
            handler = logger.handlers[0]
            try:
                with (
                    patch.object(handler.stream, "write", side_effect=OSError("disk is full")),
                    patch.object(logging, "raiseExceptions", True),
                    redirect_stderr(output),
                ):
                    logger.warning("Provider returned %s", token)
                    logger.getChild("worker").warning("Child returned %s", token)
            finally:
                logger.removeHandler(handler)
                handler.close()
        self.assertIn("disk is full", output.getvalue())
        self.assertIn("Provider returned [redacted]", output.getvalue())
        self.assertIn("Child returned [redacted]", output.getvalue())
        self.assertNotIn(token, output.getvalue())

    def test_t3_log_filter_hides_an_unlabelled_provider_token(self):
        token = "ghp_" + "X" * 36
        self.assertEqual(
            redact_line(f"[error] Provider returned {token}\n"), "[error] Provider returned [redacted]\n"
        )

    def test_t3_log_filter_hides_multiline_private_keys_in_streams_and_retained_logs(self):
        payload = (
            b"starting\n-----BEGIN OPENSSH PRIVATE KEY-----\n"
            b"fixture-private-material\nfixture-more-private-material\n"
            b"-----END OPENSSH PRIVATE KEY-----\nready\n"
        )
        expected = b"starting\n[private key redacted]\nready\n"
        output = BytesIO()
        filter_stream(BytesIO(payload), output)
        self.assertEqual(output.getvalue(), expected)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "service.log"
            path.write_bytes(payload)
            self.assertTrue(sanitize_existing_log(path))
            self.assertEqual(path.read_bytes(), expected)
            self.assertFalse(sanitize_existing_log(path))

    def test_t3_tracks_a_second_key_starting_on_the_same_line(self):
        output = BytesIO()
        filter_stream(BytesIO(
            b"-----BEGIN PRIVATE KEY-----fixture-----END PRIVATE KEY----- "
            b"-----BEGIN PRIVATE KEY-----\nfixture\n-----END PRIVATE KEY-----\nready\n"
        ), output)
        self.assertEqual(output.getvalue(), b"[private key redacted] [private key redacted]\nready\n")

    def test_credential_transport_failure_never_prints_remote_payload(self):
        secret = "opaque-fixture"
        failed = subprocess.CompletedProcess([], 1, secret.encode(), secret.encode())
        output = StringIO()
        with patch.object(agent_auth, "_run_remote_script", return_value=failed), redirect_stdout(output):
            self.assertEqual(agent_auth.set_agent_credential(
                host="vm.example", username="operator", tool="gh", ssh_key=None,
                source=None, use_active=False, token=secret,
            ), 1)
            with self.assertRaisesRegex(RuntimeError, "exit code 1") as raised:
                agent_auth.get_agent_auth_status(
                    host="vm.example", username="operator", tools=["gh"], ssh_key=None,
                )
        self.assertNotIn(secret, output.getvalue() + str(raised.exception))
        self.assertIn("Check SSH access", output.getvalue())

    def test_password_setup_failure_discards_child_output(self):
        password = "opaque-password-fixture"
        output = StringIO()
        failed = subprocess.CompletedProcess(["chpasswd"], 1, password, password)
        with patch.object(common_steps, "run", return_value=failed) as run, redirect_stdout(output):
            self.assertFalse(common_steps.set_user_password("operator", password))
        run.assert_called_once_with(
            "chpasswd", check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            input_data=f"operator:{password}\n",
        )
        self.assertNotIn(password, output.getvalue())
        self.assertIn("exit code 1", output.getvalue())

    def test_test_runner_redacts_failure_reports_and_captured_output(self):
        token = "ghp_" + "F" * 36

        def fail_with_credential():
            print(f"Captured fixture {token}")
            self.fail(f"Failed fixture {token}")

        suite = unittest.TestSuite([unittest.FunctionTestCase(fail_with_credential)])
        output = StringIO()
        with patch.object(run_tests, "_build_suite", return_value=suite), redirect_stdout(output):
            self.assertEqual(run_tests.main(["--show-output"]), 1)
        self.assertIn("Failed fixture [redacted]", output.getvalue())
        self.assertIn("Captured fixture [redacted]", output.getvalue())
        self.assertNotIn(token, output.getvalue())
