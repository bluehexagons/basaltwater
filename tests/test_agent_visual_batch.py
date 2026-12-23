"""Batch galleries bind inspection coverage to validated images and observations."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from lib.agent import cli as agent_cli
from lib.agent.visual_batch import review_batch
from lib.agent.visuals import _image, run_visuals_command
from tests.test_agent_visuals import png_bytes


class BatchReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "a.png").write_bytes(png_bytes(4, 4))
        (self.root / "b.png").write_bytes(png_bytes(4, 4, (255, 0, 0, 255)))
        self.path = self.root / "batch.json"
        self.manifest = {"version": 1, "compare_keys": ["camera", "quality"], "pairs": [{
            "id": "rear-high", "category": "silhouette",
            "before": {"image": "a.png", "settings": {"camera": "rear", "quality": 1}},
            "after": {"image": "b.png", "settings": {"camera": "rear", "quality": 1}},
            "crops": [{"name": "attachment", "rect": [1, 1, 2, 2]}],
        }]}
        self.parser = argparse.ArgumentParser()
        agent_cli.add_agent_subparser(self.parser.add_subparsers())
        self.args = self.parser.parse_args(["agent", "visuals", "batch", str(self.path), "--output", str(self.root / "review")])

    def review(self):
        self.path.write_text(json.dumps(self.manifest))
        return review_batch(self.args)

    def cli(self, *argv):
        args = self.parser.parse_args(["agent", "visuals", *map(str, argv), "--json"])
        with redirect_stdout(io.StringIO()) as stdout:
            status = run_visuals_command(args)
        return status, json.loads(stdout.getvalue())

    def save_run(self, name, contrast, color, *, reverse=False):
        root = self.root / name
        root.mkdir()
        (root / "reference.png").write_bytes(png_bytes(4, 4))
        (root / "variant.png").write_bytes(png_bytes(4, 4, color))
        (root / "alternate.png").write_bytes(png_bytes(4, 4, (0, 0, 0, 255)))
        path = root / "review.json"
        pairs = [{"id": identity, "group": "Prop", "variant": label, "crop_refs": ["trim"],
                  "vary_keys": ["contrast"],
                  "before": {"image": "reference.png", "settings": {"camera": "rear", "contrast": 4}},
                  "after": {"image": image, "settings": {"camera": "rear", "contrast": level}}}
                 for identity, label, image, level in (
                     ("detail", "Low contrast", "variant.png", contrast),
                     ("detail-high", "High contrast", "alternate.png", 6),
                 )]
        path.write_text(json.dumps({
            "version": 1, "compare_keys": ["camera"], "shared_crops": [{"name": "trim", "rect": [1, 1, 2, 2]}],
            "pairs": list(reversed(pairs)) if reverse else pairs,
        }))
        status, review = self.cli("batch", path, "--output", root / "review")
        self.assertEqual(status, 0, review)
        report = root / "check.json"
        report.write_text(json.dumps({"schema_version": 1, "ok": True, "recipe": "capture-prop", "directory": str(root),
                                      "review": {"batch_id": review["batch_id"], "batch_report": review["batch_report"]}}))
        return report

    def test_compare_runs_pairs_same_capture_sides_and_preserves_compatibility(self) -> None:
        before = self.save_run("before", 1, (255, 0, 0, 255))
        after = self.save_run("after", 1, (0, 255, 0, 255), reverse=True)
        output = self.root / "combined"
        status, result = self.cli("compare-runs", before, after, "--output", output)
        self.assertEqual(status, 0, result)
        baseline, variant, alternate = result["pairs"]
        self.assertEqual([baseline["id"], variant["id"], alternate["id"]], ["detail/baseline", "detail", "detail-high"])
        self.assertEqual(baseline["after"]["contrast"], 4)
        self.assertEqual(variant["before"]["image_path"], str(before.parent / "variant.png"))
        self.assertEqual(variant["after"]["image_path"], str(after.parent / "variant.png"))
        self.assertEqual(alternate["after"]["contrast"], 6)
        self.assertEqual(variant["crop_refs"], ["trim"])
        self.assertEqual(variant["crops"][0]["rect"], [1, 1, 2, 2])
        self.assertEqual(variant["compare_keys"], ["camera", "contrast"])
        self.assertEqual(variant["baseline_pair"], baseline["id"])
        self.assertEqual(variant["issues"], [])
        self.assertEqual(result["source_runs"]["before"]["report"], str(before))
        self.assertIn(result["batch_report"], [item["path"] for item in result["artifacts"]])
        if node := shutil.which("node"):
            completed = subprocess.run(
                [node, str(Path(__file__).with_name("visual_batch_harness.cjs"))],
                input=Path(result["viewer"]).read_text(), capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)

        other = self.save_run("different", 1.0, (0, 0, 255, 255))
        output = self.root / "incompatible"
        status, result = self.cli("compare-runs", before, other, "--output", output)
        self.assertEqual(status, 2)
        self.assertIn("Different observed setting: contrast", result["error"])
        self.assertFalse(output.exists())
        status, result = self.cli("compare-runs", before, other, "--output", output, "--allow-incompatible")
        self.assertEqual(status, 0, result)
        self.assertEqual(result["pairs"][1]["issues"], ["Different observed setting: contrast (before 1, after 1.0)"])

        (after.parent / "variant.png").write_bytes(png_bytes(5, 4))
        output = self.root / "stale"
        status, result = self.cli("compare-runs", before, after, "--output", output, "--allow-incompatible")
        self.assertEqual(status, 2)
        self.assertIn("capture differs from the saved report", result["error"])
        self.assertFalse(output.exists())

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow is required to export a contact sheet")
    def test_contact_sheet_exports_only_selected_full_images_and_crops(self) -> None:
        from PIL import Image

        review = self.review()
        output = self.root / "sheet"
        status, result = self.cli("contact-sheet", review["batch_report"], "--crop", "rear-high", "missing",
                                  "--output", output)
        self.assertEqual(status, 2)
        self.assertIn("unknown crop", result["error"])
        self.assertFalse(output.exists())

        status, result = self.cli("contact-sheet", review["batch_report"], "--crop", "rear-high", "attachment",
                                  "--pair", "rear-high", "--output", output)
        self.assertEqual(status, 0, result)
        self.assertEqual([row["crop"] for row in result["rows"]], ["attachment", None])
        with Image.open(result["contact_sheet"]) as image:
            self.assertEqual(image.size, (result["width"], result["height"]))
            self.assertEqual(image.getpixel((564, 58)), (255, 0, 0))
        self.assertTrue(Path(review["viewer"]).is_file())

    def test_compare_runs_rebases_moved_evidence_and_selects_pairs(self) -> None:
        before = self.save_run("before", 1, (255, 0, 0, 255))
        after = self.save_run("after", 1, (0, 255, 0, 255))
        archive = self.root / "archive"
        archive.mkdir()
        moved = before.parent.rename(archive / "before")
        output = self.root / "selected"
        status, result = self.cli("compare-runs", moved / "check.json", after, "--pair", "detail-high", "--output", output)
        self.assertEqual(status, 0, result)
        self.assertEqual([pair["id"] for pair in result["pairs"]], ["detail-high/baseline", "detail-high"])
        self.assertEqual(result["pairs"][1]["before"]["image_path"], str(moved / "alternate.png"))
        self.assertFalse(before.exists())

        (moved / "variant.png").unlink()
        (moved / "variant.png").symlink_to(after.parent / "variant.png")
        output = self.root / "escaped"
        status, result = self.cli("compare-runs", moved / "check.json", after, "--pair", "detail", "--output", output)
        self.assertEqual(status, 2)
        self.assertIn("inside the recipe evidence directory", result["error"])
        self.assertFalse(output.exists())

    def test_reused_batch_reports_check_rules_and_crop_integrity(self) -> None:
        before = self.save_run("before", 1, (255, 0, 0, 255))
        after = self.save_run("after", 1, (0, 255, 0, 255))
        path = after.parent / "review/batch.json"
        report = json.loads(path.read_text())
        report["compare_keys"] = ["contrast"]
        path.write_text(json.dumps(report))
        output = self.root / "invalid"
        status, result = self.cli("compare-runs", before, after, "--output", output)
        self.assertEqual(status, 2)
        self.assertIn("batch contents differ from the batch ID", result["error"])
        self.assertFalse(output.exists())

        review = self.review()
        path = Path(review["batch_report"])
        review["pairs"][0]["crops"][0]["rect"][0] = 0
        path.write_text(json.dumps(review))
        status, result = self.cli("contact-sheet", path, "--crop", "rear-high", "attachment", "--output", output)
        self.assertEqual(status, 2)
        self.assertIn("batch contents differ from the batch ID", result["error"])
        self.assertFalse(output.exists())

    def test_contact_sheet_lists_exact_saved_pair_and_crop_ids(self) -> None:
        review = self.review()
        (self.root / "a.png").unlink()
        for source in (review["batch_report"], review["viewer"]):
            with self.subTest(source=source):
                status, result = self.cli("contact-sheet", source, "--list")
                self.assertEqual(status, 0, result)
                self.assertEqual(result["batch_report"], review["batch_report"])
                self.assertEqual(result["choices"], [{"id": "rear-high", "crops": ["attachment"]}])

    def capture_import(self):
        plan, mapping = self.root / "plan.json", self.root / "mapping.json"
        for side in ("before", "after"):
            (self.root / side).mkdir()
        mapping.write_text(json.dumps({
            "version": 1, "compare_keys": ["frame", "graphics", "renderer"],
            "settings": {"frame": "/result/frame", "graphics": "/result/graphics", "renderer": "/result/gpu/0/device~1name"},
        }))
        plan.write_text(json.dumps({
            "version": 1, "before_dir": "before", "after_dir": "after",
            "shared_crops": [{"name": "seam", "rect": [1, 2, 640, 320]}],
            "pairs": [
                {"id": "max", "image": "max.png", "variant": "Max", "crop_refs": ["seam"]},
                {"id": "low", "before": "low.png", "after": {"image": "low.png", "sidecar": "sidecar.json"},
                 "variant": "Low", "crop_refs": ["seam"], "baseline_pair": "max"},
            ],
        }))
        for side, level, color in (
            ("before", "max", (255, 0, 0, 255)), ("after", "max", (0, 255, 0, 255)),
            ("before", "low", (0, 0, 255, 255)), ("after", "low", (255, 255, 0, 255)),
        ):
            root = self.root / side
            (root / f"{level}.png").write_bytes(png_bytes(768, 432, color))
            filename = "sidecar.json" if (side, level) == ("after", "low") else f"{level}.png.capture.json"
            (root / filename).write_text(json.dumps({
                "result": {"frame": 180, "graphics": {"profiles": [{"texture/size": 256 if level == "low" else 2048}]},
                           "gpu": [{"device/name": "Test GPU"}]},
            }))
        return plan, mapping

    def test_import_normalizes_sidecars_and_rejects_nested_drift_before_output(self) -> None:
        plan, mapping = self.capture_import()
        output = self.root / "imported"
        status, result = self.cli("import-captures", plan, "--mapping", mapping, "--output", output)
        self.assertEqual(status, 0, result)
        self.assertEqual(result["pairs"][1]["before"]["renderer"], "Test GPU")
        self.assertEqual(result["pairs"][1]["baseline_pair"], "max")
        self.assertIn(result["review_manifest"], [item["path"] for item in result["artifacts"]])
        status, rebuilt = self.cli("batch", result["review_manifest"], "--output", self.root / "rebuilt")
        self.assertEqual(status, 0, rebuilt)
        self.assertEqual(rebuilt["batch_id"], result["batch_id"])
        exported = json.loads(Path(result["review_manifest"]).read_text())
        self.assertEqual(exported["pairs"][1]["after"]["sha256"], result["pairs"][1]["after"]["sha256"])
        (self.root / "after" / "low.png").write_bytes(png_bytes(768, 432))
        replaced = self.root / "replaced"
        status, failure = self.cli("batch", result["review_manifest"], "--output", replaced, "--allow-incompatible")
        self.assertEqual(status, 2, failure)
        self.assertIn("low: after capture differs from the manifest SHA-256", failure["error"])
        self.assertFalse(replaced.exists())
        sidecar = self.root / "after" / "sidecar.json"
        data = json.loads(sidecar.read_text())
        data["result"]["graphics"]["profiles"][0]["texture/size"] = 512
        sidecar.write_text(json.dumps(data))
        output = self.root / "rejected"
        status, failure = self.cli("import-captures", plan, "--mapping", mapping, "--output", output)
        self.assertEqual(status, 2, failure)
        self.assertIn("low: Different observed setting: graphics/profiles/0/texture~1size (before 256, after 512)", failure["error"])
        self.assertFalse(output.exists())

        del data["result"]["gpu"]
        sidecar.write_text(json.dumps(data))
        status, failure = self.cli("import-captures", plan, "--mapping", mapping, "--output", output)
        self.assertEqual(status, 2, failure)
        self.assertIn("no value at /result/gpu/0/device~1name", failure["error"])
        self.assertFalse(output.exists())

    def test_compare_cases_pairs_by_id_and_checks_sidecars(self) -> None:
        _, mapping = self.capture_import()
        (self.root / "after/sidecar.json").rename(self.root / "after/low.png.capture.json")
        before, after = [self.root / side / "cases.json" for side in ("before", "after")]
        entries = [{"id": name, "status": "passed", "captures": [f"{name}.png"]} for name in ("max", "low")]
        before.write_text(json.dumps({"version": 1, "complete": True, "cases": entries}))
        after.write_text(json.dumps({"version": 1, "complete": True, "cases": entries[::-1]}))
        options = ("compare-cases", before, after, "--mapping", mapping)
        status, result = self.cli(*options, "--output", self.root / "compared")
        self.assertEqual(status, 0, result)
        self.assertEqual([pair["id"] for pair in result["pairs"]], ["max", "low"])
        self.assertEqual(result["pairs"][0]["after"]["image_path"], str(after.parent / "max.png"))
        self.assertNotEqual(result["pairs"][0]["before"]["sha256"], result["pairs"][0]["after"]["sha256"])
        self.assertTrue(Path(result["review_manifest"]).is_file())

        rejected = self.root / "rejected"
        sidecar = after.parent / "max.png.capture.json"
        data = json.loads(sidecar.read_text())
        data["result"]["frame"] = 181
        sidecar.write_text(json.dumps(data))
        status, result = self.cli(*options, "--output", rejected)
        self.assertEqual(status, 2, result)
        self.assertIn("max: Different observed setting: frame", result["error"])
        self.assertFalse(rejected.exists())

        after.write_text(json.dumps({"version": 1, "complete": True, "cases": entries[1:]}))
        status, result = self.cli(*options, "--output", rejected)
        self.assertEqual(status, 2, result)
        self.assertIn("Missing from after: ['max']", result["error"])
        self.assertFalse(rejected.exists())

        after.write_text(json.dumps({"version": 1, "complete": False,
                                     "cases": [{"id": "max", "status": "incomplete"}, entries[1]]}))
        for selection, message in (((), "checkpoint is incomplete"),
                                   (("--case", "max"), "must contain a passed case"),
                                   (("--case", "low", "--case", "low"), "distinct case IDs")):
            status, result = self.cli(*options, *selection, "--output", rejected)
            self.assertEqual(status, 2, result)
            self.assertIn(message, result["error"])
            self.assertFalse(rejected.exists())
        status, result = self.cli(*options, "--case", "low", "--output", self.root / "selected")
        self.assertEqual(status, 0, result)
        self.assertEqual([pair["id"] for pair in result["pairs"]], ["low"])

    def test_compare_cases_applies_layout_and_only_requires_selected_files(self) -> None:
        _, mapping = self.capture_import()
        (self.root / "after/sidecar.json").rename(self.root / "after/low.png.capture.json")
        before, after = [self.root / side / "cases.json" for side in ("before", "after")]
        entries = [{"id": name, "status": "passed", "captures": [f"{name}.png"]} for name in ("max", "low", "missing")]
        for path in (before, after):
            path.write_text(json.dumps({"version": 1, "complete": True, "cases": entries}))
        layout = self.root / "layout.json"
        layout.write_text(json.dumps({"version": 1, "pairs": [
            {"id": "max", "variant": "High"},
            {"id": "low", "variant": "Low", "baseline_pair": "max", "quality_keys": ["graphics"]},
        ]}))
        command = ("compare-cases", before, after, "--mapping", mapping, "--layout", layout)
        status, result = self.cli(*command, "--case", "low", "--case", "max", "--output", self.root / "grid")
        self.assertEqual(status, 0, result)
        variant, baseline = result["pairs"]
        self.assertEqual((variant["variant"], variant["baseline_pair"], variant["quality_keys"]), ("Low", "max", ["graphics"]))
        self.assertEqual(baseline["variant"], "High")

        status, result = self.cli(*command, "--case", "low", "--output", self.root / "variant-only")
        self.assertEqual(status, 0, result)
        self.assertEqual(result["pairs"][0]["variant"], "Low")
        self.assertNotIn("baseline_pair", result["pairs"][0])

        output = self.root / "rejected"
        for selection in ((), ("--case", "missing")):
            status, result = self.cli(*command, *selection, "--output", output)
            self.assertNotEqual(status, 0, result)
            self.assertIn("missing.png", result["error"])
            self.assertFalse(output.exists())

        layout.write_text(json.dumps({"version": 1, "pairs": [{"id": "low", "before": "other.png"}]}))
        status, result = self.cli(*command, "--case", "low", "--output", output)
        self.assertEqual(status, 2, result)
        self.assertIn("Case layout pair", result["error"])
        self.assertFalse(output.exists())

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow is required to export a contact sheet")
    def test_large_quality_grid_keeps_four_crops_in_revision_and_quality_order(self) -> None:
        from PIL import Image

        plan, mapping = self.capture_import()
        status, gallery = self.cli("import-captures", plan, "--mapping", mapping, "--output", self.root / "imported")
        self.assertEqual(status, 0, gallery)
        status, result = self.cli("contact-sheet", gallery["viewer"], "--list")
        self.assertEqual(status, 0, result)
        self.assertEqual(result["choices"][1], {"id": "low", "baseline_pair": "max", "crops": ["seam"]})
        output = self.root / "sheet"
        for options, error in (
            (("--quality-grid", "--crop", "max", "seam"), "linked baseline"),
            (("--pair", "low", "--tile-size", "2049", "360"), "64–2048"),
        ):
            status, result = self.cli("contact-sheet", gallery["viewer"], *options, "--output", output)
            self.assertEqual(status, 2, result)
            self.assertIn(error, result["error"])
            self.assertFalse(output.exists())
        status, result = self.cli("contact-sheet", gallery["viewer"], "--quality-grid", "--crop", "low", "seam",
                                  "--tile-size", "640", "360", "--output", output)
        self.assertEqual(status, 0, result)
        self.assertEqual([(r["pair_id"], r["quality_role"]) for r in result["rows"]], [("max", "baseline"), ("low", "variant")])
        with Image.open(result["contact_sheet"]) as image:
            self.assertEqual(image.size, (1316, 744))
            self.assertEqual([image.getpixel(point) for point in ((100, 80), (750, 80), (100, 434), (750, 434))],
                             [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0)])

    def test_gallery_records_hashes_observations_crops_and_missing_coverage(self) -> None:
        result = self.review()
        self.assertEqual(result["missing_categories"], ["detail", "junction", "underside"])
        pair = result["pairs"][0]
        self.assertEqual(pair["crops"], self.manifest["pairs"][0]["crops"])
        self.assertEqual(pair["before"]["camera"], "rear")
        self.assertNotEqual(pair["before"]["sha256"], pair["after"]["sha256"])
        html = Path(result["viewer"]).read_text()
        self.assertIn("data:image/png;base64,", html)
        self.assertIn(result["batch_id"], html)
        self.assertEqual(Path(result["viewer"]).stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads((self.root / "review/batch.json").read_text()), result)

    def test_reused_baselines_and_identical_files_share_embedding_budget(self) -> None:
        (self.root / "copy.png").write_bytes((self.root / "a.png").read_bytes())
        pair = self.manifest["pairs"][0]
        self.manifest["pairs"].extend([{**pair, "id": str(i), "before": {**pair["before"], "image": "copy.png"}}
                                       for i in range(6)])
        with patch("lib.agent.visual_batch.MAX_BATCH_BYTES", 512):
            result = self.review()
        self.assertEqual(len(result["pairs"]), 7)
        self.assertEqual(Path(result["viewer"]).read_text().count("data:image/png;base64,"), 2)
        self.assertNotEqual(result["pairs"][0]["before"]["image_path"], result["pairs"][1]["before"]["image_path"])

    def test_changed_shared_capture_is_rejected_before_creating_gallery(self) -> None:
        pair = self.manifest["pairs"][0]
        self.manifest["pairs"].append({**pair, "id": "another-variant"})
        baseline = self.root / "a.png"
        original = baseline.read_bytes()

        def capture(path, settings):
            result = _image(path, settings)
            if path == str(baseline) and baseline.read_bytes() == original:
                baseline.write_bytes(png_bytes(4, 4, (0, 255, 0, 255)))
            return result

        with patch("lib.agent.visual_batch._image", side_effect=capture):
            with self.assertRaisesRegex(ValueError, "capture changed while building the batch"):
                self.review()
        self.assertFalse(Path(self.args.output).exists())

    def test_incompatible_observations_require_explicit_override(self) -> None:
        after = self.manifest["pairs"][0]["after"]["settings"]
        for value in (True, 1.0, None, "low"):
            with self.subTest(value=value):
                after["quality"] = value
                with self.assertRaisesRegex(ValueError, "observed setting: quality"):
                    self.review()
                self.assertFalse((self.root / "review").exists())
        del after["quality"]
        self.args.allow_incompatible = True
        result = self.review()
        self.assertEqual(result["pairs"][0]["issues"], ["Missing observed setting: quality (before 1, after <missing>)"])
        self.assertEqual(result["visual_correctness"], "unverified")

    def test_invalid_manifest_and_crops_do_not_create_output(self) -> None:
        original = json.dumps(self.manifest)
        variants = [
            lambda m: m.update(version=True),
            lambda m: m.update(compare_keys=[]),
            lambda m: m.update(compare_keys=["camera", "camera"]),
            lambda m: m["pairs"].append(m["pairs"][0]),
            lambda m: m["pairs"][0].update(crops=[{"name": "bad", "rect": [0, 0, 5, 1]}]),
            lambda m: m["pairs"][0].update(crops=[{"name": "bad", "rect": [True, 0, 1, 1]}]),
            lambda m: m["pairs"][0]["before"].update(settings=None),
            lambda m: m["pairs"][0]["before"].update(image="bad\npath"),
        ]
        for mutate in variants:
            self.manifest = json.loads(original)
            mutate(self.manifest)
            with self.subTest(manifest=self.manifest), self.assertRaises(ValueError):
                self.review()
            self.assertFalse((self.root / "review").exists())

    def test_batch_identity_changes_with_capture_metadata_and_crop(self) -> None:
        original = self.review()["batch_id"]
        self.args.output = str(self.root / "changed")
        self.manifest["pairs"][0]["crops"][0]["rect"] = [0, 0, 1, 1]
        self.assertNotEqual(self.review()["batch_id"], original)

    def test_project_coverage_categories_are_optional_and_bound_to_identity(self) -> None:
        original = self.review()["batch_id"]
        self.args.output = str(self.root / "custom")
        for bad_categories in (None, "pause", ["pause", "pause"], ["\n"]):
            with self.subTest(categories=bad_categories), self.assertRaises(ValueError):
                self.manifest["expected_categories"] = bad_categories
                self.review()
            self.assertFalse(Path(self.args.output).exists())
        self.manifest["expected_categories"] = ["pause", "settings"]
        self.manifest["pairs"][0]["category"] = "pause"
        result = self.review()
        self.assertEqual(result["expected_categories"], ["pause", "settings"])
        self.assertEqual(result["missing_categories"], ["settings"])
        self.args.output = str(self.root / "without-categories")
        self.manifest["expected_categories"] = []
        result_without_categories = self.review()
        self.assertEqual(result_without_categories["missing_categories"], [])
        self.assertNotEqual(result["batch_id"], result_without_categories["batch_id"])
        self.assertNotEqual(result["batch_id"], original)

    def test_sequence_cadence_is_validated_and_bound_to_review_identity(self) -> None:
        for fps in (True, 0, -1, 61, "24", 10**400):
            self.manifest["sequence"] = {"fps": fps}
            with self.subTest(fps=fps), self.assertRaisesRegex(ValueError, "fps"):
                self.review()
            self.assertFalse((self.root / "review").exists())
        self.manifest["sequence"] = {"fps": 12}
        original = self.review()
        self.assertEqual(original["sequence"], {"fps": 12})
        self.args.output = str(self.root / "changed-cadence")
        self.manifest["sequence"] = {"fps": 24}
        self.assertNotEqual(self.review()["batch_id"], original["batch_id"])

    def test_sequence_pair_selection_is_validated_and_bound_to_identity(self) -> None:
        pair = self.manifest["pairs"][0]
        self.manifest["pairs"].extend([{**pair, "id": "frame-2"}, {**pair, "id": "frame-1"}])
        for frame_ids in (None, [], ["frame-1"] * 2, ["missing"], ["\n"], [True], ["frame-1"] * 257):
            self.manifest["sequence"] = {"fps": 12, "pair_ids": frame_ids}
            with self.subTest(frame_ids=frame_ids[:2] if isinstance(frame_ids, list) else frame_ids):
                with self.assertRaisesRegex(ValueError, "pair_ids|pair ID"):
                    self.review()
                self.assertFalse((self.root / "review").exists())
        self.manifest["sequence"] = {"fps": 12, "pair_ids": ["frame-1", "frame-2"]}
        result = self.review()
        self.assertEqual(result["sequence"], self.manifest["sequence"])
        self.assertEqual([entry["id"] for entry in result["pairs"]], ["rear-high", "frame-2", "frame-1"])
        self.args.output = str(self.root / "reversed")
        self.manifest["sequence"]["pair_ids"].reverse()
        self.assertNotEqual(self.review()["batch_id"], result["batch_id"])

    def test_dimension_mismatch_and_unsafe_metadata(self) -> None:
        (self.root / "b.png").write_bytes(png_bytes(5, 4))
        with self.assertRaisesRegex(ValueError, "Different image dimensions"):
            self.review()
        self.args.allow_incompatible = True
        self.manifest["title"] = '</script><img src=x onerror="alert(1)">'
        result = self.review()
        self.assertNotIn(self.manifest["title"], Path(result["viewer"]).read_text())

    def test_planned_variant_requires_observed_change_and_shared_crop_that_fits(self) -> None:
        pair = self.manifest["pairs"][0]
        self.manifest["shared_crops"] = pair.pop("crops")
        pair.update(group="Rear", variant="High contrast", crop_refs=["attachment"], vary_keys=["contrast"])
        with self.assertRaisesRegex(ValueError, "Missing observed setting: contrast"):
            self.review()
        pair["before"]["settings"]["contrast"] = pair["after"]["settings"]["contrast"] = 1
        with self.assertRaisesRegex(ValueError, "Expected a changed observed setting: contrast"):
            self.review()
        pair["after"]["settings"]["contrast"] = 2
        pair["after"]["settings"]["extra"] = None
        pair["crop_refs"] = ["unknown"]
        with self.assertRaisesRegex(ValueError, "shared crops"):
            self.review()
        pair["crop_refs"] = ["attachment"]
        self.manifest["shared_crops"][0]["rect"][2] = 4
        with self.assertRaisesRegex(ValueError, "outside a capture"):
            self.review()
        self.manifest["shared_crops"][0]["rect"][2] = 2
        result = self.review()["pairs"][0]
        self.assertEqual(result["issues"], [])
        self.assertEqual(result["crops"], self.manifest["shared_crops"])
        self.assertEqual(result["setting_changes"], [
            {"key": "contrast", "planned": True, "before": 1, "after": 2, "before_json": "1", "after_json": "2"},
            {"key": "extra", "planned": False, "after": None, "after_json": "null"},
        ])

    def test_capture_bookkeeping_cannot_be_a_planned_setting_change(self) -> None:
        pair = self.manifest["pairs"][0]
        pair["before"]["settings"]["width"] = 4
        pair["after"]["settings"]["width"] = 5
        pair["vary_keys"] = ["width"]
        with self.assertRaisesRegex(ValueError, "vary_keys must name project observations"):
            self.review()
        del pair["vary_keys"]
        result = self.review()["pairs"][0]
        self.assertEqual(result["issues"], [])
        self.assertEqual(result["setting_changes"], [])
        self.assertEqual(result["after"]["width"], 4)

    @unittest.skipUnless(shutil.which("node"), "Node is required for viewer behavior checks")
    def test_ui_switches_pairs_crops_and_exports_only_manual_inspections(self) -> None:
        pair = json.loads(json.dumps(self.manifest["pairs"][0]))
        pair["id"] = "incompatible"
        pair["after"]["settings"]["quality"] = 2
        self.manifest["pairs"].append(pair)
        self.manifest["expected_categories"] = ["silhouette", "settings"]
        self.args.allow_incompatible = True
        self.manifest["shared_crops"] = self.manifest["pairs"][0]["crops"]
        for entry in self.manifest["pairs"]:
            del entry["crops"]
            entry.update(group="Rear", crop_refs=["attachment"])
        pair.update(variant="High contrast", vary_keys=["contrast"])
        pair["before"]["settings"]["contrast"] = 1
        pair["after"]["settings"]["contrast"] = 1.0
        scenarios = {
            "still": None,
            "all-frames": {"fps": 12},
            "mixed": {"fps": 12, "pair_ids": ["frame-first", "incompatible"]},
        }
        for name, sequence in scenarios.items():
            with self.subTest(scenario=name):
                if name == "mixed":
                    pair = self.manifest["pairs"][0]
                    self.manifest["pairs"].extend([{**pair, "id": "frame-first"}, {**pair, "id": "detail-still"}])
                self.manifest["sequence"] = sequence
                self.args.output = str(self.root / name)
                result = self.review()
                completed = subprocess.run(
                    [shutil.which("node"), str(Path(__file__).with_name("visual_batch_harness.cjs"))],
                    input=Path(result["viewer"]).read_text(), capture_output=True, text=True, timeout=20,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)


if __name__ == "__main__":
    unittest.main()
