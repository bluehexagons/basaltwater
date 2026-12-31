"""Automatic retention of controller setup attempts."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest

from lib.builds import setup_retention as retention
from lib.builds.setup_history import count_retained_attempts
from lib.operation_state import OperationStateStore


class AttemptRetentionTests(unittest.TestCase):
    NOW = 2_000_000_000.0
    REQUEST = "e" * 32

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        self.host_root = self.add_host("a" * 64)

    def add_host(self, name):
        root = self.workspace / "build-setups" / name
        root.mkdir(parents=True, mode=0o700)
        root.parent.chmod(0o700)
        return root

    def attempt(self, digit, *, age=0.0, receipt="profile-success.json", root=None):
        """Create one submitted attempt that started ``age`` seconds before NOW."""
        path = (root or self.host_root) / (digit * 32)
        for directory in (path, path / "sources", path / "delivery", path / "delivery" / ("verified-" + self.REQUEST)):
            directory.mkdir(mode=0o700)
        for name in ("prepared.json", receipt, "sources/pinned.source", "delivery/delivery.json.lock",
                     f"delivery/artifact-{self.REQUEST}.bundle", f"delivery/verified-{self.REQUEST}/index.html"):
            (path / name).write_bytes(b"content")
        os.utime(path / "prepared.json", (self.NOW - age, self.NOW - age))
        return path

    def retire(self, operation=None, **options):
        return retention.retire_attempts(str(self.host_root), operation, now=self.NOW, **options)

    def files(self, path):
        return {str(item.relative_to(path)) for item in path.rglob("*") if item.is_file()}

    def names(self):
        return {path.name for path in self.host_root.iterdir() if path.is_dir()}

    def unfinished(self, attempt):
        store = OperationStateStore(str(self.host_root / "setup.json"))
        self.addCleanup(store.close)
        return store.begin("build_setup", "target.example", "bootstrapping", context={"attempt": str(attempt)})

    def test_older_attempts_lose_payloads_and_keep_records_whether_they_succeeded_or_failed(self):
        recent = [self.attempt(digit, age=age) for age, digit in enumerate("123")]
        completed = self.attempt("4", age=10)
        failed = self.attempt("5", age=11, receipt="failure.json")
        before = {path: self.files(path) for path in recent}
        preview = self.retire(apply=False)
        self.assertEqual((preview.retired, preview.kept_whole), (2, 0))
        self.assertGreater(preview.freed_bytes, 0)
        self.assertTrue(completed.is_dir() and failed.is_dir())
        self.assertEqual(self.retire(), preview)
        self.assertEqual({path: self.files(path) for path in recent}, before)
        for path, receipt in ((completed, "profile-success.json"), (failed, "failure.json")):
            self.assertEqual(self.files(path.with_name("archived-" + path.name)),
                             {"prepared.json", receipt, "delivery/delivery.json.lock"})
        self.assertEqual(count_retained_attempts(str(self.host_root)), 3)
        self.assertEqual(self.retire().retired, 0)

    def test_attempts_expire_after_a_week_even_without_newer_ones(self):
        self.attempt("1", age=retention.KEPT_SECONDS)
        self.attempt("2", age=retention.KEPT_SECONDS - 1)
        self.assertEqual(self.retire().retired, 1)
        self.assertEqual(self.names(), {"archived-" + "1" * 32, "2" * 32})

    def test_attempt_named_by_an_unfinished_setup_is_never_touched(self):
        active = self.attempt("f", age=retention.KEPT_SECONDS * 5, receipt="failure.json")
        before = self.files(active)
        for index, digit in enumerate("12345"):
            self.attempt(digit, age=index)
        self.assertEqual(self.retire(self.unfinished(active)).retired, 2)
        self.assertEqual(self.files(active), before)

    def test_unfinished_setup_outside_this_workspace_stops_retention(self):
        self.attempt("1", age=retention.KEPT_SECONDS)
        with self.assertRaisesRegex(ValueError, "does not name an attempt"):
            self.retire(self.unfinished("/elsewhere/" + "1" * 32))
        self.assertEqual(self.names(), {"1" * 32})

    def test_attempts_with_unsafe_or_unprepared_payloads_are_archived_whole(self):
        outside = self.workspace / "outside"
        outside.write_text("keep")
        linked = self.attempt("1", age=retention.KEPT_SECONDS)
        (linked / "sources" / "link").symlink_to(outside)
        # A source process can still run after a preparation that never finished.
        unprepared = self.host_root / ("2" * 32)
        (unprepared / "sources").mkdir(parents=True, mode=0o700)
        (unprepared / "sources" / "partial").write_text("partial")
        os.utime(unprepared, (0, 0))
        result = self.retire()
        self.assertEqual((result.retired, result.kept_whole, result.freed_bytes, result.failures), (2, 2, 0, []))
        self.assertTrue((self.host_root / ("archived-" + "1" * 32) / "sources" / "pinned.source").is_file())
        self.assertTrue((self.host_root / ("archived-" + "2" * 32) / "sources" / "partial").is_file())
        self.assertEqual(outside.read_text(), "keep")

    def test_one_blocked_attempt_does_not_stop_the_others(self):
        self.attempt("1", age=retention.KEPT_SECONDS)
        conflict = self.host_root / ("archived-" + "1" * 32)
        conflict.mkdir()
        (conflict / "keep").write_text("earlier archive")
        self.attempt("2", age=retention.KEPT_SECONDS)
        result = self.retire()
        self.assertEqual((result.retired, len(result.failures)), (1, 1))
        self.assertIn("1" * 32, result.failures[0])
        self.assertEqual((conflict / "keep").read_text(), "earlier archive")
        self.assertIn("1" * 32, self.names())

    def test_workspace_pass_covers_idle_targets_and_defers_running_ones(self):
        self.assertEqual(retention.retire_workspace_attempts(str(self.workspace / "absent"), apply=True).retired, 0)
        unreadable = self.workspace / "unreadable"
        unreadable.mkdir()
        (unreadable / "build-setups").touch()
        self.assertEqual(len(retention.retire_workspace_attempts(str(unreadable), apply=True).failures), 1)
        busy = self.add_host("b" * 64)
        for root in (self.host_root, busy):
            (root / "setup.json.lock").touch(mode=0o600)
            self.attempt("1", root=root)
            os.utime(root / ("1" * 32) / "prepared.json", (0, 0))
        with OperationStateStore(str(busy / "setup.json")).ownership():
            result = retention.retire_workspace_attempts(str(self.workspace), apply=True)
        self.assertEqual((result.retired, result.deferred, result.failures), (1, 1, []))
        self.assertTrue((busy / ("1" * 32)).is_dir())
        self.assertFalse((self.host_root / ("1" * 32)).exists())


if __name__ == "__main__":
    unittest.main()
