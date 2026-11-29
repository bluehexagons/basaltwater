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
import zlib

from desktop import evidence_media, png_regions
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
