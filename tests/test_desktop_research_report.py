"""Private drafts, image minimization and honest comparisons to previous selections."""

from __future__ import annotations

import argparse
import base64
from contextlib import redirect_stdout
import hashlib
from io import StringIO
import json
from pathlib import Path
import re
import struct
import tempfile
import unittest
from unittest.mock import patch
import zlib

from desktop import png_regions, research_report
from lib import desktop_cli


def digest(data):
    return hashlib.sha256(data).hexdigest()


class ResearchReportTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.selection = self.root / "selection.json"
        self.bundle = self.root / "sensitive-label"
        self.bundle.mkdir()
        source = png_regions.encode(2, 1, b"abcdef")
        self.clean = png_regions.encode(1, 1, b"def")
        note = b"tEXtComment\0private metadata"
        crop = (self.clean[:-12] + struct.pack(">I", len(note) - 4) + note
                + struct.pack(">I", zlib.crc32(note)) + self.clean[-12:])
        (self.bundle / "source.png").write_bytes(source)
        (self.bundle / "crop.png").write_bytes(crop)
        manifest = {"kind": "literal-crop", "schema_version": 1, "source_geometry": [2, 1],
                    "rectangle": [1, 0, 1, 1], "private": "sensitive-label",
                    "source": {"artifact": "source.png", "sha256": digest(source)},
                    "derivative": {"artifact": "crop.png", "sha256": digest(crop)}}
        self.manifest = self.bundle / "manifest.json"
        self.manifest.write_text(json.dumps(manifest))
        self.figure = {"manifest": "sensitive-label/manifest.json", "caption": 'Width "field" <img>',
                       "manifest_sha256": digest(self.manifest.read_bytes())}
        self.row = {"id": "E1", "title": "Missing width", "impact": "Ambiguous size", "steps": "Open Export",
                    "build": "1.4", "expected": "800 px", "observed": "Blank <script>alert()</script>",
                    "limits": "One sample", "figures": [self.figure]}
        self.data = {"schema_version": 1, "workspace_id": "lab", "subject": "editor", "title": "Export & save",
                     "findings": [self.row]}
        self.parser = argparse.ArgumentParser()
        desktop_cli.add_desktop_subparser(self.parser.add_subparsers())

    def prepare(self, name, *flags, status=0, reviewed=None):
        self.selection.write_text(json.dumps(self.data))
        output = self.root / name
        args = self.parser.parse_args(["desktop", "evidence", "report", str(self.selection),
                                       "--reviewed-sha256", reviewed or digest(self.selection.read_bytes()),
                                       "--output", str(output), *map(str, flags), "--json"])
        with redirect_stdout(reply := StringIO()):
            code = desktop_cli.run_desktop_command(args)
        self.assertEqual(code, status, reply.getvalue())
        if status == 2:
            self.assertFalse(output.exists())
            self.assertNotIn(str(self.root), reply.getvalue())
        self.assertNotIn("sensitive-label", reply.getvalue())
        return json.loads(reply.getvalue())

    def test_draft_embeds_only_reviewed_pixels_and_escaped_text(self):
        report = self.prepare("one")
        draft = Path(report["draft"]).read_text()
        self.assertEqual(digest(draft.encode()), report["draft_sha256"])
        manifest = Path(report["artifact"]).read_bytes()
        self.assertEqual(digest(manifest), report["manifest_sha256"])
        self.assertEqual(report["preparation"], "draft")
        self.assertFalse(report["sent"])
        self.assertIsNone(report["comparison"])
        self.assertEqual([report[key] for key in ("forwarding", "receipt", "response")], ["unknown"] * 3)
        self.assertIn("&lt;script&gt;", draft)
        self.assertIn("Export &amp; save", draft)
        self.assertNotIn("<script>", draft)
        self.assertNotIn("sensitive-label", draft + manifest.decode())
        self.assertNotIn(str(self.root), draft + manifest.decode())
        encoded = re.findall(r'src="data:image/png;base64,([^"]+)"', draft)
        self.assertEqual([base64.b64decode(item) for item in encoded], [self.clean])
        self.assertEqual(sorted(p.name for p in (self.root / "one").iterdir()), ["draft.html", "manifest.json"])
        self.assertEqual(Path(report["draft"]).stat().st_mode & 0o777, 0o600)
        self.prepare("one", status=1)
        self.assertEqual(Path(report["draft"]).read_text(), draft)

    def test_comparison_reports_each_kind_of_change_separately(self):
        other = [dict(self.row, id=f"E{i}", figures=[]) for i in range(2, 5)]
        self.data["findings"].extend(other)
        first = self.prepare("first")
        prior = ("--since-forwarded", first["artifact"], first["manifest_sha256"])
        self.data["title"] = "Updated"
        self.figure["caption"] = "Revised"
        self.row["observed"] = "Blank"
        self.data["findings"] = [other[0], self.row, dict(other[1], id="E5"), other[2]]
        delta = self.prepare("second", *prior)["comparison"]
        self.assertEqual(delta["changed"], {"E1": ["observed", "figures"]})
        self.assertEqual(delta["unchanged"], ["E2", "E4"])
        self.assertEqual(delta["omitted"], ["E3"])
        self.assertEqual(delta["added"], ["E5"])
        self.assertTrue(delta["reordered"])
        self.assertTrue(delta["title_changed"])
        self.prepare("bad-pin", *prior[:2], "0" * 64, status=2)
        self.data["subject"] = "another"
        self.prepare("wrong-subject", *prior, status=2)
        self.data["subject"] = "editor"
        Path(first["draft"]).write_text("edited")
        self.prepare("changed-prior", *prior, status=2)

    def test_legacy_index_never_infers_a_fix_or_new_issue(self):
        previous = self.root / "earlier.pdf"
        previous.write_bytes(b"sample")
        index = self.root / "index.json"
        index.write_text(json.dumps({"schema_version": 1, "workspace_id": "lab", "subject": "editor",
                                     "kind": "forwarded-index", "document_sha256": digest(previous.read_bytes()),
                                     "finding_ids": ["E1", "E3"]}))
        self.data["findings"].append(dict(self.row, id="E2", figures=[]))
        prior = ("--since-forwarded", index, digest(index.read_bytes()))
        self.prepare("missing", *prior, status=2)
        report = self.prepare("later", *prior, "--forwarded-document", previous)
        comparison = report["comparison"]
        self.assertEqual(comparison["manual_comparison"], ["E1"])
        self.assertEqual(comparison["not_indexed"], ["E2"])
        self.assertEqual(comparison["omitted"], ["E3"])
        self.assertNotIn("unchanged", comparison)
        self.assertNotIn("added", comparison)
        previous.write_bytes(b"changed")
        self.prepare("conflict", *prior, "--forwarded-document", previous, status=2)

    def test_refuse_changed_selection_metadata_or_media_before_writing(self):
        self.prepare("stale", reviewed="0" * 64, status=2)
        self.data["findings"].append(self.row)
        self.prepare("duplicate", status=2)
        self.data["findings"].pop()
        for key, value in (("title", " "), ("build", "broken\nline"), ("html", "other"), ("id", "../one")):
            with patch.dict(self.row, {key: value}):
                self.prepare("invalid", status=2)
        self.manifest.write_bytes(self.manifest.read_bytes() + b" ")
        self.prepare("changed", status=2)
        self.figure["manifest_sha256"] = digest(self.manifest.read_bytes())
        (self.bundle / "source.png").write_bytes(b"edited")
        self.prepare("wrong-image", status=2)

    def test_recheck_selected_crop_after_verification_and_record_incomplete_writes(self):
        verify = research_report.verify_crops

        def swap(*args):
            result = verify(*args)
            (self.bundle / "crop.png").write_bytes(self.clean)
            return result

        with patch.object(research_report, "verify_crops", side_effect=swap):
            self.prepare("swap", status=2)
        self.row["figures"] = []
        with patch.object(research_report, "write_bytes_atomic", side_effect=OSError):
            report = self.prepare("interrupted", status=1)
        self.assertTrue(report["partial"])
        self.assertFalse((self.root / "interrupted" / "manifest.json").exists())
