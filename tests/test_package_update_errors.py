"""Tests for upstream update failure classification, sync-DB filtering, and live capture."""

from __future__ import annotations

import io
import subprocess
import sys
import unittest
from unittest.mock import patch

from lib.cachyos import validate_cachyos_config
from lib.config import SetupConfig
from lib.package_update_errors import (
    classify_apt_failure,
    classify_pacman_failure,
    classify_upstream_tool_failure,
    deferred_updates,
    extract_invalid_pacman_sync_repos,
    has_deferred_update,
    record_deferred_update,
    strip_pacman_sync_db_stderr,
    untranslated_environment,
)
from lib.remote_utils import run
from lib.setup_report import SetupReport
from lib.streamed_process import _BoundedTextBuffer, run_live_captured


class PacmanFailureClassificationTests(unittest.TestCase):
    def test_recognizes_cachyos_mirror_signature_mismatch(self):
        output = (
            'error: cachyos-extra-v3: signature from "CachyOS <admin@cachyos.org>" is invalid\n'
            "error: failed to synchronize all databases (unexpected error)\n"
        )
        failure = classify_pacman_failure(output, 1)
        self.assertEqual(failure.manager, "pacman")
        self.assertEqual(failure.category, "mirror_signature")
        self.assertTrue(failure.upstream)
        self.assertTrue(failure.recoverable)
        self.assertEqual(failure.affected, ("cachyos-extra-v3",))
        self.assertIn("cachyos-extra-v3", failure.summary)
        self.assertIn(".db.sig", failure.guidance)
        self.assertIn("pacman -Syyu", failure.guidance)

    def test_recognizes_multiple_invalid_sync_repos(self):
        output = (
            'error: cachyos-v3: signature from "CachyOS <admin@cachyos.org>" is invalid\n'
            "error: database 'cachyos-extra-v3' is not valid (invalid or corrupted database (PGP signature))\n"
        )
        failure = classify_pacman_failure(output, 1)
        self.assertEqual(failure.category, "mirror_signature")
        self.assertEqual(failure.affected, ("cachyos-v3", "cachyos-extra-v3"))

    def test_recognizes_mirror_network_errors(self):
        cases = (
            "error: failed retrieving file 'core.db' from mirror.example : Could not resolve host: mirror.example\n"
            "error: failed to synchronize all databases (download library error)\n",
            "error: failed retrieving file 'cachyos.db' from mirror.example : The requested URL returned error: 503\n",
            "error: failed to commit transaction (failed to retrieve some files)\n",
        )
        for output in cases:
            with self.subTest(output=output):
                failure = classify_pacman_failure(output, 1)
                self.assertEqual(failure.category, "mirror_network")
                self.assertTrue(failure.upstream)
                self.assertTrue(failure.recoverable)

    def test_recognizes_package_signature_conflict_and_lock(self):
        sig = classify_pacman_failure(
            "error: failed to commit transaction (invalid or corrupted package (PGP signature))\n", 1
        )
        self.assertEqual(sig.category, "package_signature")
        self.assertTrue(sig.upstream and sig.recoverable)

        conflict = classify_pacman_failure(
            "error: failed to prepare transaction (could not satisfy dependencies)\n"
            ":: installing libicu (78.1-1) breaks dependency 'libicui18n.so=77-64' required by example\n", 1
        )
        self.assertEqual(conflict.category, "package_conflict")
        self.assertTrue(conflict.upstream and conflict.recoverable)

        locked = classify_pacman_failure(
            "error: failed to init transaction (unable to lock database)\n"
            "error: could not lock database: File exists\n", 1
        )
        self.assertEqual(locked.category, "database_locked")
        self.assertFalse(locked.upstream)
        self.assertTrue(locked.recoverable)

    def test_local_fatal_pacman_failures_are_not_recoverable(self):
        cases = (
            ("sudo: 3 incorrect password attempts\n", "privilege"),
            ('sudo: The "no new privileges" flag is set\n', "privilege"),
            ("error: Partition / too full: 500000 blocks needed, 10000 blocks free\n", "disk_space"),
            ("error: not enough free disk space\n", "disk_space"),
            ("error: failed to initialize alpm library\n", "local_database"),
        )
        for output, expected_category in cases:
            with self.subTest(expected_category=expected_category):
                failure = classify_pacman_failure(output, 1)
                self.assertEqual(failure.category, expected_category)
                self.assertFalse(failure.upstream)
                self.assertFalse(failure.recoverable)

    def test_sync_db_stderr_filter_preserves_unknown_errors(self):
        noise = (
            'error: cachyos-extra-v3: signature from "CachyOS <admin@cachyos.org>" is invalid\n'
            "error: database 'cachyos-extra-v3' is not valid (invalid or corrupted database (PGP signature))\n"
            "warning: database file for 'cachyos-v3' does not exist (use '-Sy' to download)\n"
        )
        self.assertEqual(strip_pacman_sync_db_stderr(noise), "")
        self.assertEqual(extract_invalid_pacman_sync_repos(noise), ("cachyos-extra-v3", "cachyos-v3"))

        mixed = noise + "error: could not open database\n"
        self.assertEqual(strip_pacman_sync_db_stderr(mixed), "error: could not open database")
        self.assertEqual(strip_pacman_sync_db_stderr("partial inventory"), "partial inventory")


