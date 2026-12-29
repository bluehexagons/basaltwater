"""Tests for maintenance results that survive a reboot."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lib import maintenance_results as results
from lib.cleanup_paths import remove_checked_path

UNIT = "user-cache-maintenance"
RUN, OTHER_RUN = "a" * 32, "b" * 32


class MaintenanceResultsTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.shared, self.home = root / "shared", root / "home"
        self.shared.mkdir()
        self.home.mkdir()
        self.enterContext(patch.object(results, "RESULTS_DIRECTORY", str(self.shared)))
        self.enterContext(patch.object(results, "validate_results_directory", return_value=str(self.shared)))
        self.enterContext(patch.object(results.pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(self.home))))
        self.uid = self.enterContext(patch.object(results.os, "geteuid", return_value=1000))

    def service(self, run: str = RUN, unit: str = UNIT):
        return patch.dict(os.environ, {results.UNIT_VARIABLE: unit, "INVOCATION_ID": run})

    def finish(self, run: str = RUN, **environment: str) -> None:
        results.record_outcome(UNIT, {"INVOCATION_ID": run, "SERVICE_RESULT": "success", "EXIT_CODE": "exited",
                                      "EXIT_STATUS": "0", **environment})

    def saved(self) -> dict | None:
        return results.saved_result(UNIT, str(self.home))

    def test_outcome_includes_what_the_same_run_freed_and_deferred(self) -> None:
        for uid, location in ((1000, self.home / results.USER_RESULTS_DIRECTORY), (0, self.shared)):
            with self.subTest(uid=uid):
                self.uid.return_value = uid
                with self.service(), results.maintenance_report(UNIT, reclaims=True):
                    self.assertTrue(results.reporting())
                    results.note_reclaimed(4096)
                    results.note_reclaimed(-10)
                    results.note_reclaimed(1000)
                    results.note_deferred("uv", "process_coverage")
                    results.note_deferred("uv", "process_coverage")
                    results.note_deferred("directory", "Contains\na mount")
                self.finish()
                saved = self.saved()
                self.assertEqual((saved["result"], saved["exit_status"], saved["signal"]), ("success", 0, None))
                self.assertRegex(saved["completed_at"], r"^20\d\d-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
                self.assertEqual(saved["reclaimed_bytes"], 5096)
                self.assertEqual(saved["deferred"], [{"item": "uv", "reason": "process_coverage"},
                                                     {"item": "directory", "reason": "Contains a mount"}])
                report = location / f"{UNIT}.report.json"
                self.assertEqual(report.stat().st_mode & 0o777, 0o600 if uid else 0o644)
                report.unlink()

    def test_second_process_of_a_run_adds_to_the_first_and_a_new_run_starts_over(self) -> None:
        for size, item in ((100, "npm"), (20, "podman-images")):
            with self.service(), results.maintenance_report(UNIT, reclaims=True):
                results.note_reclaimed(size)
                results.note_deferred(item, "active")
        self.finish()
        self.assertEqual(self.saved()["reclaimed_bytes"], 120)
        self.assertEqual([row["item"] for row in self.saved()["deferred"]], ["npm", "podman-images"])
        with self.service(OTHER_RUN), results.maintenance_report(UNIT, reclaims=True):
            pass
        # The new run has details but no outcome yet, so the old outcome stands alone.
        self.assertEqual((self.saved()["reclaimed_bytes"], self.saved()["deferred"]), (None, []))
        self.finish(OTHER_RUN)
        self.assertEqual((self.saved()["reclaimed_bytes"], self.saved()["deferred"]), (0, []))

    def test_only_the_units_own_service_saves_details(self) -> None:
        for environment in ({}, {results.UNIT_VARIABLE: UNIT}, {results.UNIT_VARIABLE: UNIT, "INVOCATION_ID": "../run"},
                            {results.UNIT_VARIABLE: "other", "INVOCATION_ID": RUN}, {"INVOCATION_ID": RUN}):
            with self.subTest(environment=environment), patch.dict(os.environ, environment, clear=True), \
                    results.maintenance_report(UNIT):
                self.assertFalse(results.reporting())
                results.note_reclaimed(1)
                results.note_deferred("npm", "active")
        self.assertEqual(list(self.home.iterdir()), [])

    def test_details_are_saved_when_the_job_fails_and_a_failed_save_does_not_stop_it(self) -> None:
        with self.assertRaises(RuntimeError), self.service(), results.maintenance_report(UNIT):
            results.note_deferred("npm", "active")
            raise RuntimeError
        self.finish(SERVICE_RESULT="exit-code", EXIT_STATUS="1")
        self.assertEqual((self.saved()["exit_status"], len(self.saved()["deferred"])), (1, 1))
        with self.service(), patch.object(results, "write_json_atomic", side_effect=OSError("full")), \
                patch.object(results.sys, "stderr"), results.maintenance_report(UNIT):
            pass

    def test_outcomes_without_an_exit_code(self) -> None:
        for environment, expected in (
            ({"SERVICE_RESULT": "signal", "EXIT_CODE": "killed", "EXIT_STATUS": "TERM"}, ("signal", None, "TERM")),
            ({"SERVICE_RESULT": "timeout", "EXIT_CODE": "killed", "EXIT_STATUS": "KILL"}, ("timeout", None, "KILL")),
            ({"SERVICE_RESULT": "resources", "EXIT_CODE": "", "EXIT_STATUS": ""}, ("resources", None, None)),
        ):
            with self.subTest(environment=environment):
                self.finish(**environment)
                self.assertEqual(tuple(self.saved()[key] for key in ("result", "exit_status", "signal")), expected)
                self.assertEqual((self.saved()["reclaimed_bytes"], self.saved()["deferred"]), (None, []))
        for environment in ({"SERVICE_RESULT": ""}, {"SERVICE_RESULT": "a b"}, {"INVOCATION_ID": ""}):
            with self.subTest(environment=environment), self.assertRaises(ValueError):
                self.finish(**environment)

    def test_missing_and_damaged_records_have_no_result(self) -> None:
        self.assertIsNone(self.saved())
        record, report = self.shared / f"{UNIT}.json", self.shared / f"{UNIT}.report.json"
        self.finish()
        good = json.loads(record.read_text())
        for damaged in ("{", "[]", json.dumps({**good, "run_id": 5}), json.dumps({**good, "result": ["success"]}),
                        json.dumps({**good, "completed_at": "yesterday"})):
            with self.subTest(damaged=damaged):
                record.write_text(damaged)
                self.assertIsNone(self.saved())
        record.write_text(json.dumps(good))
        for damaged in ({"reclaimed_bytes": -1, "deferred": []}, {"reclaimed_bytes": 1, "deferred": "npm"}):
            report.write_text(json.dumps({"run_id": RUN, **damaged}))
            self.assertIsNone(self.saved()["reclaimed_bytes"])

    def test_unit_names_cannot_leave_the_directory(self) -> None:
        for unit in ("../unit", "unit name", "Unit", ""):
            with self.subTest(unit=unit), self.assertRaises(ValueError):
                results.recorder_lines(unit)

    def test_removed_entries_count_only_space_that_no_other_link_keeps(self) -> None:
        entry = self.home / "cache"
        (entry / "nested").mkdir(parents=True)
        for name in ("plain", "nested/pair", "shared"):
            (entry / name).write_bytes(b"x" * 65536)
        os.link(entry / "nested/pair", entry / "pair-again")
        os.link(entry / "shared", self.home / "kept")
        blocks = sum(path.lstat().st_blocks * 512 for path in (entry, entry / "nested", entry / "plain", entry / "nested/pair"))
        uid = os.getuid()
        self.uid.return_value = uid
        with self.service(), patch.object(results, "_save_report") as save, results.maintenance_report(UNIT):
            self.assertTrue(remove_checked_path(str(entry), entry.lstat(), uid=uid, in_use=lambda: False))
        self.assertEqual(save.call_args.args[1]["reclaimed_bytes"], blocks)
        self.assertTrue((self.home / "kept").exists())


class ResultsDirectoryTests(unittest.TestCase):
    def test_directory_must_be_controlled_by_root(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            shared, link = Path(root) / "shared", Path(root) / "link"
            shared.mkdir()
            shared.chmod(0o777)
            link.symlink_to(shared)
            for path in (shared, link):
                with patch.object(results, "RESULTS_DIRECTORY", str(path)), self.assertRaises(ValueError):
                    results.validate_results_directory(create=True)

    def test_new_directory_is_readable_under_a_strict_umask(self) -> None:
        with tempfile.TemporaryDirectory() as root, \
                patch.object(results, "RESULTS_DIRECTORY", os.path.join(root, "shared")):
            previous = os.umask(0o077)
            try:
                results.validate_results_directory(create=True)
            except ValueError:
                pass  # Only root's own directory is accepted.
            finally:
                os.umask(previous)
            self.assertEqual(os.stat(os.path.join(root, "shared")).st_mode & 0o777, 0o755)

    def test_recorder_starts_isolated_and_reports_an_unavailable_outcome(self) -> None:
        script = Path(__file__).resolve().parent.parent / "common/service_tools/record_maintenance_result.py"
        for arguments, expected in (([UNIT], 1), ([], 2)):
            completed = subprocess.run([sys.executable, "-I", "-B", script, *arguments], cwd="/", env={},
                                       capture_output=True, text=True, timeout=60)
            self.assertEqual(completed.returncode, expected, completed.stderr)
            self.assertNotIn("Traceback", completed.stderr)


if __name__ == "__main__":
    unittest.main()
