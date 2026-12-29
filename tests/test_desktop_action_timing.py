"""Offline receipt linkage, timing boundaries and recovery after working-view cleanup."""

from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
import hashlib
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest

from desktop import action_timing
from lib import desktop_cli


class TimingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.first = self.root / "move-zzz"
        self.next = self.root / "click-aaa"
        self.index = self.root / "index.json"
        self.step(self.first, "before", "after", 1000)
        self.step(self.next, "after", "final", 2500)
        self.viewer = self.root / "viewer.json"
        self.write(self.viewer, {"source_action": "move-zzz/runner.json", "view": "move-zzz/preview.png",
                                 "crop": None, "bracket_before_monotonic_ns": "1750000000",
                                 "bracket_after_monotonic_ns": "1800000000", "viewer_elapsed_ms": 26})
        self.sample = {"id": "move", "first": "move-zzz/runner.json",
                       "next": "click-aaa/runner.json", "viewer": "viewer.json"}
        self.write(self.index, {"samples": [self.sample]})

    def write(self, path, value):
        path.write_text(json.dumps(value))

    def read(self, path):
        return json.loads(path.read_bytes())

    def update(self, path, **changes):
        self.write(path, {**self.read(path), **changes})

    def media(self, path, data):
        path.write_bytes(data)
        path.chmod(0o600)
        return {"output": path.name, "artifact_sha256": hashlib.sha256(data).hexdigest()}

    def step(self, directory, source, target, start):
        directory.mkdir()
        scope = {"generation": "session", "control_revision": "grant"}
        preview = {**self.media(directory / "preview.png", b"preview bytes"), "geometry": [256, 128]}
        receipt = {"input_delivery": "completed", "input_id": "private-" + source, "observation_id": source,
                   "generation": "session", "input_dispatch_monotonic_ns": start * 10**6,
                   "input_completed_monotonic_ns": (start + 120) * 10**6}
        frame = (start + 500) * 10**6
        observation = {**scope, **self.media(directory / "source.png", b"source bytes"), "last_input": receipt,
                       "observation_id": target, "preview": preview, "frame_received_monotonic_ns": frame}
        timing = {"capture_result_ready_monotonic_ns": frame + 40_000_000}
        self.write(directory / "map.json", dict(scope, ok=True, observation_id=source, input_sent=False))
        self.write(directory / "input.json", dict(receipt, ok=True, observation=observation, timing=timing))
        self.write(directory / "capture.json", dict(observation, ok=True))
        self.write(directory / "runner.json", {
            "ok": True, "delivery": "completed", "map": "map.json", "receipt": "input.json",
            "capture_receipt": "capture.json", "timing": timing, "view_verified": True,
            "preview": preview, "dispatch_monotonic_ns": start * 10**6, "frame_received_monotonic_ns": frame,
            "controller_timing": {"preview_ready_monotonic_ns": frame + 130_000_000,
                                  "relay_ready_monotonic_ns": frame + 155_000_000},
            "map_cli_timing": {"cli_started_monotonic_ns": (start - 150) * 10**6}})

    def audit(self, *, valid=True, session=False, **options):
        result = action_timing.timing(str(self.root if session else self.index), session=session, **options)
        self.assertIs(result["ok"], valid, result)
        self.assertNotIn(str(self.root), json.dumps(result))
        self.assertNotIn("private-", json.dumps(result))
        if not valid:
            self.assertEqual(result["issue"], "invalid_input")
            self.assertNotIn("samples", result)
        return result

    def test_cli_requires_clock_and_compares_native_and_controller_pairs(self):
        parser = argparse.ArgumentParser()
        desktop_cli.add_desktop_subparser(parser.add_subparsers())
        argv = ["desktop", "evidence", "timing", str(self.index), "--json"]
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(argv)
        native = {"id": "direct", "first_input": "move-zzz/input.json", "next_input": "click-aaa/input.json"}
        self.write(self.index, {"samples": [self.sample, native]})
        with redirect_stdout(output := StringIO()):
            self.assertEqual(desktop_cli.run_desktop_command(parser.parse_args(argv + ["--same-boot"])), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report["index_sha256"], hashlib.sha256(self.index.read_bytes()).hexdigest())
        metrics = report["samples"]["move"]
        self.assertEqual(report["samples"]["direct"], {
            "dispatch_to_input_complete_ms": 120, "input_complete_to_frame_received_ms": 380,
            "dispatch_to_frame_received_ms": 500, "frame_received_to_next_dispatch_ms": 1000})
        for key, value in report["samples"]["direct"].items():
            self.assertEqual(metrics[key], value)
        self.assertEqual(metrics["runner_ready_to_next_map_start_ms"], 720)
        self.assertEqual(metrics["next_map_start_to_dispatch_ms"], 150)
        self.assertEqual(metrics["viewer"], {
            "geometry": [256, 128], "crop": None, "wrapper_ms": 26, "bracket_ms": 50,
            "runner_ready_to_bracket_start_ms": 120, "bracket_end_to_next_map_start_ms": 550})
        self.update(self.next / "input.json", completion_unknown=True)
        with redirect_stdout(output := StringIO()):
            self.assertEqual(desktop_cli.run_desktop_command(parser.parse_args(argv + ["--same-boot"])), 2)
        self.assertNotIn("samples", json.loads(output.getvalue()))

    def test_fail_closed_on_conflicting_records_and_bad_chronology(self):
        for step, file, change in [
            (self.next, "input", {"input_delivery": "partial"}), (self.next, "map", {"input_sent": True}),
            (self.next, "map", {"control_revision": "other"}), (self.first, "input", {"generation": "changed"}),
            (self.next, "input", {"input_id": "private-before"}), (self.first, "capture", {"last_input": {}}),
            (self.first, "capture", {"preview": {}}), (self.first, "runner", {"dispatch_monotonic_ns": True}),
            (self.next, "runner", {"map_cli_timing": {"cli_started_monotonic_ns": 123}}),
            (self.root, "viewer", {"viewer_elapsed_ms": 52}), (self.root, "viewer", {"view": "other.png"}),
            (self.root, "viewer", {"bracket_after_monotonic_ns": "2350000001"}),
        ]:
            with self.subTest(change=change):
                path = step / f"{file}.json"
                before = path.read_bytes()
                self.update(path, **change)
                self.audit(valid=False)
                path.write_bytes(before)
        self.update(self.next / "input.json", observation_id="other")
        self.update(self.next / "map.json", observation_id="other")
        self.audit(valid=False)
        self.audit(session=True, valid=False)
        self.step(self.root / "other", "other", "final", 2500)
        for file in (self.root / "other").iterdir():
            file.replace(self.next / file.name)
        self.assertEqual(self.audit(session=True)["session"]["unlinked_neighbors"], ["move-zzz -> click-aaa"])

    def test_session_order_and_breaks(self):
        report = self.audit(session=True)
        self.assertEqual(report["session"], {"steps": 2, "pointer_steps": 2, "linked_pairs": 1, "unlinked_neighbors": []})
        self.assertIsNone(report["samples"]["move-zzz -> click-aaa"]["viewer"])
        step = self.root / "frame-new"
        step.mkdir()
        self.audit(session=True, valid=False)
        self.write(step / "runner.json", {"capture_receipt": "capture.json", "ok": True,
                                          "frame_received_monotonic_ns": 2_000_000_000})
        self.write(step / "capture.json", {"observation_id": "new", "ok": True,
                                           "frame_received_monotonic_ns": 2_000_000_000})
        self.assertEqual(self.audit(session=True)["samples"], {})
        self.update(step / "capture.json", observation_id="after")
        self.audit(session=True, valid=False)

    def test_only_confirmed_expiry_without_dispatch_can_break_a_sequence(self):
        step = self.root / "click-refused"
        step.mkdir()
        refused = {"ok": False, "stage": "map_observation", "issue": "stale_observation",
                   "reason": "observation-expired", "effect": "none"}
        self.write(step / "map.json", refused)
        self.write(step / "runner.json", dict(
            refused, delivery="not dispatched", receipt="map.json", map_cli={"exit_code": 1},
            map_cli_timing={"cli_started_monotonic_ns": 1_800_000_000, "cli_returned_monotonic_ns": 1_900_000_000}))
        (step / "map.stderr").touch()
        (step / "map.exit").write_text("1\n")
        report = self.audit(session=True)
        self.assertEqual(report["session"]["expired_maps"], ["click-refused"])
        self.assertEqual(report["samples"], {})
        (step / "input.json").touch()
        self.audit(session=True, valid=False)
        (step / "input.json").unlink()
        self.update(step / "map.json", input_sent=True)
        self.audit(session=True, valid=False)

    def test_session_recognizes_keycode_text_scroll_refused_and_exit_observed_steps(self):
        for prefix, stamp in (("keycode-1", 1_600_000_000), ("text-1", 1_700_000_000), ("scroll-1", 1_800_000_000)):
            step = self.root / prefix
            step.mkdir()
            self.write(step / "runner.json", {
                "capture_receipt": "capture.json", "ok": True, "delivery": "completed",
                "frame_received_monotonic_ns": stamp,
            })
            self.write(step / "capture.json", {
                "observation_id": prefix, "ok": True, "frame_received_monotonic_ns": stamp,
            })
        refused = self.root / "frame-inactive"
        refused.mkdir()
        self.write(refused / "windows.json", {"ok": True, "active_window": "0x9"})
        self.write(refused / "runner.json", {
            "ok": False, "effect": "none", "issue": "window_not_active",
            "capture_receipt": None, "preview": None,
            "controller_timing": {"cli_started_monotonic_ns": 1_850_000_000, "cli_returned_monotonic_ns": 1_860_000_000},
        })
        server_refused = self.root / "frame-require-active"
        server_refused.mkdir()
        self.write(server_refused / "frame.json", {"ok": False, "issue": "window_not_active", "effect": "none"})
        self.write(server_refused / "runner.json", {
            "ok": False, "effect": "none", "issue": "window_not_active",
            "capture_receipt": None, "preview": None,
            "controller_timing": {"cli_started_monotonic_ns": 1_870_000_000, "cli_returned_monotonic_ns": 1_880_000_000},
        })
        quit_step = self.root / "click-quit"
        quit_step.mkdir()
        self.write(quit_step / "input.json", {
            "ok": True, "input_delivery": "completed", "input_completed_monotonic_ns": 3_100_000_000,
            "task_observation": {"task": "t1", "state": "succeeded", "ok": True},
        })
        self.write(quit_step / "runner.json", {
            "ok": True, "delivery": "completed", "capture_receipt": None, "preview": None,
            "receipt": "input.json",
        })
        report = self.audit(session=True)
        self.assertEqual(report["samples"], {})
        self.assertEqual(report["session"]["steps"], 8)
        self.assertEqual(report["session"]["refused_steps"], ["frame-inactive", "frame-require-active"])
        self.assertEqual(report["session"]["exit_observed_inputs"], ["click-quit"])

    def test_only_missing_originals_use_fixed_retained_copies(self):
        for name in ("source", "preview"):
            path = self.first / f"{name}.png"
            copy = path.with_name("retained-" + path.name)
            self.media(copy, path.read_bytes())
            path.write_bytes(b"changed")
            self.audit(use_retained=True, valid=False)
            path.unlink()
            for target in ("absent", copy):
                path.symlink_to(target)
                self.audit(use_retained=True, valid=False)
                path.unlink()
        self.audit(valid=False)
        self.assertEqual(self.audit(use_retained=True)["samples"]["move"]["retained_pngs"], ["source", "preview"])
        self.update(self.viewer, view="move-zzz/retained-preview.png")
        self.audit(use_retained=True, valid=False)

    def test_viewer_crop_and_unchanged_frame(self):
        self.media(self.root / "crop.png", b"crop")
        self.update(self.viewer, view="crop.png", crop=[10, 12, 30, 40])
        self.update(self.first / "runner.json", unchanged=True, relay={"format": "unchanged", "reason": "identical"})
        metrics = self.audit()["samples"]["move"]
        self.assertEqual(metrics["working_bytes"], 0)
        self.assertEqual(metrics["viewer"]["geometry"], [30, 40])
        self.update(self.viewer, crop=[250, 12, 30, 40])
        self.audit(valid=False)

    def test_invalid_selection_and_symlink_receipt(self):
        for samples in ([], [self.sample] * 2, [dict(self.sample, id="/private-path")], [None]):
            self.write(self.index, {"samples": samples})
            self.audit(valid=False)
        self.index.write_text('{"samples": [], "samples": []}')
        self.audit(valid=False)
        self.write(self.index, {"samples": [self.sample]})
        self.viewer.rename(self.root / "saved")
        self.viewer.symlink_to(self.root / "saved")
        self.audit(valid=False)

    def test_pruned_jpeg_reproduction_requires_exact_settings_and_bytes(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("optional visuals extra")
        png = self.first / "preview.png"
        jpg = self.first / "relay.jpg"
        image = Image.effect_noise((256, 128), 48).convert("RGB")
        image.save(png)
        image.save(jpg, quality=73, subsampling=2, optimize=True)
        jpg.chmod(0o600)
        preview = dict(self.media(png, png.read_bytes()), geometry=[256, 128])
        relay = dict(self.media(jpg, jpg.read_bytes()), geometry=preview["geometry"], format="jpeg",
                     source_sha256=preview["artifact_sha256"], source_bytes=png.stat().st_size,
                     bytes=jpg.stat().st_size, quality=73, subsampling=2)
        self.update(self.first / "capture.json", preview=preview)
        self.update(self.first / "input.json", observation=self.read(self.first / "capture.json"))
        self.update(self.first / "runner.json", preview=preview, relay=relay)
        self.update(self.viewer, view="move-zzz/relay.jpg")
        before = self.audit()["samples"]["move"]
        jpg.unlink()
        self.audit(valid=False)
        png.rename(self.first / "retained-preview.png")
        flags = {"recheck_pruned": True, "use_retained": True}
        self.assertEqual(self.audit(**flags)["samples"]["move"],
                         dict(before, jpeg_reproduced=True, retained_pngs=["preview"]))
        self.assertFalse(jpg.exists() or png.exists())
        for change in ({"quality": None}, {"bytes": 1}, {"artifact_sha256": "0" * 64}, {"output": "other.jpg"}):
            self.update(self.first / "runner.json", relay=dict(relay, **change))
            self.audit(**flags, valid=False)
        self.update(self.first / "runner.json", relay=relay)
        self.media(jpg, b"changed working image")
        self.audit(**flags, valid=False)
        self.assertEqual(jpg.read_bytes(), b"changed working image")
