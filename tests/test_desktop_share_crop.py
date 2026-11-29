"""Creator-facing crop exports keep only the reviewed derivative."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import hashlib
from io import StringIO
import json
from pathlib import Path
import shutil
import struct
import tempfile
import unittest
from unittest.mock import patch
import zlib

from desktop import evidence, evidence_media, png_regions
from lib import desktop_cli


@unittest.skipUnless(Path("/usr/bin/ffmpeg").is_file(), "requires FFmpeg")
class ShareCropTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.root / "private-workstation-screen.png"
        self.red = bytes((255, 0, 0)) * 16
        blue = bytes((0, 0, 255)) * 16
        self.source.write_bytes(png_regions.encode(32, 16, (self.red + blue) * 16))
        self.literal = evidence_media.crop(str(self.source), [0, 0, 16, 16], "Synthetic shop",
                                           str(self.root / "private-source"))

    def test_cli_export_reopens_after_move_with_exact_reviewed_pixels(self):
        output = self.root / "share"
        parser = argparse.ArgumentParser()
        desktop_cli.add_desktop_subparser(parser.add_subparsers())
        args = parser.parse_args(["desktop", "evidence", "export", self.literal["artifact"], "--crop-only",
                                  "--reviewed-by", "QA reviewer", "--output", str(output), "--json"])
        with redirect_stdout(reply := StringIO()):
            self.assertEqual(desktop_cli.run_desktop_command(args), 0)
        self.assertEqual(json.loads(reply.getvalue())["included_originals"], [])
        expected = (self.root / "private-source/crop.png").read_bytes()
        shutil.rmtree(self.root / "private-source")
        self.source.unlink()
        moved = output.rename(self.root / "received")
        self.assertEqual({item.name for item in moved.iterdir()}, {"crop.png", "report.md", "manifest.json"})
        manifest = json.loads((moved / "manifest.json").read_text())
        self.assertEqual(set(manifest), {"schema_version", "kind", "review", "reviewer", "caption", "geometry", "derivative"})
        self.assertEqual(manifest["caption"], "Synthetic shop")
        opened = moved / manifest["derivative"]["artifact"]
        self.assertEqual(opened.read_bytes(), expected)
        digest = hashlib.sha256(expected).hexdigest()
        self.assertEqual(manifest["derivative"]["sha256"], digest)
        pixels = evidence_media.media_command(["/usr/bin/ffmpeg", "-v", "error", "-i", str(opened),
                                              "-frames:v", "1", "-f", "framehash", "-hash", "sha256",
                                              "-pix_fmt", "rgb24", "-"])
        self.assertIn(hashlib.sha256(self.red * 16).hexdigest(), pixels)
        report = (moved / "report.md").read_text()
        self.assertIn("(crop.png)", report)
        self.assertIn(digest, report)
        self.assertNotIn("source.png", report)
        for file in moved.iterdir():
            self.assertNotIn(str(self.root).encode(), file.read_bytes())

    def test_cli_closeout_reports_bundle_media_states_independently_of_recorder_health(self):
        output = self.root / "share"
        evidence_media.export_reviewed(self.literal["artifact"], str(output), "QA reviewer", crop_only=True)
        moved = output.rename(self.root / "received")
        self.enterContext(patch.object(evidence, "_directory", return_value=self.root))
        with patch.object(evidence, "revision", return_value={}):
            recorder = evidence.Recorder(str(self.root), "g")
        self.source.chmod(0o600)
        recorder.event({"action": "screenshot"}, {"output": str(self.source),
                       "artifact_sha256": hashlib.sha256(self.source.read_bytes()).hexdigest()})
        recorder.finish({})
        changed = self.root / "changed"
        shutil.copytree(moved, changed)
        changed_png = changed / "crop.png"
        changed_png.write_bytes(changed_png.read_bytes() + b"x")
        missing = self.root / "missing"
        shutil.copytree(moved, missing, ignore=shutil.ignore_patterns("crop.png"))
        missing_manifest = self.root / "lost" / "manifest.json"
        missing_extra = self.root / "lost.png"

        parser = argparse.ArgumentParser()
        desktop_cli.add_desktop_subparser(parser.add_subparsers())
        for name, manifests, detail_states, counts in (
            ("empty", [], [], (0, 0)),
            ("reviewed", [moved / "manifest.json"], [["verified"]], (0, 1)),
            ("mixed", [Path(self.literal["artifact"]), changed / "manifest.json",
                       missing_manifest, missing / "manifest.json", missing_manifest],
             [["verified", "verified"], ["mismatched"], ["unavailable"]], (1, 3)),
        ):
            with self.subTest(case=name):
                argv = ["desktop", "--native", "evidence", "closeout", str(recorder.path),
                        "--output", str(self.root / f"{name}-closeout"), "--json"]
                for manifest in manifests:
                    argv.extend(("--derived", str(manifest)))
                if name == "mixed":
                    argv.extend(("--extra", str(self.source), "--extra", str(missing_extra)))
                with redirect_stdout(reply := StringIO()):
                    self.assertEqual(desktop_cli.run_desktop_command(parser.parse_args(argv)), 0)
                result = json.loads(reply.getvalue())
                receipt = json.loads(Path(result["artifact"]).read_text())
                self.assertTrue(result["ok"])
                self.assertTrue(result["verification"]["healthy"])
                self.assertTrue(result["recording_finished"])
                self.assertFalse(result["finalized"])
                self.assertEqual((result["counts"]["source_copies"], result["counts"]["derived_media"]), counts)
                self.assertEqual([[row["state"] for row in bundle["media"]] for bundle in receipt["derivatives"]],
                                 detail_states)
                expected = {state: sum(bundle.count(state) for bundle in detail_states)
                            for state in ("verified", "mismatched", "unavailable")}
                self.assertEqual(result["derivative_media_states"], expected)
                self.assertEqual(receipt["derivative_media_states"], expected)
                unavailable = [str(missing_manifest)] if name == "mixed" else []
                self.assertEqual(result["counts"]["unavailable_derivative_manifests"], len(unavailable))
                self.assertEqual([item["path"] for item in receipt["unavailable_derivative_manifests"]], unavailable)
                extra_states = {"observed": int(name == "mixed"), "unavailable": int(name == "mixed")}
                self.assertEqual(result["extra_capture_states"], extra_states)
                self.assertEqual(receipt["extra_capture_states"], extra_states)
                if name == "reviewed":
                    image = moved / "crop.png"
                    self.assertEqual(receipt["derivatives"][0]["media"],
                                     [{"path": str(image), "role": "derivative", "state": "verified",
                                       "sha256": hashlib.sha256(image.read_bytes()).hexdigest()}])
        self.assertEqual({item.name for item in moved.iterdir()}, {"crop.png", "report.md", "manifest.json"})

    def test_failed_media_operations_allow_retry_at_the_same_output_path(self):
        crop_output = self.root / "crop-retry"
        with self.assertRaisesRegex(ValueError, "outside"):
            evidence_media.crop(str(self.source), [31, 0, 2, 1], "Synthetic shop", str(crop_output))
        self.assertFalse(crop_output.exists())
        literal = evidence_media.crop(str(self.source), [0, 0, 16, 16], "Synthetic shop", str(crop_output))

        crop = crop_output / "crop.png"
        original = crop.read_bytes()
        crop.write_bytes(original + b"x")
        export_output = self.root / "export-retry"
        with self.assertRaisesRegex(ValueError, "matches its manifest"):
            evidence_media.export_reviewed(literal["artifact"], str(export_output), "QA reviewer")
        self.assertFalse(export_output.exists())
        self.assertTrue((crop_output / "source.png").is_file())
        crop.write_bytes(original)
        result = evidence_media.export_reviewed(literal["artifact"], str(export_output), "QA reviewer")
        self.assertEqual({item.name for item in export_output.iterdir()}, set(result["included_files"]))

    def test_rejects_tampering_private_caption_and_embedded_png_text(self):
        manifest_path = Path(self.literal["artifact"])
        manifest = json.loads(manifest_path.read_text())
        image = manifest_path.with_name("crop.png")
        original = image.read_bytes()
        output = self.root / "rejected"
        metadata = b"tEXt" + b"Source\0/home/example/screens/full.png"
        chunk = struct.pack(">I", len(metadata) - 4) + metadata + struct.pack(">I", zlib.crc32(metadata))
        with_metadata = original[:-12] + chunk + original[-12:]
        for image_bytes, caption, digest, error in (
            (original + b"x", "Synthetic shop", manifest["derivative"]["sha256"], "matches its manifest"),
            (original, "Use /home/example/full.png", manifest["derivative"]["sha256"], "absolute paths"),
            (with_metadata, "Synthetic shop", hashlib.sha256(with_metadata).hexdigest(), "PNG metadata"),
        ):
            with self.subTest(error=error):
                image.write_bytes(image_bytes)
                manifest["caption"] = caption
                manifest["derivative"]["sha256"] = digest
                manifest_path.write_text(json.dumps(manifest))
                with self.assertRaisesRegex(ValueError, error):
                    evidence_media.export_reviewed(str(manifest_path), str(output), "QA reviewer", crop_only=True)
                self.assertFalse(output.exists())
