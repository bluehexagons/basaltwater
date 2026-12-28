"""Disposable directory registration, retention and identity checks."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from common.service_tools import user_cache_maintenance as maintenance
from lib.agent import disposable_artifacts as artifacts
from lib.agent.storage_inventory import add_storage_parser, run_storage_command


class DisposableArtifactTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = home.name
        self.root = Path(self.home, ".cache", artifacts.CACHE)
        self.mounts = {"/": "ext4"}
        mounts = patch.object(artifacts, "_mounts", return_value=self.mounts)
        mounts.start()
        self.addCleanup(mounts.stop)
        self.later = time.time() + 10 * 86400

    def command(self, *argv, status=0):
        parser = argparse.ArgumentParser()
        add_storage_parser(parser.add_subparsers(required=True))
        args = parser.parse_args(["storage", *argv, "--json"])
        with patch("pwd.getpwuid", return_value=Mock(pw_dir=self.home)), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(run_storage_command(args), status)
        return json.loads(output.getvalue())

    def clean(self, dry_run=False, busy=lambda path: False):
        with patch.object(artifacts.time, "time", return_value=self.later):
            return artifacts.clean_artifacts(self.home, dry_run=dry_run, busy=busy)

    def test_cli_registration_and_cancellation(self):
        self.assertEqual(self.command("list-artifacts")["items"], [])
        self.assertFalse(self.root.exists())
        item = self.command("register-artifact")
        path = Path(item["path"])
        self.assertEqual(path, self.root / item["id"])
        self.assertEqual(path.stat().st_mode & 0o777, 0o700)
        self.assertEqual(item["keep_days"], 7)
        output = path / "log"
        output.write_text("saved")
        self.assertEqual(self.command("list-artifacts")["items"][0]["id"], item["id"])
        self.assertFalse(self.command("keep-artifact", item["id"])["registered"])
        self.assertEqual(self.command("list-artifacts")["items"], [])
        self.assertEqual(self.clean()["selected"], 0)
        self.assertEqual(output.read_text(), "saved")

    def test_reject_invalid_retention_and_path_inputs_before_creating_storage(self):
        for args in (("register-artifact", "--keep-days", "0"), ("register-artifact", "--keep-days", "91"),
                     ("keep-artifact", "../other"), ("remove-artifact", "../other")):
            result = self.command(*args, status=2)
            self.assertEqual(result["issue"], "invalid_input")
            self.assertEqual(result["effect"], "none")
            self.assertFalse(result["read_only"])
        self.assertFalse(self.root.exists())

    def test_remove_artifact_deletes_registered_directory_and_defers_when_busy(self):
        item = self.command("register-artifact", "--keep-days", "7")
        path = Path(item["path"])
        nested = path / "screenshots"
        nested.mkdir()
        (nested / "page.png").write_bytes(b"png")
        outside = Path(self.home) / "keep-outside"
        outside.mkdir()
        (outside / "file.txt").write_text("preserved")
        (path / "link").symlink_to(outside)

        with patch("lib.cleanup_paths.process_uses_path", return_value=True):
            busy = self.command("remove-artifact", item["id"], status=1)
        self.assertFalse(busy["ok"])
        self.assertEqual(busy["issue"], "artifact_in_use")
        self.assertEqual(busy["effect"], "none")
        self.assertTrue(busy["deferred"])
        self.assertTrue(path.exists())

        with patch("lib.cleanup_paths.process_uses_path", return_value=False):
            removed = self.command("remove-artifact", item["id"])
        self.assertTrue(removed["ok"])
        self.assertTrue(removed["removed"])
        self.assertFalse(removed["deferred"])
        self.assertFalse(path.exists())
        self.assertEqual((outside / "file.txt").read_text(), "preserved")
        self.assertEqual(self.command("list-artifacts")["items"], [])

        # Unregistered or already-removed IDs are rejected without mutating anything.
        missing = self.command("remove-artifact", item["id"], status=2)
        self.assertEqual(missing["issue"], "invalid_input")
        self.assertEqual(missing["effect"], "none")

        # Kept (cancelled) directories cannot be removed by remove-artifact.
        kept = self.command("register-artifact", "--keep-days", "7")
        self.command("keep-artifact", kept["id"])
        refused = self.command("remove-artifact", kept["id"], status=2)
        self.assertEqual(refused["issue"], "invalid_input")
        self.assertTrue(Path(kept["path"]).exists())

    def test_dry_run_then_only_expired_registered_contents_removed(self):
        path = Path(self.command("register-artifact", "--keep-days", "2")["path"])
        retained = Path(artifacts.register_artifact(self.home, 30)["path"])
        outside = self.root / ("b" * 32)
        outside.mkdir(mode=0o700)
        (path / "link").symlink_to(outside)
        (path / "output").write_text("disposable")
        self.assertEqual(artifacts.clean_artifacts(self.home, dry_run=False, busy=Mock())["selected"], 0)
        self.assertEqual(self.clean(dry_run=True)["selected"], 1)
        self.assertTrue(path.exists())
        self.assertEqual(self.clean(), {"selected": 1, "deferred": 0, "failures": []})
        self.assertFalse(path.exists())
        self.assertTrue(retained.exists())
        self.assertTrue(outside.exists())

    def test_recent_nested_output_mount_and_activity_defer_cleanup(self):
        path = Path(artifacts.register_artifact(self.home, 1)["path"])
        nested = path / "nested"
        nested.mkdir()
        output = nested / "output"
        output.touch()
        os.utime(output, (self.later, self.later))
        self.assertEqual(self.clean()["deferred"], 1)
        os.utime(output, None)
        self.mounts[str(nested)] = "ext4"
        self.assertEqual(self.clean()["deferred"], 1)
        del self.mounts[str(nested)]
        busy = Mock(return_value=True)
        self.assertEqual(self.clean(busy=busy)["deferred"], 1)
        busy.assert_called_once_with(str(path))
        self.assertTrue(output.exists())

    def test_replacement_copied_marker_and_corrupt_marker_are_not_consent(self):
        path = Path(artifacts.register_artifact(self.home, 1)["path"])
        old = path.rename(self.root / ("c" * 32))
        path.mkdir(mode=0o700)
        os.setxattr(path, artifacts._MARKER, os.getxattr(old, artifacts._MARKER))
        self.assertEqual(self.clean()["selected"], 0)
        os.setxattr(path, artifacts._MARKER, b"malformed")
        self.assertEqual(self.clean()["selected"], 0)
        self.assertTrue(old.exists())
        self.assertTrue(path.exists())

    def test_symlinked_cache_and_replaced_directory_are_never_followed(self):
        outside = Path(self.home) / "outside"
        outside.mkdir()
        self.root.parent.symlink_to(outside)
        with self.assertRaises(ValueError):
            artifacts.register_artifact(self.home, 1)
        self.assertEqual(self.clean(), {"selected": 0, "deferred": 1, "failures": []})
        self.assertEqual(list(outside.iterdir()), [])
        self.root.parent.unlink()
        path = Path(artifacts.register_artifact(self.home, 1)["path"])
        path.rmdir()
        path.symlink_to(outside)
        self.assertEqual(self.clean()["selected"], 0)
        self.assertTrue(path.is_symlink())

    def test_late_nested_write_retained_in_recovery_directory(self):
        path = Path(artifacts.register_artifact(self.home, 1)["path"])
        nested = path / "nested"
        nested.mkdir()

        def write_during_check(candidate):
            output = nested / "output"
            output.write_text("new")
            os.utime(output, (self.later, self.later))
            return False

        report = self.clean(busy=write_during_check)
        self.assertEqual(report["selected"], 0)
        saved, = self.root.glob(".basaltwater-dispose-*/entry")
        self.assertIn(str(saved), report["failures"][0])
        self.assertEqual((saved / "nested/output").read_text(), "new")
        self.assertEqual(self.clean()["selected"], 0)

    def test_cancellation_cannot_race_active_selection(self):
        item = artifacts.register_artifact(self.home, 1)

        def busy(path):
            with self.assertRaises(BlockingIOError):
                artifacts.keep_artifact(self.home, item["id"])
            return True

        self.assertEqual(self.clean(busy=busy)["deferred"], 1)
        self.assertTrue(Path(item["path"]).exists())

    def test_protected_process_requires_observer_and_defers_on_reference(self):
        path = artifacts.register_artifact(self.home, 1)["path"]

        def incomplete(path, *, include_open_files, on_incomplete):
            self.assertTrue(include_open_files)
            on_incomplete()
            return False

        def busy(candidate):
            return maintenance.defer_active_cache(candidate, (), observed_cache=artifacts.CACHE)

        with patch.object(maintenance, "process_uses_path", side_effect=incomplete), \
                patch.object(maintenance, "observed_cache_in_use", side_effect=[None, True, False]) as observer:
            self.assertEqual(self.clean(busy=busy)["deferred"], 1)
            self.assertEqual(self.clean(busy=busy)["deferred"], 1)
            self.assertTrue(Path(path).exists())
            self.assertEqual(self.clean(busy=busy)["selected"], 1)
            observer.assert_called_with("basaltwater-artifacts")
