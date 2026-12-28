"""Offline research workspaces, crop verification and reviewed derivative exports."""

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

    def test_verified_media_requires_a_source_even_after_export(self):
        from desktop.crop_verification import verify_crops

        full = evidence_media.export_reviewed(self.literal["artifact"], str(self.root / "full"), "Reviewer")
        reduced = evidence_media.export_reviewed(self.literal["artifact"], str(self.root / "share"), "Reviewer",
                                                 crop_only=True)
        result = verify_crops([item["artifact"] for item in (self.literal, full, reduced)])
        self.assertFalse(result["ok"])
        self.assertEqual([row["ok"] for row in result["results"]], [True, True, False])
        self.assertEqual(result["results"][2]["pixels"], "unchecked")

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


class ResearchWorkspaceTest(unittest.TestCase):
    """Exercise the offline brief → crop → checkpoint workflow without a desktop."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.parser = argparse.ArgumentParser()
        desktop_cli.add_desktop_subparser(self.parser.add_subparsers())
        self.source = self.root / "source.png"
        self.crop = self.root / "crop.png"
        self.source.write_bytes(png_regions.encode(4, 3, bytes(range(36))))
        self.crop.write_bytes(png_regions.encode(2, 1, bytes(range(15, 21))))
        self.manifest = self.root / "manifest.json"
        self.receipt = self.root / "source-receipt.json"
        self.record = {"schema_version": 1, "kind": "literal-crop", "caption": "private caption",
                       "source_geometry": [4, 3], "rectangle": [1, 1, 2, 1]}
        self.pin()

    def pin(self):
        for role, media in (("source", self.source), ("derivative", self.crop)):
            data = media.read_bytes()
            self.record[role] = {"artifact": media.name, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
        self.manifest.write_text(json.dumps(self.record))

    def command(self, *argv, status=0):
        args = self.parser.parse_args(["desktop", "evidence", *map(str, argv), "--json"])
        with redirect_stdout(reply := StringIO()):
            code = desktop_cli.run_desktop_command(args)
        self.assertEqual(code, status, reply.getvalue())
        data = json.loads(reply.getvalue())
        self.assertEqual(data["schema_version"], 1)
        self.assertIs(data["ok"], status == 0)
        if argv[0] == "verify-crop":
            self.assertNotIn(str(self.root), reply.getvalue())
            self.assertNotIn("private caption", reply.getvalue())
            if status == 2:
                self.assertEqual(data["issue"], "invalid_input")
        return data

    def check(self, *flags, status=0):
        return self.command("verify-crop", self.manifest, *flags, status=status)["results"][0]

    def test_plain_and_git_briefs_survive_changes_and_link_verified_evidence(self):
        for name in ("plain", "git"):
            workspace = self.root / name
            workspace.mkdir()
            if name == "git":
                (workspace / ".git").mkdir()
            brief = workspace / "My plan.md"
            brief.write_bytes("Check the café label.\r\n".encode())
            digest = hashlib.sha256(brief.read_bytes()).hexdigest()
            output = self.root / (name + "-run")
            start = self.command("run", "start", "--run-id", "study", "--attempt-id", "export-1",
                                 "--phase", "review", "--brief", brief, "--brief-sha256", digest, "--output", output)
            saved = output / "brief.md"
            self.assertEqual(saved.read_bytes(), brief.read_bytes())
            self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(str(workspace), Path(start["artifact"]).read_text())
            self.assertEqual(start["match_id"], start["attempt_id"])
            brief.write_text("New instructions")
            self.assertTrue(self.check()["ok"])
            run = start["artifact"]
            self.command("run", "checkpoint", run, "--artifact", self.manifest)
            self.command("run", "finish", run)
            shown = self.command("run", "show", run)
            self.assertTrue(shown["finished"])
            self.assertEqual(shown["events"], 3)
            self.assertEqual(shown["brief"]["sha256"], digest)
            self.assertEqual(shown["brief"]["state"], "verified")
            saved.write_text("changed")
            self.assertEqual(self.command("run", "show", run)["brief"]["state"], "mismatched")
            saved.unlink()
            self.assertEqual(self.command("run", "show", run)["brief"]["state"], "unavailable")
            self.assertEqual(brief.read_text(), "New instructions")

    def test_reject_changed_or_invalid_brief_before_creating_run(self):
        brief = self.root / "plan.md"
        output = self.root / "run"
        argv = ("run", "start", "--run-id", "study", "--match-id", "game", "--phase", "play", "--output", output)
        self.command(*argv, "--brief-sha256", "a" * 64, status=2)
        for data in (b"  ", b"\xff", b"binary\x00", b"x" * (1024 * 1024 + 1)):
            brief.write_bytes(data)
            self.command(*argv, "--brief", brief, status=2)
        brief.write_text("Changed")
        self.command(*argv, "--brief", brief, "--brief-sha256", "a" * 64, status=2)
        self.assertFalse(output.exists())
        legacy = self.command(*argv)
        self.assertNotIn("brief", legacy)
        self.assertEqual(legacy["match_id"], "game")
        self.assertNotIn("brief", self.command("run", "show", legacy["artifact"]))

    def test_ledger_cannot_redirect_brief_verification(self):
        brief = self.root / "plan.md"
        brief.write_text("Plan")
        run = self.command("run", "start", "--run-id", "study", "--attempt-id", "one",
                           "--phase", "review", "--brief", brief, "--output", self.root / "attempt")
        path = Path(run["artifact"])
        saved = path.with_name("brief.md")
        saved.unlink()
        saved.symlink_to(brief)
        self.assertEqual(self.command("run", "show", path)["brief"]["state"], "unavailable")
        record = json.loads(path.read_text())
        record["brief"]["artifact"] = str(brief)
        path.write_text(json.dumps(record))
        self.command("run", "show", path, status=2)

    def test_companion_is_optional_but_a_conflict_cannot_pass(self):
        self.assertEqual(self.check()["source_receipt"], "absent")
        self.assertEqual(self.check("--require-source-receipt", status=2)["source_receipt"], "absent")
        receipt = {"geometry": [4, 3], "geometry_px": [1, 1, 2, 1],
                   "parent_sha256": self.record["source"]["sha256"], "sha256": self.record["derivative"]["sha256"],
                   "caption": "private caption revised", "receipt": "/unused/path.json"}
        self.receipt.write_text(json.dumps(receipt))
        result = self.check("--require-source-receipt")
        self.assertEqual(result["source_receipt"], "verified")
        for file, field in ((self.manifest, "manifest_sha256"), (self.receipt, "source_receipt_sha256")):
            self.assertEqual(hashlib.sha256(file.read_bytes()).hexdigest(), result[field])
        for key, value in (("geometry", [3, 4]), ("geometry_px", [True, 1, 2, 1]),
                           ("parent_sha256", "a" * 64), ("sha256", "b" * 64)):
            self.receipt.write_text(json.dumps({**receipt, key: value}))
            result = self.check(status=2)
            self.assertEqual(result["pixels"], "verified")
            self.assertEqual(result["source_receipt"], "mismatched")
        self.receipt.write_text('{"geometry": [], "geometry": []}')
        self.assertEqual(self.check(status=2)["source_receipt"], "invalid")
        self.receipt.unlink()
        self.receipt.symlink_to(self.root / "missing")
        self.assertEqual(self.check(status=2)["source_receipt"], "invalid")

    def test_batch_order_and_byte_failures_are_independent(self):
        bad = self.root / "bad"
        bad.mkdir()
        manifest = bad / "manifest.json"
        manifest.write_bytes(self.manifest.read_bytes())
        (bad / "source.png").symlink_to(self.source)
        (bad / "crop.png").write_bytes(self.crop.read_bytes() + b"changed")
        result = self.command("verify-crop", self.manifest, manifest, self.manifest, status=2)
        self.assertEqual(result["verified"], 2)
        self.assertEqual([(item["index"], item["ok"]) for item in result["results"]], [(0, True), (1, False), (2, True)])
        failed = result["results"][1]
        self.assertEqual([failed[key] for key in ("source", "derivative", "pixels")],
                         ["unavailable", "mismatched", "unchecked"])
        self.source.unlink()
        self.assertEqual(self.check(status=2)["source"], "unavailable")
        self.command("verify-crop", *([manifest] * 33), status=2)

    def test_no_path_redirection_and_strict_bounds(self):
        for change in ({"source": {**self.record["source"], "artifact": "../source.png"}},
                       {"schema_version": True}, {"rectangle": None}, {"rectangle": [True, 1, 2, 1]},
                       {"rectangle": [3, 1, 2, 1]}, {"source_geometry": [16384, 16384]},
                       {"kind": "reviewed-crop"}):
            self.manifest.write_text(json.dumps({**self.record, **change}))
            self.assertEqual(self.check(status=2)["manifest"], "invalid")
        self.manifest.write_bytes(b" " * 65537)
        self.assertEqual(self.check(status=2)["manifest"], "invalid")
        self.record["source"]["bytes"] += 1
        self.manifest.write_text(json.dumps(self.record))
        self.assertEqual(self.check(status=2)["source"], "mismatched")

    def test_rehashing_does_not_hide_wrong_pixels_geometry_or_invalid_png(self):
        for image, state in ((png_regions.encode(2, 1, bytes(range(6))), "mismatched"),
                             (png_regions.encode(1, 2, bytes(range(15, 21))), "invalid_geometry"),
                             (self.crop.read_bytes()[:-1], "invalid_png")):
            self.crop.write_bytes(image)
            self.pin()
            result = self.check(status=2)
            self.assertEqual((result["source"], result["derivative"], result["pixels"]), ("verified", "verified", state))

    def test_filtered_rgba_preserves_alpha_with_and_without_acceleration(self):
        def chunk(name, data):
            return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

        def rgba(alpha):
            header = struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)
            row = bytes((1, 30, 40, 50, alpha))
            return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(row)) + chunk(b"IEND", b"")

        self.record.update(source_geometry=[1, 1], rectangle=[0, 0, 1, 1])
        self.source.write_bytes(rgba(7))
        self.crop.write_bytes(rgba(7))
        self.pin()
        self.assertTrue(self.check()["ok"])
        with patch.dict("sys.modules", {"PIL": None}):
            self.assertTrue(self.check()["ok"])
        self.crop.write_bytes(rgba(8))
        self.pin()
        self.assertEqual(self.check(status=2)["pixels"], "mismatched")
        with self.assertRaisesRegex(ValueError, "Transparent"):
            png_regions.decode(rgba(7))
