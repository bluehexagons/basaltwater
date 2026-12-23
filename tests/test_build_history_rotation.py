"""Exercise live admission, archived replay and interrupted worker rotation."""

from __future__ import annotations

import hashlib
from io import BytesIO
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from lib.builds.artifacts import MAGIC
from lib.builds.capacity import inspect_build_capacity
from lib.builds.inputs import BuildInputStore
from lib.builds.jobs import BuildJobStore
from lib.builds.payloads import payload_lease
from lib.builds.protocol import encode_document
from lib.builds.retention import HISTORY_RETENTION_SECONDS, BuildRetentionStore
from tests.test_build_host_service import build_artifact
from tests.test_build_inputs import CountingStream, build_request


class BuildHistoryRotationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.roots = {name: Path(temporary.name) / name for name in
                      ("inputs", "state", "logs", "artifacts", "scratch")}
        for path in self.roots.values():
            path.mkdir(mode=0o700)
        self.now = 1000.0
        self.payload = b"pinned inputs"
        self.old = build_request("a" * 32, self.payload)
        self.new = build_request("b" * 32, self.payload)
        self.config = {"roots": {name: str(path) for name, path in self.roots.items()},
                       "max_records": 1, "max_bytes": 64 * 1024**3}
        for module in ("lib.builds.capacity", "lib.builds.retention"):
            guard = patch(f"{module}._require_root")
            guard.start()
            self.addCleanup(guard.stop)
        self.reopen()

    def reopen(self):
        self.jobs = BuildJobStore(self.roots["state"] / "jobs.json", clock=lambda: self.now)
        self.inputs = BuildInputStore(self.roots["inputs"], max_records=1)
        self.retention = BuildRetentionStore(inputs=self.inputs, jobs=self.jobs,
                                             logs_root=str(self.roots["logs"]),
                                             artifacts_root=str(self.roots["artifacts"]),
                                             scratch_root=str(self.roots["scratch"]))

    def admit(self, request, *, owner="controller", source=None):
        return self.inputs.admit(request, owner=owner, source=source or BytesIO(self.payload),
                                 source_size=len(self.payload), jobs=self.jobs)

    def rotate(self):
        with patch("lib.builds.retention.time.time", return_value=self.now):
            self.retention.rotate_expired()

    def capacity(self):
        return inspect_build_capacity(self.config, request_id=self.old["request_id"])

    def test_successful_rotation_releases_slots_and_bytes_but_replays_exact_receipt(self):
        identifier = self.old["request_id"]
        self.admit(self.old)
        artifact = build_artifact(self.old, digest="0" * 64, size=1)
        descriptor = encode_document(artifact["descriptor"])
        bundle = MAGIC + len(descriptor).to_bytes(8, "big") + descriptor
        artifact.update(sha256=hashlib.sha256(bundle).hexdigest(), size=len(bundle))
        for root, suffix, content in (("artifacts", ".bundle", bundle), ("logs", ".log", b"private log")):
            path = self.roots[root] / (identifier + suffix)
            path.write_bytes(content)
            path.chmod(0o600)
        with self.jobs.worker() as worker:
            self.assertEqual(worker.claim()["request_id"], identifier)
            receipt = worker.finish(identifier, outcome="succeeded", artifact=artifact, work_stopped=True)
        with self.assertRaisesRegex(ValueError, "store is full"):
            self.admit(self.new)
        self.now += HISTORY_RETENTION_SECONDS - 1
        self.rotate()
        self.assertEqual(self.capacity()["inputs"]["retained_slots"], 1)

        self.now += 1
        with payload_lease(self.jobs, identifier, exclusive=False):
            self.rotate()
            self.assertEqual(self.capacity()["inputs"]["retained_slots"], 1)
        self.rotate()
        self.reopen()
        report = self.capacity()
        self.assertEqual(report["inputs"]["retained_slots"], 0)
        self.assertEqual(report["inputs"]["current_charge_bytes"], 0)
        self.assertEqual(report["jobs"]["replay_records"], 0)
        self.assertEqual(report["jobs"]["archived_records"], 1)
        self.assertEqual(report["request"], {"request_id": identifier, "input_retained": True, "job_retained": True})
        for name in ("artifacts", "logs"):
            self.assertEqual(list(self.roots[name].iterdir()), [])
        self.assertEqual(self.admit(self.new)["sequence"], 2)
        self.assertEqual(self.admit(self.old), receipt)
        self.assertEqual(self.jobs.status(identifier, owner="controller"), receipt)
        self.assertEqual(self.jobs.cancel(identifier, owner="controller"), receipt)
        self.assertEqual(self.jobs.submit(self.old, owner="controller"), receipt)
        stream = CountingStream(self.payload)
        with self.assertRaises(PermissionError):
            self.admit(self.old, owner="other", source=stream)
        with self.assertRaisesRegex(ValueError, "different inputs"):
            self.admit({**self.old, "project": "changed"}, source=stream)
        self.assertEqual(stream.read_calls, 0)
        second_receipt = self.jobs.cancel(self.new["request_id"], owner="controller")
        self.now += HISTORY_RETENTION_SECONDS
        self.rotate()
        self.assertEqual(self.capacity()["jobs"]["archived_records"], 2)
        self.assertEqual(self.admit(self.new), second_receipt)
        self.assertEqual(self.admit(self.old), receipt)
        third = build_request("c" * 32, self.payload)
        self.assertEqual(self.admit(third)["sequence"], 3)

    def test_restart_finishes_rotation_after_archive_and_before_input_removal(self):
        identifier = self.old["request_id"]
        self.admit(self.old)
        receipt = self.jobs.cancel(identifier, owner="controller")
        self.now += HISTORY_RETENTION_SECONDS
        unlink = os.unlink

        def fail_input_removal(name, **kwargs):
            if name == identifier + ".upload.json":
                raise OSError("interrupted after archive commit")
            return unlink(name, **kwargs)

        with patch("lib.builds.retention.os.unlink", side_effect=fail_input_removal):
            self.rotate()
        self.reopen()
        report = self.capacity()
        self.assertEqual(report["inputs"]["retained_slots"], 1)
        self.assertEqual(report["jobs"]["archived_records"], 1)
        self.assertEqual(self.admit(self.old), receipt)
        self.rotate()
        self.assertEqual(self.capacity()["inputs"]["retained_slots"], 0)
        self.assertEqual(self.capacity()["jobs"]["archived_records"], 1)
        self.assertIsNone(self.jobs.capacity_snapshot()[0]["rotation"])

    def test_archive_commit_can_be_retried_and_missing_archive_fails_closed(self):
        identifier = self.old["request_id"]
        self.admit(self.old)
        receipt = self.jobs.cancel(identifier, owner="controller")
        self.now += HISTORY_RETENTION_SECONDS
        save = self.jobs._save
        temporary = self.roots["state"] / self.jobs.rotation_temp_name

        def lose_ledger_write(directory, state, **options):
            if state["schema"] == 2:
                temporary.write_bytes(b"interrupted ledger write")
                temporary.chmod(0o600)
                raise OSError("ledger write interrupted")
            save(directory, state, **options)

        with patch.object(self.jobs, "_save", side_effect=lose_ledger_write):
            self.rotate()
        self.reopen()
        self.assertEqual(self.admit(self.old), receipt)
        self.rotate()
        self.assertFalse(temporary.exists())
        self.assertEqual(self.capacity()["jobs"]["archived_records"], 1)
        (self.roots["state"] / self.jobs.archive_name).unlink()
        stream = CountingStream(self.payload)
        with self.assertRaisesRegex(ValueError, "archive is missing"):
            self.admit(self.old, source=stream)
        self.assertEqual(stream.read_calls, 0)
        with self.assertRaisesRegex(ValueError, "archive is missing"):
            self.jobs.status(identifier, owner="controller")

    def test_uncertain_job_keeps_its_evidence_after_retention_window(self):
        self.admit(self.old)
        with self.jobs.worker() as worker:
            worker.claim()
            worker.finish(self.old["request_id"], outcome="uncertain", work_stopped=True)
        self.now += HISTORY_RETENTION_SECONDS
        self.rotate()
        self.assertEqual(self.capacity()["inputs"]["retained_slots"], 1)
        self.assertFalse((self.roots["state"] / self.jobs.archive_name).exists())

    def test_older_archive_snapshot_cannot_reopen_a_rotated_request_id(self):
        self.admit(self.old)
        self.jobs.cancel(self.old["request_id"], owner="controller")
        self.now += HISTORY_RETENTION_SECONDS
        self.rotate()
        archive = self.roots["state"] / self.jobs.archive_name
        older = archive.read_bytes()
        self.admit(self.new)
        self.jobs.cancel(self.new["request_id"], owner="controller")
        self.now += HISTORY_RETENTION_SECONDS
        self.rotate()
        archive.write_bytes(older)
        with self.assertRaisesRegex(ValueError, "predates the live ledger"):
            self.admit(self.new)
        with self.assertRaisesRegex(ValueError, "evidence is unavailable or inconsistent"):
            self.capacity()
