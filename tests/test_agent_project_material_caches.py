"""Exercise the Antistatic cache policy without using the desktop's projects."""

from __future__ import annotations

from datetime import date
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from scripts import cleanup_project_material_caches as cleanup


class ProjectMaterialCacheTests(unittest.TestCase):
    def setUp(self):
        # The cleanup refuses projects that a group can write to.
        self.addCleanup(os.umask, os.umask(0o022))
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = "repos/example/local-artifacts/projects"
        self.project = self.home / self.root / "2026-01-02-example"
        self.cache = self.project / "runner/.user-data/antistatic/cache/material-textures"
        self.cache.mkdir(parents=True)
        self.record = self.cache / "256.detail"
        self.record.write_bytes(b"0" * cleanup.DETAIL[256])
        self.archive = self.home / "Archives/development"
        self.archive.mkdir(parents=True, mode=0o700)
        self.now = time.time()
        self.old = self.now - cleanup.AGE - 10
        self.age(self.record, self.cache)
        self.busy = self.enterContext(patch.object(cleanup, "process_uses_path", return_value=False))
        self.tracked = self.enterContext(patch.object(cleanup, "_tracked_or_unknown", return_value=False))
        self.enterContext(patch.object(cleanup, "_mounts", return_value={"/": "ext4"}))

    def age(self, *paths):
        for p in paths:
            os.utime(p, (self.old, self.old))

    def run_cleanup(self, token=None, skip=()):
        return cleanup.maintain(self.home, self.root, date(2026, 1, 1), set(skip), token)

    def test_removes_only_recognized_cache_and_journals_it(self):
        config = self.cache.parent.parent / "settings.json"
        config.write_text("{}")
        unknown = self.cache / "unknown.detail"
        unknown.write_bytes(b"x")
        self.age(unknown, self.cache)
        preview = self.run_cleanup()
        self.assertTrue(self.record.exists())
        self.assertFalse(list(self.archive.iterdir()))
        result = self.run_cleanup(preview["preview"])
        self.assertEqual(result["removed"], 1)
        self.assertFalse(self.record.exists())
        self.assertTrue(config.exists())
        self.assertTrue(unknown.exists())
        receipt = Path(result["receipt"])
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(receipt.read_text().splitlines()[1])["removed"],
                         str(self.record.relative_to(self.home)))

    def test_recent_peer_or_active_or_tracked_project_defers(self):
        self.busy.return_value = True
        self.assertEqual(self.run_cleanup()["files"], 0)
        self.busy.return_value = False
        self.tracked.return_value = True
        self.assertEqual(self.run_cleanup()["files"], 0)
        self.tracked.return_value = False
        (self.cache / "upload.tmp").touch()
        self.age(self.cache)
        self.assertEqual(self.run_cleanup()["files"], 0)

    def test_links_nested_repositories_and_exclusions_are_preserved(self):
        self.assertEqual(self.run_cleanup(skip=[self.project.name])["files"], 0)
        (self.project / "wine-drive").symlink_to("/")
        self.assertEqual(self.run_cleanup()["files"], 1)
        alias = self.project / "cache-alias"
        alias.symlink_to(self.cache)
        self.assertEqual(self.run_cleanup()["files"], 0)
        alias.unlink()
        os.link(self.record, alias)
        self.assertEqual(self.run_cleanup()["files"], 0)
        alias.unlink()
        (self.cache.parent.parent / ".git").mkdir()
        self.assertEqual(self.run_cleanup()["files"], 0)

    def test_changed_preview_token_leaves_file(self):
        token = self.run_cleanup()["preview"]
        # A rewrite within one clock tick can keep the change time, so move the modification time.
        os.utime(self.record, (self.old - 1, self.old - 1))
        with self.assertRaisesRegex(ValueError, "changed"):
            self.run_cleanup(token)
        self.assertTrue(self.record.exists())

    def test_known_record_shapes(self):
        self.assertTrue(cleanup._cache_record("512-31.rgba", 512 ** 2 * 4 + 36))
        self.assertTrue(cleanup._cache_record("1024-11.zst", 1024))
        for name, size in (("512-32.rgba", 512 ** 2 * 4 + 36), ("1024-12.zst", 1024),
                           ("256.detail", 576035), ("256-3.zst", 36)):
            self.assertFalse(cleanup._cache_record(name, size))
