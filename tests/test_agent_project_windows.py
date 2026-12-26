"""Synthetic Windows receipts and exact artifact checks."""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from lib.project_tests import windows, windows_worker as worker


class WindowsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.commit = "a" * 40
        self.archive = self.root / "ci.zip"
        self.scratch = self.root / "scratch"
        self.scratch.mkdir()

    def bundle(self, prefix="", extra=None):
        with zipfile.ZipFile(self.archive, "w") as archive:
            archive.writestr(prefix + "version", f"1.2 {self.commit} date")
            archive.writestr(prefix + "libusb-1.0.dll", "fixture")
            if extra:
                archive.writestr(extra, "fixture")
        return hashlib.sha256(self.archive.read_bytes()).hexdigest()

    def test_package_digest_paths_and_embedded_revision(self):
        digest = self.bundle()
        with self.assertRaisesRegex(ValueError, "digest"):
            worker.extract(self.archive, self.scratch, "0" * 64, self.commit, "1.2")
        self.assertEqual(list(self.scratch.iterdir()), [])
        with self.assertRaisesRegex(ValueError, "commit"):
            worker.extract(self.archive, self.scratch, digest, "b" * 40, "1.2")
        for i, filename in enumerate(("../escape", "C:/bad", "file:stream", "a\\bad", "con.txt")):
            with self.subTest(filename=filename), self.assertRaisesRegex(ValueError, "Unsafe"):
                worker.extract(self.archive, self.root / f"trial{i}", self.bundle(extra=filename), self.commit, "1.2")
        self.assertFalse((self.root / "escape").exists())

    def test_worker_uses_supervised_gate_smoke_and_exact_package(self):
        evidence = self.root / "artifacts" / "desktop-1"
        evidence.mkdir(parents=True)
        for name in ("first", "relaunch"):
            (evidence / (name + ".log")).write_text('Desktop renderer {"renderer":"fixture"} 800 600\n')
            (evidence / (name + ".png")).write_bytes(b"image")
        session = dict(ReadyState="ready", ProfileCleanup="removed", EvidencePath=str(self.root))
        calls = []

        def develop(*args, **kwargs):
            calls.append(args)
            if "--dry-run" in args:
                return {"ok": True, "Node": "node.exe"}
            if args[0] == "wait":
                return dict(ok=True, WaitState="completed", child_exit_code=0, job={"state": "succeeded"},
                            Receipt={"Id": args[1], "TestSession": session})
            return dict(ok=True, job={"id": "a" * 32})

        report = {}
        request = dict(commit=self.commit, project=str(self.root), artifact=str(self.archive), sha256=self.bundle("app/"))
        with patch.object(worker, "develop", develop), patch.object(worker, "verify", return_value={"version": "1.2"}):
            worker.execute(request, report, self.scratch)
        self.assertEqual(calls[1][:2], ("node", "test:windows"))
        self.assertIn("--test-session", calls[3])
        self.assertEqual(calls[5][-3:], ("--source", str(self.scratch / "app"), "--engine"))
        self.assertEqual(report["launches"]["first"]["renderer"]["renderer"], "fixture")
        self.assertEqual(report["sha256"], request["sha256"])
        self.assertEqual(list(report["tasks"]), ["gate", "desktop", "package"])
        with self.assertRaisesRegex(ValueError, "cleanup"):
            worker.desktop_evidence(dict(session, ProfileCleanup="pending"))

    def test_uncertain_terminal_status_keeps_task_identity(self):
        report = {"tasks": {}}
        job = {"id": "1" * 32, "state": "running"}
        with patch.object(worker, "develop", side_effect=[dict(ok=True, job=job), dict(ok=False, job=job)]):
            with self.assertRaisesRegex(RuntimeError, "status/logs"):
                worker.supervise(report, "gate", ["node"], 10)
        self.assertEqual(report["tasks"]["gate"]["id"], job["id"])

    def test_windows_validation_precedes_ssh_and_paths_are_data(self):
        args = argparse.Namespace(worker="qa-win", project=r"F:\Game & Tools", commit=self.commit,
                                  artifact=r"F:\Files\game.zip", sha256=None)
        with patch.object(windows.subprocess, "run") as ssh, patch.object(Path, "home", return_value=self.root):
            with self.assertRaises(ValueError):
                windows.dispatch_windows(args)
            args.sha256 = "4" * 64
            args.worker = "-bad"
            with self.assertRaises(ValueError):
                windows.dispatch_windows(args)
            ssh.assert_not_called()
            args.worker = "qa-win"
            ssh.return_value = subprocess.CompletedProcess([], 0, b'{"ok":true,"commit":"wrong"}')
            self.assertFalse(windows.dispatch_windows(args)["ok"])
            argv = ssh.call_args.args[0]
            self.assertNotIn("&", " ".join(argv))
            self.assertIn("-oStrictHostKeyChecking=yes", argv)
