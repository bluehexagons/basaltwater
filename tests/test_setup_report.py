"""Tests for concise end-of-run setup notes."""

from __future__ import annotations

import io
import os
import subprocess
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import mock_open, patch

from lib.managed_storage import BUILD_HOMES
from lib.setup_report import SetupReport, get_setup_report


class SetupReportTest(unittest.TestCase):
    def test_disk_usage_is_compact_deduplicated_and_includes_available_capacity(self) -> None:
        report = SetupReport()
        report.include_disk_usage("fixture")
        output = io.StringIO()
        gib = 1024**3
        usage = SimpleNamespace(f_frsize=1, f_blocks=8 * gib, f_bfree=2 * gib,
                                f_bavail=3 * gib // 2, f_files=200000, f_favail=123456)
        temporary = SimpleNamespace(f_frsize=1, f_blocks=512 * 1024**2, f_bfree=256 * 1024**2,
                                    f_bavail=256 * 1024**2, f_files=0, f_favail=0)
        def filesystem(path):
            return {"mount": {"/tmp": "/tmp", "/scratch": "/scratch", BUILD_HOMES: "/build"}.get(path, "/")}
        with patch("lib.setup_release_notice.release_notices", return_value=[]), patch("lib.managed_storage.filesystem", side_effect=filesystem), patch("pwd.getpwnam", return_value=SimpleNamespace(
                pw_dir="/home/fixture")), patch("os.statvfs", side_effect=lambda path: temporary if path == "/tmp" else usage) as statvfs, \
                patch.dict(os.environ, {"TMPDIR": "/scratch"}), redirect_stdout(output):
            report.render()
        rendered = output.getvalue()
        self.assertIn("Disk usage:", rendered)
        self.assertIn("/: 80% used (6.00 GB used, 8.00 GB total); 1.50 GB available; 123,456 inodes free", rendered)
        self.assertIn("/tmp: 50% used (256.00 MB used, 512.00 MB total); 256.00 MB available\n", rendered)
        self.assertEqual([call.args[0] for call in statvfs.call_args_list], ["/", "/tmp", "/scratch", "/build"])
        self.assertNotIn("Run notes:", rendered)

    def test_disk_usage_failure_preserves_run_notes_and_does_not_raise(self) -> None:
        report = SetupReport()
        report.include_disk_usage("fixture")
        report.warning("existing setup warning")
        output = io.StringIO()
        with patch("lib.setup_release_notice.release_notices", return_value=[]), patch("lib.managed_storage.filesystem", side_effect=OSError("filesystem inaccessible")), patch(
                "pwd.getpwnam", side_effect=KeyError), patch("os.statvfs") as statvfs, redirect_stdout(output):
            report.render()
        self.assertIn("Disk usage:\n  Unavailable", output.getvalue())
        self.assertIn("existing setup warning", output.getvalue())
        statvfs.assert_not_called()

    def test_observes_and_deduplicates_marked_lines(self) -> None:
        report = SetupReport()
        report.set_step("Configure web")
        report.observe("  ⚠ certificate check was skipped")
        report.observe("  ⚠ certificate check was skipped")
        report.observe("  ✗ nginx reload failed")
        report.observe("normal progress output")

        self.assertEqual(len(report.notes), 2)
        self.assertEqual(report.notes[0].severity, "warning")
        self.assertEqual(report.notes[0].step, "Configure web")
        self.assertEqual(report.notes[1].severity, "error")
        self.assertNotIn("✗", report.notes[1].message)

    def test_capture_forwards_output_and_records_complete_lines(self) -> None:
        report = SetupReport()
        output = io.StringIO()
        with redirect_stdout(output):
            with report.capture():
                print("  ⚠ first half", end="")
                print(" of warning")

        self.assertIn("first half of warning", output.getvalue())
        self.assertEqual(len(report.notes), 1)
        self.assertIn("first half of warning", report.notes[0].message)

    def test_success_line_containing_failure_language_is_not_an_error(self) -> None:
        report = SetupReport()

        report.observe("  ✓ fail2ban configured for Samba (5 failed attempts = 1 hour ban)")

        self.assertEqual(report.notes, ())

    def test_severity_uses_explicit_markers_and_ignores_healthy_counts(self) -> None:
        report = SetupReport()
        report.observe("  health.system-units: available — 0 failed units")
        report.observe("  \x1b[33mWARNING:\x1b[0m Codex login check failed; retry locally")
        report.observe("  ⚠ Could not read the service journal")
        report.observe("  ✗ Setup failed: warning threshold exceeded")
        report.observe("Network transition failed: address unavailable")

        self.assertEqual([note.severity for note in report.notes], ["warning", "warning", "error", "error"])

    def test_render_groups_notes_for_skimming(self) -> None:
        report = SetupReport()
        report.error("service failed", step="Web")
        report.warning("certificate is local", step="Web")
        output = io.StringIO()
        with redirect_stdout(output):
            report.render()

        rendered = output.getvalue()
        self.assertIn("Run notes:", rendered)
        self.assertIn("Errors (1):", rendered)
        self.assertIn("Warnings (1):", rendered)
        self.assertLess(rendered.index("Errors"), rendered.index("Warnings"))

    def test_active_report_is_scoped(self) -> None:
        self.assertIsNone(get_setup_report())
        report = SetupReport()
        with report.activate():
            self.assertIs(get_setup_report(), report)
        self.assertIsNone(get_setup_report())

    def test_completion_includes_available_release_notice(self) -> None:
        report = SetupReport()
        report.include_disk_usage("fixture")
        output = io.StringIO()
        with patch.object(report, "_render_disk_usage"), patch(
                "lib.setup_release_notice.release_notices", return_value=["Debian 13 is available"]), redirect_stdout(output):
            report.render()
        self.assertIn("Available releases:\n  Debian 13 is available", output.getvalue())

    def test_release_notices_compare_official_metadata(self) -> None:
        from lib.setup_release_notice import release_notices

        with patch("lib.setup_release_notice.read_os_release", return_value={"ID": "debian"}), \
             patch("builtins.open", mock_open(read_data="12.11\n")), \
             patch("lib.setup_release_notice._fetch", side_effect=["Version: 13.8\n", "proxmox-ve_9.3-1.iso"]), \
             patch("lib.setup_release_notice.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "pve-manager/8.4.1/x")):
            notices = release_notices()
        self.assertEqual(len(notices), 2)
        self.assertIn("Debian 13.8", notices[0])
        self.assertIn("Proxmox VE 9.3", notices[1])

    def test_unavailable_metadata_does_not_fail_setup(self) -> None:
        from lib.setup_release_notice import release_notices

        with patch("lib.setup_release_notice.read_os_release", return_value={"ID": "debian"}), \
             patch("builtins.open", mock_open(read_data="13.0\n")), \
             patch("lib.setup_release_notice._fetch", side_effect=OSError("offline")), \
             patch("lib.setup_release_notice.subprocess.run", side_effect=FileNotFoundError):
            self.assertEqual(release_notices(), [])

    def test_equivalent_versions_do_not_create_notice(self) -> None:
        from lib.setup_release_notice import release_notices

        with patch("lib.setup_release_notice.read_os_release", return_value={"ID": "debian"}), \
             patch("builtins.open", mock_open(read_data="13\n")), \
             patch("lib.setup_release_notice._fetch", return_value="Version: 13.0\n"), \
             patch("lib.setup_release_notice.subprocess.run", side_effect=FileNotFoundError):
            self.assertEqual(release_notices(), [])


if __name__ == "__main__":
    unittest.main()