class UntranslatedEnvironmentTests(unittest.TestCase):
    def test_messages_are_untranslated_without_losing_utf8_file_names(self):
        # Pacman rejects packages with non-ASCII file names in the plain C locale.
        with patch.dict("os.environ", {"LANG": "de_DE.UTF-8", "LC_ALL": "de_DE.UTF-8", "LANGUAGE": "de:en",
                                       "TERM": "xterm"}, clear=True):
            self.assertEqual(untranslated_environment(), {
                "LANG": "de_DE.UTF-8", "LC_ALL": "C.UTF-8", "LANGUAGE": "C", "TERM": "xterm"})


class AptFailureClassificationTests(unittest.TestCase):
    def test_recognizes_upstream_and_expected_apt_failures(self):
        cases = (
            ("E: Failed to fetch https://deb.debian.org/debian/dists/trixie/InRelease  Hash Sum mismatch\n", "mirror_hash_mismatch", True, True),
            ("W: GPG error: https://repo.example stable InRelease: The following signatures were invalid: EXPKEYSIG 1234\n", "mirror_signature", True, True),
            ("E: Failed to fetch https://deb.debian.org/debian/dists/trixie/InRelease  503  Service Unavailable\n", "mirror_network", True, True),
            ("E: Failed to fetch https://enterprise.proxmox.com/debian/pve/dists/trixie/InRelease  401  Unauthorized\n", "repository_auth", True, True),
            ("E: Packages need to be removed but remove is disabled.\n", "package_conflict", True, True),
            ("E: Could not get lock /var/lib/dpkg/lock-frontend. It is held by process 1234\n", "database_locked", False, True),
        )
        for output, category, upstream, recoverable in cases:
            with self.subTest(category=category):
                failure = classify_apt_failure(output, 100)
                self.assertEqual(failure.category, category)
                self.assertEqual(failure.upstream, upstream)
                self.assertEqual(failure.recoverable, recoverable)

    def test_local_fatal_apt_failures_are_not_recoverable(self):
        cases = (
            ("E: You don't have enough free space in /var/cache/apt/archives/.\n", "disk_space"),
            ("E: dpkg was interrupted, you must manually run 'dpkg --configure -a' to correct the problem.\n", "local_package_state"),
        )
        for output, category in cases:
            with self.subTest(category=category):
                failure = classify_apt_failure(output, 100)
                self.assertEqual(failure.category, category)
                self.assertFalse(failure.recoverable)


