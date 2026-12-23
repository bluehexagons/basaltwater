"""Measure reproducibility of two independent captures at one Git revision."""

from __future__ import annotations

import argparse
import os
import subprocess
import uuid

from lib.agent import workspace as agent_workspace
from lib.agent.reservations import termination_cleanup
from lib.agent.visual_check import check_recipe
from lib.agent.visual_run_compare import compare_runs
from lib.agent.visuals import _directory, _settings, validate_review_manifest
from lib.atomic_io import write_json_atomic
from lib.godot_qa_prepare import bundle_path
from lib.remote_utils import is_dry_run
from lib.visual_batch_records import open_recorded_png


def _metrics(image) -> dict:
    histogram = image.histogram()
    pixels = image.width * image.height
    changed = pixels - histogram[0]
    return {"pixels": pixels, "changed_pixels": changed, "changed_percent": 100 * changed / pixels,
            "max_channel_delta": image.getextrema()[1],
            "mean_peak_channel_delta": sum(level * count for level, count in enumerate(histogram)) / pixels}


def measure_pair(pair: dict) -> dict:
    from PIL import ImageChops

    with open_recorded_png(pair, "before") as first, open_recorded_png(pair, "after") as second:
        if first.size != second.size or first.size != (pair["before"]["width"], pair["before"]["height"]):
            raise ValueError(f"{pair['id']}: decoded dimensions differ from the saved comparison")
        red, green, blue, alpha = ImageChops.difference(first.convert("RGBA"), second.convert("RGBA")).split()
        peaks = ImageChops.lighter(ImageChops.lighter(red, green), ImageChops.lighter(blue, alpha))
    views = []
    for crop in pair["crops"]:
        x, y, width, height = crop["rect"]
        views.append({**crop, **_metrics(peaks.crop((x, y, x + width, y + height)))})
    return {"id": pair["id"], "before_sha256": pair["before"]["sha256"], "after_sha256": pair["after"]["sha256"],
            "overall": _metrics(peaks), "crops": views}


@termination_cleanup()
def repeat_recipe(args: argparse.Namespace) -> dict:
    if not args.review_manifest:
        raise ValueError("Repeatability requires --review-manifest RELATIVE_JSON")
    validate_review_manifest(args.review_manifest)
    if is_dry_run() or not 1 <= args.timeout <= 3600:
        raise ValueError("Repeatability requires execution with a 1–3600 second timeout per run")
    try:
        from PIL import ImageChops  # noqa: F401
    except ImportError as exc:
        raise RuntimeError("Repeatability requires Pillow installed for this Python interpreter") from exc
    bundle = bundle_path(args.asset_bundle, prepare=args.prepare)
    repository = agent_workspace._repository_root(args.repository)
    revision = agent_workspace._validate_base(repository, args.revision)
    settings = _settings(args.settings)
    run_id = "repeat-" + uuid.uuid4().hex[:12]
    directory = _directory(args.output, run_id)
    report_path = os.path.join(directory, "repeatability.json")
    settings_path = os.path.join(directory, "settings.json")
    write_json_atomic(settings_path, settings, mode=0o400)
    report = {"schema_version": 1, "ok": False, "status": "running", "recipe": args.recipe, "revision": revision,
              "repeatability_report": report_path, "directory": directory, "settings": settings_path,
              "checks": {}, "measurements": [], "metric": "decoded 8-bit RGBA maximum absolute channel delta per pixel"}
    baseline_recipe = None
    try:
        for side in ("before", "after"):
            output = os.path.join(directory, side)
            record = {"check_report": os.path.join(output, "check.json"), "status": "creating-worktree"}
            report["checks"][side] = record
            write_json_atomic(report_path, report)
            worktree = agent_workspace.create_agent_worktree(repository, f"{run_id}-{side}", base=revision)
            record.update(worktree=worktree["path"], status="running")
            write_json_atomic(report_path, report)
            result = check_recipe(argparse.Namespace(
                **{**vars(args), "repository": worktree["path"], "output": output,
                   "asset_bundle": str(bundle) if bundle is not None else None},
            ), expected_revision=revision, settings_snapshot=settings, baseline_recipe=baseline_recipe)
            record.update(status=result["status"], returncode=result["returncode"])
            if not result["ok"]:
                if result["status"] == "interrupted":
                    raise KeyboardInterrupt
                if result["status"] == "timed-out":
                    report["issue"] = "wait_timeout"
                raise RuntimeError(f"{side} capture failed: {result['error']}")
            state = agent_workspace._worktree_record(worktree["path"])
            if state["head"] != revision or state["dirty"]:
                raise ValueError(f"{side} capture changed its pinned checkout")
            baseline_recipe = result["recipe_definition"]
        comparison = compare_runs(argparse.Namespace(
            before=report["checks"]["before"]["check_report"], after=report["checks"]["after"]["check_report"],
            output=os.path.join(directory, "repeatability-gallery"), allow_incompatible=False, pair=args.pair,
        ))
        report.update(viewer=comparison["viewer"], batch_report=comparison["batch_report"])
        for pair in comparison["pairs"]:
            report["measurements"].append(measure_pair(pair))
        report.update(ok=True, status="measured")
    except KeyboardInterrupt:
        report.update(status="interrupted", error="Repeatability check interrupted")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        report.update(status="incomplete", error=str(exc))
    finally:
        write_json_atomic(report_path, report)
    return report
