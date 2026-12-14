"""Exercise agent-reviewed development evidence retention in temporary homes."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from scripts import archive_development as archive


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(archive, "_mounts", return_value={"/": "ext4"}))
        self.busy = self.enterContext(patch.object(archive, "process_uses_path", return_value=False))
        self.disk = self.enterContext(patch.object(archive.shutil, "disk_usage", return_value=SimpleNamespace(free=10**11)))
        self.root = self.home / ".local/state/game-testing/evidence/QA-R001"
        self.root.mkdir(parents=True)
        self.plan = {"notes": "Exercise the new menu", "files": {}}
        for name, action in (("menu.png", "highlight"), ("report.md", "archive"), ("frame.png", "discard")):
            path = self.root / name
            path.write_bytes(name.encode())
            old = time.time() - archive.AGE - 60
            os.utime(path, (old, old))
            self.plan["files"][str(path.relative_to(self.home))] = action

    def preview(self):
        return archive.maintain(self.home, self.plan)["preview"]

    def test_preview_verified_apply_and_replay(self):
        token = self.preview()
        self.assertFalse((self.home / "Archives").exists())
        other = self.root / "other.png"
        other.touch()
        result = archive.maintain(self.home, self.plan, apply=token)
        path = Path(result["archive"])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with zipfile.ZipFile(path) as bundle:
            self.assertEqual(bundle.read("README.md").decode(), self.plan["notes"])
            self.assertEqual(len(json.loads(bundle.read("manifest.json"))), 3)
            for name, action in self.plan["files"].items():
                self.assertFalse((self.home / name).exists())
                if action != "discard":
                    self.assertEqual(bundle.read(action + "/" + name), Path(name).name.encode())
            self.assertFalse(any(n.endswith("frame.png") for n in bundle.namelist()))
        self.assertTrue(other.exists())
        with self.assertRaises(FileNotFoundError):
            archive.maintain(self.home, self.plan, apply=token)

    def test_corrupt_readback_and_no_space_leave_all_sources(self):
        token = self.preview()
        with patch.object(archive.zipfile.ZipFile, "read", return_value=b"{}"):
            with self.assertRaisesRegex(ValueError, "mismatch"):
                archive.maintain(self.home, self.plan, apply=token)
        self.disk.return_value.free = 0
        with self.assertRaisesRegex(ValueError, "space"):
            archive.maintain(self.home, self.plan, apply=token)
        self.assertEqual(len(list(self.root.iterdir())), 3)
        self.assertFalse(list(self.home.rglob("*.zip")))

    def test_plan_drift_and_active_or_recent_evidence(self):
        token = self.preview()
        self.plan["notes"] += " revised"
        with self.assertRaisesRegex(ValueError, "changed"):
            archive.maintain(self.home, self.plan, apply=token)
        self.busy.return_value = True
        with self.assertRaisesRegex(ValueError, "in use"):
            self.preview()
        self.busy.return_value = False
        (self.root / "frame.png").touch()
        with self.assertRaisesRegex(ValueError, "recent"):
            self.preview()

    def test_change_during_verification_stops_publication(self):
        token = self.preview()
        write = archive._write

        def replace(*args):
            write(*args)
            (self.root / "frame.png").write_bytes(b"replacement")

        with patch.object(archive, "_write", side_effect=replace), self.assertRaises(ValueError):
            archive.maintain(self.home, self.plan, apply=token)
        self.assertEqual(len(list(self.root.iterdir())), 3)
        self.assertFalse(list(self.home.rglob("*.zip")))

    def test_reject_links_and_unreviewed_batches(self):
        name = str((self.root / "menu.png").relative_to(self.home))
        self.plan["files"][name] = "archive"
        with self.assertRaisesRegex(ValueError, "highlight"):
            self.preview()
        self.plan["files"][name] = "highlight"
        (self.root / "menu.png").unlink()
        (self.root / "menu.png").symlink_to("frame.png")
        with self.assertRaisesRegex(ValueError, "linked"):
            self.preview()

    def test_scope_and_protected_names(self):
        group = "repos/example/local-artifacts/projects/2026-02-01-demo"
        self.assertEqual(archive._group(group + "/captures/a.png"), Path(group))
        self.assertEqual(archive._group("Pictures/basaltwater/desktop-1234567890123456789-1234abcd.png"),
                         Path("Pictures/basaltwater"))
        for name in ("../a.png", "/tmp/a.png", "Pictures/personal.png", group + "/src/a.png",
                     group + "/captures/../a.png", group + "/reports/handoff.md", group + "/tmp/a.py",
                     group + "/captures/.git/a.png", group + "/captures/findings/a.png"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                archive._group(name)

    def test_tracked_project_files_block_cleanup(self):
        name = "repos/example/local-artifacts/projects/2026-02-01-demo/captures/a.png"
        target = self.home / name
        target.parent.mkdir(parents=True)
        (self.root / "menu.png").rename(target)
        self.plan["files"] = {name: "highlight"}
        with patch.object(archive.subprocess, "run", return_value=SimpleNamespace(stdout=b"tracked", stderr=b"")):
            with self.assertRaisesRegex(ValueError, "untracked"):
                self.preview()

    def test_generated_texture_requires_exact_layout_and_size(self):
        group = "repos/example/local-artifacts/projects/2026-02-01-demo"
        cache = group + "/tmp/profile/cache/material-textures/256-2.rgba"
        frame = group + "/captures/menu.png"
        self.plan["files"] = {frame: "highlight", cache: "discard"}
        old = time.time() - archive.AGE - 60
        for name in (cache, frame):
            path = self.home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fixture")
            os.utime(path, (old, old))
        with self.assertRaisesRegex(ValueError, "texture"):
            self.preview()
        os.truncate(self.home / cache, 256 * 256 * 4 + 36)
        os.utime(self.home / cache, (old, old))
        with patch.object(archive.subprocess, "run", return_value=SimpleNamespace(stdout=b"", stderr=b"")):
            self.assertEqual(len(self.preview()), 64)
        with self.assertRaises(ValueError):
            archive._group(group + "/captures/256-2.rgba")
