"""Evidence resolution is independent of host presentation."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from desktop import coordinates, png_regions
from desktop.local_view import local_view
from desktop.receipts import DesktopRequestError


class LocalViewTest(unittest.TestCase):
    def test_refusal_and_repeated_views_keep_named_artifacts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            png = root / "preview.png"
            png.write_bytes(base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aO1sAAAAASUVORK5CYII="))
            digest = hashlib.sha256(png.read_bytes()).hexdigest()
            preview = {"geometry": [1, 1], "output": str(png),
                       "source_sha256": digest, "artifact_sha256": digest}
            receipt = {"ok": True, "observation_id": "a" * 32, "preview": preview, "artifact_sha256": digest}
            capture = root / "capture.json"
            capture.write_text(json.dumps(receipt))
            artifacts = [{"kind": "capture_receipt", "path": str(capture)},
                         {"kind": "screenshot_preview", "path": str(png), "sha256": digest}]
            result = root / "result.json"
            action = {"ok": True, "input_id": "c" * 32, "input_delivery": "completed",
                      "observation_id": "b" * 32, "observation": receipt, "artifacts": artifacts}
            result.write_text(json.dumps(action))
            for status in ("unattempted", "seen", "refused"):
                report = local_view(str(result), status)
                self.assertTrue(report["ok"])
                self.assertEqual(report["presentation_reported"], status)
                self.assertEqual(report["observation_id"], receipt["observation_id"])
                self.assertEqual(report["geometry"], [1, 1])
                self.assertEqual(report["artifacts"], artifacts)
                self.assertEqual(json.loads(Path(report["capture_result"]).read_text()), action)
                self.assertEqual(json.loads(capture.read_text()), receipt)
                self.assertFalse(report["input_authority"])
            preview["geometry"] = [2, 1]
            result.write_text(json.dumps(action))
            with self.assertRaisesRegex(ValueError, "do not match"):
                local_view(str(result), "seen")
            capture.write_text(json.dumps(receipt))
            with self.assertRaisesRegex(ValueError, "PNG geometry"):
                local_view(str(result), "seen")
            preview["geometry"] = [1, 1]
            result.write_text(json.dumps(action))
            capture.write_text(json.dumps(receipt))
            png.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "hash/size"):
                local_view(str(result))

    @unittest.skipUnless(Path("/usr/bin/ffmpeg").is_file(), "requires FFmpeg")
    def test_smaller_view_uses_saved_capture_and_keeps_its_original_age(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(Path, "home", return_value=Path(directory)):
            root = Path(directory)
            png = root / "original.png"
            png.write_bytes(png_regions.encode(32, 16, bytes(32 * 16 * 3)))
            freshness = {"age_seconds": 3, "max_age_seconds": 60, "remaining_seconds": 57, "fresh": True}
            receipt = {"ok": True, "observation_id": "a" * 32, "generation": "g", "control_revision": "r",
                       "geometry": [64, 64], "image_geometry": [32, 16], "image_origin": [4, 8],
                       "output": str(png), "artifact_sha256": hashlib.sha256(png.read_bytes()).hexdigest(),
                       "capture_freshness": freshness}
            capture = root / "capture.json"
            capture.write_text(json.dumps(receipt))
            result = root / "result.json"
            result.write_text(json.dumps({**receipt, "artifacts": [{"kind": "capture_receipt", "path": str(capture)}]}))
            view = local_view(str(result), "refused", preview_width=8)
            self.assertEqual((view["presentation_reported"], view["geometry"]), ("refused", [8, 4]))
            self.assertEqual(view["capture_freshness"], freshness)
            self.assertEqual(view["freshness_scope"], "saved-capture")
            self.assertFalse(view["input_authority"])
            files = {entry["kind"]: Path(entry["path"]) for entry in view["artifacts"]}
            resized = json.loads(files["capture_receipt"].read_text())
            self.assertEqual(resized["preview"]["output"], str(files["screenshot_preview"]))
            self.assertEqual(resized["preview"]["source_sha256"], receipt["artifact_sha256"])
            self.assertEqual({key: resized[key] for key in receipt}, receipt)
            self.assertEqual(json.loads(capture.read_text()), receipt)
            failure = {"ok": False, "error": "Resize failed", "stage": "capture_preview", "effect": "applied",
                       "artifacts": [{"kind": "capture_receipt", "path": str(capture)}]}
            failed_capture = {**receipt, "preview_error": failure["error"]}
            for failed_result in ({**failed_capture, **failure},
                                  {**failure, "input_delivery": "completed", "observation": failed_capture}):
                with self.subTest(post_input="observation" in failed_result):
                    result.write_text(json.dumps(failed_result))
                    recovered = local_view(str(result), "refused", preview_width=8)
                    self.assertEqual(recovered["observation_id"], receipt["observation_id"])
                    self.assertEqual(recovered["capture_freshness"], freshness)
                    self.assertFalse(recovered["input_authority"])
                    for changed in ({"stage": "capture"}, {"error": "Capture failed"}):
                        result.write_text(json.dumps({**failed_result, **changed}))
                        with self.assertRaisesRegex(ValueError, "no successful capture"):
                            local_view(str(result), "refused", preview_width=8)
            result.write_text(json.dumps({**receipt, "artifacts": failure["artifacts"]}))
            for status, reason in (
                ({"capture_freshness": {"age_seconds": 61, "fresh": False}}, "observation-expired"),
                ({"observation_id": "b" * 32}, "observation-mismatch"),
            ):
                with self.subTest(reason=reason), self.assertRaises(DesktopRequestError) as error:
                    coordinates.map_observation_points(resized, {**receipt, "state": "running", **status}, [8, 4], 2, 2)
                self.assertEqual(error.exception.receipt["reason"], reason)
                self.assertEqual(error.exception.receipt["next_step"], "capture_and_inspect")
                self.assertEqual(error.exception.receipt["effect"], "none")
            png.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "no longer matches"):
                local_view(str(result), "refused", preview_width=8)
