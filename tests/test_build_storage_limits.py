"""Shared build stores on a filesystem that runs out of bytes or inodes.

One request must never leave a record that blocks other applications, and the
same request must work again after an operator frees space.
"""

from __future__ import annotations

import errno
from io import BytesIO
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from lib.builds.inputs import BuildInputStore
from lib.builds.jobs import BuildJobStore
from lib.builds.target_artifacts import BuildTargetArtifactStore
from tests import test_build_inputs, test_build_target_artifacts
from tests.limited_storage import limited_filesystem, nearly_full, outcomes

FULL = OSError(errno.ENOSPC, "No space left on device")


class TestBuildStorageLimits(unittest.TestCase):
    def assert_recoverable(self, scenario):
        rows = outcomes(self, __name__, scenario)
        self.assertTrue({row["full"] for row in rows} >= {"ok", "OSError"}, "The sweep must cross capacity")
        for row in rows:
            with self.subTest(**row):
                self.assertIn(row["full"], {"ok", "OSError"})
                self.assertEqual((row["same"], row["other"]), ("ok", "ok"))

    def test_target_bundle_can_stage_again_after_space_returns(self):
        self.assert_recoverable("bundle")

    def test_target_bundle_replay_never_blocks_the_store(self):
        self.assert_recoverable("replay")

    def test_builder_input_can_upload_again_after_space_returns(self):
        self.assert_recoverable("input")


class TestTargetStorageRecovery(unittest.TestCase):
    """The same outcomes with injected errors, for hosts without namespaces."""

    def setUp(self):
        fixture = test_build_target_artifacts.BuildTargetArtifactStoreTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.store, self.staging_root = fixture.store, fixture.staging_root
        self.reserve, self.stage = fixture.reserve, fixture.stage

    def names(self, record):
        return sorted(path.name.partition(".")[2] for path in self.staging_root.glob(record["operation_id"] + ".*"))

    def test_shortage_in_each_step_withdraws_only_the_unacknowledged_stage(self):
        kept = self.reserve(application="first")
        self.stage(kept, application="first")
        steps = {
            "intent": patch("lib.builds.target_artifacts.create_file_durable", side_effect=FULL),
            "upload": patch("lib.builds.target_artifacts._write_all", side_effect=FULL),
            "verification": patch("lib.builds.target_artifacts.unpack_artifact", side_effect=FULL),
            "publication": patch.object(self.store, "_create_ready", side_effect=FULL),
        }
        for step, failure in steps.items():
            with self.subTest(step=step):
                record = self.reserve()
                with failure, self.assertRaises(OSError):
                    self.stage(record)
                self.assertEqual(self.names(record), [])
                self.assertEqual(self.names(kept), ["bundle", "intent.json", "ready"])
                self.assertEqual(self.stage(record)["operation_id"], record["operation_id"])

    def test_replay_scratch_left_by_a_killed_process_does_not_block_other_applications(self):
        record = self.reserve()
        self.stage(record)
        stale = self.staging_root / (record["operation_id"] + ".verify")
        stale.mkdir(mode=0o700)
        (stale / "partial").write_text("copy")
        self.stage(self.reserve(application="other"), application="other")
        self.assertTrue(stale.exists())
        self.stage(record, source=None)
        self.assertFalse(stale.exists())
        stale.mkdir(mode=0o700)
        revision = self.store.retire_bundle(record["operation_id"])["revision"]
        self.assertEqual(self.store.retire_bundle(record["operation_id"], expected_revision=revision)["status"], "retired")
        self.assertEqual(self.names(record), ["intent.json", "ready", "retired", "retiring"])

    def test_failed_replay_removes_its_scratch_and_keeps_the_bundle(self):
        record = self.reserve()
        self.stage(record)
        with patch("lib.builds.target_artifacts.unpack_artifact", side_effect=ValueError("unexpected content")):
            with self.assertRaisesRegex(ValueError, "unexpected content"):
                self.stage(record, source=None)
        self.assertEqual(self.names(record), ["bundle", "intent.json", "ready"])


def _attempt(call) -> str:
    try:
        call()
    except Exception as error:
        return "OSError" if isinstance(error, OSError) and error.errno == errno.ENOSPC else f"{type(error).__name__}: {error}"
    return "ok"


def _target(mount: Path, resource: str, free: int, *, replay: bool) -> dict:
    case = test_build_target_artifacts.BuildTargetArtifactStoreTests()
    case.setUp()
    try:
        root = mount / "store"
        root.mkdir(mode=0o700)
        store = BuildTargetArtifactStore(root)
        case.stage(case.reserve(application="first"), application="first", store=store)
        record = case.reserve()
        if replay:
            case.stage(record, store=store)
        with nearly_full(mount, resource, free):
            full = _attempt(lambda: case.stage(record, store=store))
        return {"full": full, "same": _attempt(lambda: case.stage(record, store=store)),
                "other": _attempt(lambda: case.stage(case.reserve(application="other"),
                                                     application="other", store=store))}
    finally:
        case.doCleanups()


def _input(mount: Path, resource: str, free: int) -> dict:
    root = mount / "inputs"
    root.mkdir(mode=0o700)
    store, jobs = BuildInputStore(root), BuildJobStore(mount / "jobs.json")
    payload = b"pinned source\n" * 1000

    def admit(digit: str) -> dict:
        return store.admit(test_build_inputs.build_request(digit * 32, payload), owner="controller", source=BytesIO(payload),
                           source_size=len(payload), jobs=jobs)

    admit("a")
    with nearly_full(mount, resource, free):
        full = _attempt(lambda: admit("b"))
    return {"full": full, "same": _attempt(lambda: admit("b")), "other": _attempt(lambda: admit("c"))}


def limited_storage_rows(scenario: str) -> list[dict]:
    os.umask(0o077)
    rows = []
    for resource in ("bytes", "inodes"):
        for free in range(0, 12):
            with limited_filesystem("size=256k,nr_inodes=200,mode=700") as mount:
                row = (_input(mount, resource, free) if scenario == "input"
                       else _target(mount, resource, free, replay=scenario == "replay"))
            rows.append({"resource": resource, "free": free} | row)
    return rows
