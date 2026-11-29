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

    def test_closeout_verifies_moved_reviewed_crop_and_counts_paired_sources(self):
        output = self.root / "share"
        evidence_media.export_reviewed(self.literal["artifact"], str(output), "QA reviewer", crop_only=True)
        moved = output.rename(self.root / "received")
        manifest = str(moved / "manifest.json")
        self.enterContext(patch.object(evidence, "_directory", return_value=self.root))
        with patch.object(evidence, "revision", return_value={}):
            recorder = evidence.Recorder(str(self.root), "g")
        first = evidence.closeout(str(recorder.path), extras=[], derivatives=[manifest],
                                  output=str(self.root / "reviewed-closeout"))
        self.assertEqual((first["counts"]["source_copies"], first["counts"]["derived_media"]), (0, 1))
        receipt = json.loads(Path(first["artifact"]).read_text())
        image = moved / "crop.png"
        self.assertEqual(receipt["derivatives"][0]["media"],
                         [{"path": str(image), "role": "derivative", "state": "verified",
                           "sha256": hashlib.sha256(image.read_bytes()).hexdigest()}])
        image.write_bytes(image.read_bytes() + b"x")
        second = evidence.closeout(str(recorder.path), extras=[], derivatives=[self.literal["artifact"], manifest],
                                   output=str(self.root / "mixed-closeout"))
        self.assertEqual((second["counts"]["source_copies"], second["counts"]["derived_media"]), (1, 2))
        receipt = json.loads(Path(second["artifact"]).read_text())
        self.assertEqual([[row["state"] for row in bundle["media"]] for bundle in receipt["derivatives"]],
                         [["verified", "verified"], ["mismatched"]])
        self.assertEqual({item.name for item in moved.iterdir()}, {"crop.png", "report.md", "manifest.json"})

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
