"""CachyOS maintenance notifications use only the desktop user's saved targets."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
import zipfile
from unittest.mock import patch

from common.service_tools import cachyos_maintenance_notifications as notifications
from common.service_tools import cachyos_weekly_maintenance as weekly


class CachyOSNotificationTests(unittest.TestCase):
    def setUp(self):
        self.targets = [object()]
        self.saved = patch.object(notifications, "saved_targets", return_value=self.targets)
        self.saved.start()
        self.addCleanup(self.saved.stop)
        self.euid = patch.object(notifications.os, "geteuid", return_value=1000)
        self.euid.start()
        self.addCleanup(self.euid.stop)

    @patch.object(notifications, "send_notification_safe", return_value=True)
    def test_weekly_summary_includes_space_counts_warnings_pressure_and_failures(self, send):
        notifications.notify_weekly_summary({
            "reclaimed_bytes": 2048, "archive_count": 3, "free_bytes": 4096,
            "warnings": ["one warning"], "failures": ["one failure"], "disk_pressure": True,
        })
        args, kwargs = send.call_args
        self.assertEqual(args[0], self.targets)
        self.assertEqual(kwargs["status"], "error")
        self.assertEqual(kwargs["event_type"], "maintenance.cachyos.cleanup")
        self.assertIn("2,048 bytes", kwargs["message"])
        self.assertIn("3 package archives", kwargs["message"])
        self.assertIn("4,096 bytes", kwargs["message"])
        self.assertIn("Disk pressure remains", kwargs["details"])
        self.assertEqual(kwargs["data"]["failures"], ["one failure"])

    def test_root_cannot_load_user_targets(self):
        with patch.object(notifications.os, "geteuid", return_value=0), \
                patch.object(notifications, "saved_targets") as saved:
            with self.assertRaises(PermissionError):
                notifications.notify_weekly_summary({})
        saved.assert_not_called()

    def test_snapshot_counts_only_recent_hash_verified_evidence_archives(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            archive_dir = home / "Archives/development"
            archive_dir.mkdir(parents=True, mode=0o700)
            archive_dir.chmod(0o700)
            name = ".local/state/game-testing/evidence/QA-R003/result.txt"
            payload = b"verified report"
            manifest = {name: {"action": "archive", "sha256": hashlib.sha256(payload).hexdigest()}}
            with zipfile.ZipFile(archive_dir / "recent.zip", "w") as archive:
                archive.writestr("README.md", "reviewed")
                archive.writestr("manifest.json", json.dumps(manifest))
                archive.writestr(f"archive/{name}", payload)
            with zipfile.ZipFile(archive_dir / "invalid.zip", "w") as archive:
                archive.writestr("README.md", "reviewed")
                archive.writestr("manifest.json", json.dumps({name: {"action": "archive", "sha256": "0" * 64}}))
                archive.writestr(f"archive/{name}", payload)
            with patch.object(Path, "home", return_value=home):
                result = notifications.desktop_snapshot()
        self.assertEqual(result["development_archive_count"], 1)
        self.assertEqual(result["development_evidence_files"], 1)

    def test_weekly_separates_the_two_measurements_and_drops_privileges(self):
        account = SimpleNamespace(pw_uid=1000, pw_gid=1000, pw_name="human", pw_dir="/home/human")
        before = {"home_free_bytes": 1024}
        after = {"home_free_bytes": 2048, "development_archive_count": 1,
                 "development_archive_bytes": 900, "development_evidence_files": 3}
        package = SimpleNamespace(returncode=0, stdout=json.dumps({"reclaimed_bytes": 4096}))
        with tempfile.TemporaryDirectory() as root, patch.object(weekly, "ROOT", Path(root)), \
                patch.object(weekly.sys, "flags", SimpleNamespace(isolated=True)), \
                patch.object(weekly.os, "geteuid", return_value=0), \
                patch.object(weekly, "_safe_account", return_value=account), \
                patch.object(weekly, "_snapshot", side_effect=[before, after, {"home_free_bytes": 6144}]), \
                patch.object(weekly, "run_captured", return_value=package) as prune, \
                patch.object(weekly.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run:
            (Path(root) / ".compact-packages").touch()
            self.assertEqual(weekly.run_weekly("human"), 0)
            self.assertEqual(prune.call_args.args[0][-3:], ["--apply", "--json", "--compact"])
        command = run.call_args.args[0]
        self.assertEqual(command[0], "/usr/bin/setpriv")
        self.assertIn("--reuid=1000", command)
        self.assertIn("--no-new-privs", command)
        result = json.loads(run.call_args.kwargs["input"])
        self.assertEqual(result["user_reclaimed_bytes"], 1024)
        self.assertEqual(result["reclaimed_bytes"], 4096)
        self.assertEqual(result["remaining_home_free_bytes"], 6144)
        self.assertTrue(result["disk_pressure"])

    @patch.object(notifications, "send_notification_safe")
    def test_empty_saved_targets_do_not_send(self, send):
        with patch.object(notifications, "saved_targets", return_value=[]):
            self.assertTrue(notifications.notify_weekly_summary({}))
        send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