class ToolFailureAndDeferredStateTests(unittest.TestCase):
    def test_classify_upstream_tool_failure_handles_network_and_aur_sync_errors(self):
        net = classify_upstream_tool_failure("tool", "T3 Code", "npm error code EAI_AGAIN", 1)
        self.assertIsNotNone(net)
        self.assertEqual(net.category, "upstream_network")

        timeout = classify_upstream_tool_failure("aur", "t3code-bin", "", timed_out=True)
        self.assertIsNotNone(timeout)
        self.assertEqual(timeout.category, "upstream_network")

        aur_sig = classify_upstream_tool_failure(
            "aur", "t3code-bin",
            'error: cachyos-extra-v3: signature from "CachyOS <admin@cachyos.org>" is invalid\n', 1,
        )
        self.assertIsNotNone(aur_sig)
        self.assertEqual(aur_sig.category, "mirror_signature")
        self.assertEqual(aur_sig.affected, ("cachyos-extra-v3",))

        self.assertIsNone(classify_upstream_tool_failure("aur", "t3code-bin", "invalid JSON payload", 1))

    def test_deferred_updates_stay_transient_and_pass_cachyos_validation(self):
        import basaltwater
        from lib.cachyos import cachyos_config_from_args

        parser, _, _ = basaltwater.create_basaltwater_parser()
        config = cachyos_config_from_args(parser.parse_args(
            ["setup", "agent_cachyos", "localhost", "human", "--agent-tool", "codex"]
        ))
        failure = classify_pacman_failure(
            'error: cachyos-extra-v3: signature from "CachyOS <admin@cachyos.org>" is invalid\n', 1
        )
        record_deferred_update(config, scope="system_packages", step="Upgrade", failure=failure)
        self.assertTrue(has_deferred_update(config, "system_packages"))
        self.assertEqual(len(deferred_updates(config)), 1)
        validate_cachyos_config(config)
        self.assertNotIn("_basaltwater_deferred_updates", config.to_dict())


class LiveCaptureTests(unittest.TestCase):
    def test_bounded_buffer_preserves_head_and_tail_on_large_streams(self):
        buf = _BoundedTextBuffer(128)
        buf.append("HEADER_LINE\n")
        for index in range(40):
            buf.append(f"middle-{index:02d}-payload\n")
        buf.append("FINAL_ERROR_LINE\n")
        rendered = buf.text()
        self.assertIn("HEADER_LINE", rendered)
        self.assertIn("... output omitted ...", rendered)
        self.assertIn("FINAL_ERROR_LINE", rendered)

    def test_run_live_captured_streams_to_underlying_terminal_without_polluting_report(self):
        raw_out = io.StringIO()
        raw_err = io.StringIO()
        report = SetupReport()
        with patch.object(sys, "stdout", raw_out), patch.object(sys, "stderr", raw_err):
            with report.activate(), report.capture():
                result = run_live_captured(
                    [sys.executable, "-c", "import sys; print('ok-line'); print('error: raw stderr', file=sys.stderr)"],
                    timeout=10,
                )
        self.assertEqual(result.returncode, 0)
        self.assertIn("ok-line", result.stdout)
        self.assertIn("error: raw stderr", result.stderr)
        self.assertIn("ok-line", raw_out.getvalue())
        self.assertIn("error: raw stderr", raw_err.getvalue())
        self.assertEqual(report.notes, ())

    def test_run_tee_output_delegates_to_live_capture_with_interactive_flag(self):
        expected = subprocess.CompletedProcess(["sudo", "pacman", "-Syu"], 1, "", "error: failed\n")
        with patch("lib.streamed_process.run_live_captured", return_value=expected) as live:
            actual = run(["sudo", "pacman", "-Syu"], interactive=True, tee_output=True, check=False)
        self.assertEqual(actual.returncode, 1)
        self.assertEqual(actual.stderr, "error: failed\n")
        self.assertTrue(live.call_args.kwargs["interactive"])


if __name__ == "__main__":
    unittest.main()
