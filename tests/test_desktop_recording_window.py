"""Offline recording intervals and recovery, using the native recorder format."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from copy import deepcopy
import hashlib
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from desktop import evidence, png_regions
from lib import desktop_cli
from lib.atomic_io import write_json_atomic


class RecordingWindowTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(evidence, "_directory", return_value=self.root))
        self.enterContext(patch.object(evidence, "revision", return_value={}))
        self.enterContext(patch.object(evidence, "clock", return_value={"boot_id": "boot", "monotonic_scope": "linux-boot"}))
        self.now = 10
        self.enterContext(patch.object(evidence, "stamp", side_effect=lambda: {"monotonic_ns": self.now * 10**6}))
        self.recorder = evidence.Recorder(str(self.root), "private-generation")
        self.events = self.recorder.data["events"]
        self.marker = None
        self.parser = argparse.ArgumentParser()
        desktop_cli.add_desktop_subparser(self.parser.add_subparsers())

    def capture(self, name, time):
        path = self.root / (name + ".png")
        pixels = bytes((time, 0, 0))
        path.write_bytes(png_regions.encode(1, 1, pixels))
        path.chmod(0o600)
        self.observation = "private-observation-" + name
        result = {"generation": "private-generation", "control_revision": "private-grant",
                  "observation_id": self.observation, "output": str(path),
                  "artifact_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                  "pixel_sha256": hashlib.sha256(pixels).hexdigest(), "frame_received_monotonic_ns": time * 10**6,
                  "last_input": deepcopy(self.marker), "evidence_capacity": self.recorder.capacity()}
        self.now = time + 1
        self.recorder.event({"action": "screenshot", "output": str(path),
                             "related_input_id": self.marker and self.marker["input_id"]}, result)
        receipt = path.with_suffix(".json")
        write_json_atomic(str(receipt), {**result, "ok": True, "evidence_capacity": self.recorder.capacity()})
        return receipt

    def input(self, time, kind="click"):
        self.marker = {"generation": "private-generation", "input_delivery": "completed",
                       "input_id": f"private-input-{time}", "observation_id": self.observation,
                       "input_dispatch_monotonic_ns": time * 10**6, "input_completed_monotonic_ns": (time + 1) * 10**6}
        self.now = time + 2
        self.recorder.event({"action": "input", "kind": kind, **self.marker}, self.marker)
        return {**self.marker, "ok": True, "evidence_capacity": self.recorder.capacity()}

    def finish(self):
        self.now = 100
        self.recorder.finish({})
        self.recorder.data["finalized"] = True
        self.recorder.save()

    def check(self, *flags, status=0, before="before.json", after="after.json"):
        args = self.parser.parse_args(["desktop", "evidence", "window", str(self.recorder.path),
                                       str(self.root / before), str(self.root / after), *map(str, flags), "--json"])
        with redirect_stdout(out := StringIO()):
            code = desktop_cli.run_desktop_command(args)
        self.assertEqual(code, status, out.getvalue())
        self.assertNotIn(str(self.root), out.getvalue())
        self.assertNotIn("private-", out.getvalue())
        reply = json.loads(out.getvalue())
        self.assertEqual(reply["schema_version"], 1)
        self.assertIs(reply["ok"], status == 0)
        if status == 2:
            self.assertEqual(reply["issue"], "invalid_input")
            self.assertNotIn("no_recorded_input", reply)
        return reply

    def test_empty_interval_ignores_other_inputs_and_checks_every_selected_frame(self):
        self.capture("earlier", 12)
        self.input(15)
        self.capture("before", 20)
        self.capture("middle", 25)
        self.capture("after", 40)
        self.input(50)
        self.finish()
        original = self.recorder.path.read_bytes()
        report = self.check("--expect-no-input")
        self.assertTrue(report["no_recorded_input"])
        self.assertEqual(report["receipt_sha256"]["recording"], hashlib.sha256(original).hexdigest())
        self.assertEqual(report["duration_ms"], 20)
        self.assertEqual([f["offset_ms"] for f in report["frames"]], [0, 5, 20])
        self.assertEqual(self.recorder.path.read_bytes(), original)
        (self.root / "middle.png").write_bytes(b"changed")
        self.assertIn("event 3", self.check(status=2)["error"])

    def test_intervening_input_is_a_valid_measurement_even_when_unexpected(self):
        self.capture("before", 20)
        self.input(30, "key")
        self.capture("middle", 40)
        self.input(44, "private-kind")
        self.capture("after", 50)
        self.finish()
        report = self.check("--expect-no-input", status=1)
        self.assertEqual(report["issue"], "intervening_input")
        self.assertFalse(report["no_recorded_input"])
        self.assertEqual(report["inputs"], [{"event": 1, "kind": "key", "dispatch_ms": 10, "completed_ms": 11},
                                            {"event": 3, "kind": "other", "dispatch_ms": 24, "completed_ms": 25}])
        self.assertEqual(report["inputs"], self.check()["inputs"])

    def test_delivery_and_process_wait_are_distinct_even_when_a_reply_is_missing(self):
        self.capture("source", 12)
        receipt = self.input(15)
        self.capture("passive", 20)
        self.capture("before", 25)
        self.input(30, "drag")
        self.capture("after", 40)
        self.finish()
        path = self.root / "input.json"
        for timeout in (False, True):
            if timeout:
                receipt.update(ok=False, stage="post_input_process_observation", reason="process-observation-failed",
                               process_observation={"wait_timed_out": True}, error="private-error")
            write_json_atomic(str(path), receipt)
            report = self.check("--from-input", path)
            self.assertEqual(report["from_input"], {"event": 1, "process_wait_timed_out": timeout})
            self.assertEqual(report["receipt_sha256"]["from_input"], hashlib.sha256(path.read_bytes()).hexdigest())
            self.assertEqual(report["duration_ms"], 15)
            self.assertEqual([frame["since_input_completed_ms"] for frame in report["frames"]], [9, 24])
        path.unlink()
        self.check("--from-input", path, status=2)
        recovered = self.check("--from-input-event", 1)
        self.assertNotIn("from_input", recovered["receipt_sha256"])
        self.assertEqual(recovered["frames"], report["frames"])
        self.assertEqual(recovered["from_input"], {"event": 1, "source": "journal", "input_delivery": "completed",
                                                   "process_wait_timed_out": None})
        self.check("--from-input-event", 4, status=2)

    def test_origin_must_match_the_last_completed_input_in_the_segment(self):
        self.capture("source", 12)
        old = self.input(15)
        self.capture("another", 20)
        receipt = self.input(25)
        self.capture("before", 30)
        self.capture("after", 40)
        self.finish()
        path = self.root / "input.json"
        self.check("--from-input-event", 1, status=2)
        for change in (old, {"generation": "other"}, {"observation_id": "other"}, {"input_id": "wrong"},
                       {"input_delivery": "unknown"}, {"input_completed_monotonic_ns": 27_000_000},
                       {"completion_unknown": True}, {"process_observation": {"wait_timed_out": True}},
                       {"evidence_capacity": dict(receipt["evidence_capacity"], artifact="elsewhere")},
                       {"ok": False, "stage": "post_input_process_observation", "reason": "process-observation-failed",
                        "process_observation": {"wait_timed_out": False}}):
            with self.subTest(fields=list(change)):
                write_json_atomic(str(path), {**receipt, **change})
                self.check("--from-input", path, status=2)

    def test_rotated_recording_preserves_marker_but_cannot_claim_previous_input(self):
        self.marker = {"generation": "private-generation", "input_id": "private-old", "input_delivery": "completed",
                       "observation_id": "previous", "input_dispatch_monotonic_ns": 100, "input_completed_monotonic_ns": 200}
        self.capture("before", 20)
        self.capture("after", 40)
        self.finish()
        self.assertTrue(self.check()["no_recorded_input"])
        self.check("--from-input-event", 0, status=2)
        self.recorder.data["started_monotonic_ns"] = 150
        self.recorder.save()
        self.check(status=2)

    def test_retained_copy_is_explicit_and_cannot_mask_an_unsafe_or_changed_original(self):
        self.capture("before", 20)
        self.capture("middle", 30)
        self.capture("after", 40)
        self.finish()
        original = self.root / "middle.png"
        copy = self.root / "copy.png"
        flags = ["--retained", 1, copy]
        self.assertEqual(self.check(*flags)["retained_events"], [])
        original.rename(copy)
        self.check(status=2)
        self.assertEqual(self.check(*flags)["retained_events"], [1])
        self.check(*flags, *flags, status=2)
        self.check("--retained", 3, copy, status=2)
        self.check("--retained", "bad", copy, status=2)
        for target in (copy, self.root / "missing.png"):
            original.symlink_to(target)
            self.check(*flags, status=2)
            original.unlink()
        original.write_bytes(b"modified")
        original.chmod(0o600)
        self.check(*flags, status=2)
        original.unlink()
        copy.write_bytes(b"changed")
        self.check(*flags, status=2)
        copy.unlink()
        copy.symlink_to(self.root / "after.png")
        self.check(*flags, status=2)

    def test_corrupt_order_or_uncertainty_never_establishes_absence(self):
        self.capture("before", 20)
        self.input(30)
        self.capture("middle", 35)
        self.capture("after", 40)
        self.finish()
        data = self.recorder.data
        middle = self.events[2]["result"]
        for target, key, value in (
            (data, "finalized", False), (data, "events_truncated", True), (data, "recording_end_reason", "disconnect"),
            (data, "schema_version", True), (data, "finished_monotonic_ns", 39_000_000),
            (self.events[1], "action", "unknown"), (self.events[1], "outcome", "uncertain"),
            (self.events[1]["result"], "input_delivery", "unknown"), (self.events[1]["result"], "input_id", "changed"),
            (self.events[1]["result"], "input_dispatch_monotonic_ns", 10),
            (self.events[2], "related_input_id", None), (middle, "last_input", None),
            (middle, "generation", "different"), (middle, "control_revision", "other"),
            (middle, "frame_received_monotonic_ns", True), (middle, "observation_id", "private-observation-before"),
            (middle["evidence_capacity"], "events", 3), (middle["evidence_capacity"], "events_truncated", True),
        ):
            with self.subTest(key=key), patch.dict(target, {key: value}):
                self.recorder.save()
                self.check(status=2)
        self.events.pop(1)
        self.recorder.save()
        self.check(status=2)

    def test_receipts_cannot_substitute_another_recording_or_frame(self):
        first = self.capture("before", 20)
        self.capture("after", 40)
        self.finish()
        self.check(after="before.json", status=2)
        self.check(before="after.json", after="before.json", status=2)
        data = json.loads(first.read_bytes())
        for change in ({"ok": False}, {"pixel_sha256": "bad"}, {"observation_id": "unknown"},
                       {"evidence_capacity": dict(data["evidence_capacity"], events=True)},
                       {"evidence_capacity": dict(data["evidence_capacity"], artifact="other.json")}):
            write_json_atomic(str(first), {**data, **change})
            self.check(status=2)
        first.write_text('{"private-key":1, "private-key":2}')
        self.check(status=2)
