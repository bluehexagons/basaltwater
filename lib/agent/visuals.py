"""Private visual comparisons and repeatable captures in managed Git worktrees."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import stat
import struct
import subprocess
import time
import uuid

from lib import user_paths
from lib.agent import workspace as agent_workspace
from lib.atomic_io import read_json_file, write_json_atomic
from lib.remote_utils import run
from lib.tool_results import exception_issue, exit_status, from_report, report_artifacts, write_result
from lib.validation import validate_filesystem_path, validate_no_control_characters, validate_positive_integer
from lib.visual_compare_viewer import render_viewer
from lib.visual_evidence import add_evidence_options


MAX_IMAGE_BYTES = 16 * 1024 * 1024
MAX_IMAGE_PIXELS = 16 * 1024 * 1024


def add_check_options(parser: argparse.ArgumentParser) -> None:
    from lib.godot_qa_prepare import add_preparation_options

    parser.add_argument("--settings", help="Non-secret JSON settings to retain and pass to the recipe")
    parser.add_argument("--timeout", type=validate_positive_integer, default=600,
                        help="Deadline in seconds per recipe and optional headless import (1–3600)")
    parser.add_argument("--review-manifest", metavar="RELATIVE_JSON",
                        help="Build a review gallery from a batch manifest produced in the recipe evidence directory")
    add_preparation_options(parser)
    add_evidence_options(parser)


def add_revision_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--before", required=True, metavar="REVISION")
    parser.add_argument("--after", required=True, metavar="REVISION")


def add_revision_check_options(parser: argparse.ArgumentParser) -> None:
    add_revision_options(parser)
    parser.add_argument("--case-review", metavar="RELATIVE_JSON",
                        help="Build a cross-revision gallery from matching case review declarations in both evidence directories")


def add_visuals_parser(commands: argparse._SubParsersAction) -> None:
    parser = commands.add_parser("visuals", help="Check project rendering, compare PNG/PFM images or capture Git revisions")
    actions = parser.add_subparsers(dest="visuals_command", required=True)
    compare = actions.add_parser("compare", help="Build a self-contained before/after viewer")
    compare.add_argument("before")
    compare.add_argument("after")
    compare.add_argument("--before-settings")
    compare.add_argument("--after-settings")
    compare.add_argument("--exposure", type=float, default=0.0, help="PFM viewing exposure in stops, -32 through 32 (default 0)")
    compare.add_argument("--relative-floor", type=float, default=1e-6, help="PFM relative-error denominator floor (default 1e-6; not an acceptance threshold)")
    batch = actions.add_parser("batch", help="Build a review gallery from a project-owned capture manifest")
    batch.add_argument("manifest", help="Version 1 batch JSON; image paths are relative to this file")
    imports = actions.add_parser("import-captures", help="Build a review manifest and gallery from existing PNGs and JSON sidecars")
    imports.add_argument("plan", metavar="PLAN.json", help="Version 1 pairing plan; relative paths use its directory or the side's declared root")
    cases = actions.add_parser("compare-cases", help="Compare PNGs from two recipe case checkpoints by case ID")
    cases.add_argument("before", metavar="BEFORE_CASES.json")
    cases.add_argument("after", metavar="AFTER_CASES.json")
    cases.add_argument("--case", action="append", metavar="CASE_ID",
                       help="Compare this passed case only; repeat to select a subset, including from partial checkpoints")
    cases.add_argument("--layout", metavar="LAYOUT.json", help="Add labels and quality-grid links to the selected cases")
    for action in (imports, cases):
        action.add_argument("--mapping", required=True, metavar="MAPPING.json",
                            help="Version 1 project mapping from sidecar JSON Pointers to observations")
    runs = actions.add_parser("compare-runs", help="Build a gallery from two saved runs of the same recipe")
    runs.add_argument("before", metavar="BEFORE_CHECK.json")
    runs.add_argument("after", metavar="AFTER_CHECK.json")
    runs.add_argument("--pair", action="append", metavar="PAIR_ID",
                      help="Compare only this recipe pair ID; repeat to select a subset")
    for action in (batch, runs, imports, cases):
        action.add_argument("--allow-incompatible", action="store_true", help="Retain mismatched pairs for side-by-side inspection only")
    sheet = actions.add_parser("contact-sheet", help="Export selected pairs and named crops from a saved gallery as a PNG")
    sheet.add_argument("batch_report", metavar="BATCH.json", help="Saved batch report, or gallery index.html next to its batch.json")
    sheet.add_argument("--list", action="store_true", help="List exact pair IDs and crop names without exporting")
    sheet.add_argument("--pair", dest="selection", action="append", metavar="PAIR_ID", help="Include the full image pair; repeat to add rows")
    sheet.add_argument("--crop", dest="selection", action="append", nargs=2, metavar=("PAIR_ID", "NAME"),
                       help="Include a named crop for this pair; repeat to add rows")
    sheet.add_argument("--tile-size", nargs=2, type=validate_positive_integer, metavar=("WIDTH", "HEIGHT"),
                       help="Maximum tile dimensions in pixels, 64–2048 per side (default: 360 200)")
    sheet.add_argument("--quality-grid", action="store_true",
                       help="Put the linked baseline above each selected variant, with before and after as columns")
    capture = actions.add_parser("capture", help="Run the same capture command in two managed worktrees")
    capture.add_argument("--repository", default=".")
    add_revision_options(capture)
    capture.add_argument("--settings", required=True, metavar="JSON")
    capture.add_argument("--timeout", type=validate_positive_integer, default=600)
    capture.add_argument("capture_command", nargs=argparse.REMAINDER, metavar="COMMAND")
    check = actions.add_parser("check", help="Run a declared project recipe and retain environment evidence")
    check.add_argument("recipe", help="Recipe name in basaltwater-agent.json")
    check.add_argument("--repository", default=".")
    check.add_argument("--asset-lineage", metavar="RELATIVE_JSON",
                       help="Verify a recipe's Blender, export and runtime capture links alongside its review gallery")
    repeat = actions.add_parser("repeat", help="Capture one recipe twice at the same revision and measure pixel variation")
    repeat.add_argument("recipe", help="Capture recipe name in basaltwater-agent.json")
    repeat.add_argument("--repository", default=".")
    repeat.add_argument("--revision", default="HEAD", metavar="REVISION", help="Pinned Git revision (default: HEAD)")
    repeat.add_argument("--pair", action="append", metavar="PAIR_ID", help="Measure only this recipe pair ID; repeat to select a subset")
    pair = actions.add_parser("check-revisions", help="Run the same declared recipe in two isolated worktrees and compare case outcomes")
    pair.add_argument("recipe", help="Recipe name declared at both revisions")
    pair.add_argument("--repository", default=".")
    add_revision_check_options(pair)
    for action in (check, pair, repeat):
        add_check_options(action)
    check.add_argument("--performance-session", action="store_true", help="Retain before/active/after power, temperature, clock and workload snapshots")
    check.add_argument("--power-profile", choices=("performance", "power-saver"),
                       help="Hold this profile for the recipe using powerprofilesctl launch; implies --performance-session")
    add_evidence_options(capture)
    for action in (compare, batch, imports, cases, runs, sheet, capture, check, pair, repeat):
        action.add_argument("--output", help="New artifact directory; default: private managed state")
        action.add_argument("--json", action="store_true")


def validate_review_manifest(path: str, *, option: str = "--review-manifest") -> None:
    validate_filesystem_path(path)
    relative = Path(path)
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        raise ValueError(f"{option} must name a file relative to the evidence directory")


def _settings(path: str | None) -> dict:
    if path is None:
        return {}
    value = read_json_file(os.path.abspath(os.path.expanduser(path)), max_bytes=64 * 1024)
    if not isinstance(value, dict):
        raise ValueError("Capture settings must be a JSON object")
    # Python's JSON reader accepts NaN/Infinity; the browser's JSON parser does
    # not. Reject them before creating evidence or worktrees.
    json.dumps(value, allow_nan=False)
    return value


def _settings_unchanged(path: str, expected: dict) -> bool:
    """Compare JSON values and types, ignoring whitespace and object ordering."""
    actual = read_json_file(path, max_bytes=512 * 1024)
    # Python equality equates True with 1 and 1 with 1.0, including in nested
    # containers. Serialized JSON preserves those meaningful setting changes.
    return json.dumps(actual, sort_keys=True, allow_nan=False) == json.dumps(
        expected, sort_keys=True, allow_nan=False,
    )


def read_png_capture(path: str) -> tuple[bytes, dict]:
    resolved = os.path.abspath(os.path.expanduser(path))
    validate_filesystem_path(resolved, must_exist=True)
    descriptor = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("Capture must be a regular PNG file")
        with os.fdopen(descriptor, "rb") as file:
            descriptor = -1
            content = file.read(MAX_IMAGE_BYTES + 1)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if len(content) > MAX_IMAGE_BYTES:
        raise ValueError("PNG capture exceeds 16 MiB")
    if len(content) < 33 or content[:8] != b"\x89PNG\r\n\x1a\n" or content[12:16] != b"IHDR":
        raise ValueError("Capture must have a PNG header")
    width, height = struct.unpack(">II", content[16:24])
    if not width or not height or max(width, height) > 16384 or width * height > MAX_IMAGE_PIXELS:
        raise ValueError("PNG dimensions must be positive, at most 16384 per side and 16 megapixels")
    return content, {"image_path": resolved, "width": width, "height": height,
                     "sha256": hashlib.sha256(content).hexdigest()}


def _image(path: str, metadata: dict) -> dict:
    content, observation = read_png_capture(path)
    return {"image": "data:image/png;base64," + base64.b64encode(content).decode("ascii"),
            "label": str(metadata.get("revision") or os.path.basename(observation["image_path"])),
            "metadata": {**metadata, **observation}}


def _directory(output: str | None, run_id: str) -> str:
    if output:
        destination = os.path.abspath(os.path.expanduser(output))
        validate_filesystem_path(destination)
        os.makedirs(os.path.dirname(destination), exist_ok=True)
    else:
        home = user_paths.effective_home()
        parent = agent_workspace._managed_root(
            home, os.path.join(home, ".local/state/basaltwater/visuals"), create=True,
        )
        destination = os.path.join(parent, run_id)
    os.mkdir(destination, mode=0o700)  # Never overwrite another run's evidence.
    return destination


def _write_viewer(directory: str, before: dict, after: dict) -> dict:
    path = os.path.join(directory, "index.html")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write(render_viewer(before, after))
    return {"viewer": path, "before": before["metadata"], "after": after["metadata"]}


def compare_captures(args: argparse.Namespace) -> dict:
    if any(os.path.splitext(path)[1].lower() == ".pfm" for path in (args.before, args.after)):
        from lib.visual_compare_pfm import compare_pfm

        return compare_pfm(args)
    before = _image(args.before, _settings(args.before_settings))
    after = _image(args.after, _settings(args.after_settings))
    directory = _directory(args.output, "compare-" + uuid.uuid4().hex[:12])
    result = _write_viewer(directory, before, after)
    write_json_atomic(os.path.join(directory, "comparison.json"), result)
    return result


def resolve_revision_pair(repository: str, before: str, after: str) -> tuple[str, dict[str, str]]:
    root = agent_workspace._repository_root(repository)
    # Resolve both refs before creating anything. Branch changes during a build
    # cannot change which commits the two runs use.
    commits = {side: agent_workspace._validate_base(root, ref) for side, ref in (("before", before), ("after", after))}
    return root, commits


def capture_revisions(args: argparse.Namespace) -> dict:
    command = list(args.capture_command)
    if command and command[0] == "--":
        command.pop(0)
    if not command or not any("{output}" in arg for arg in command):
        raise ValueError("Supply a capture argv after -- that writes a PNG to {output}")
    for argument in command:
        validate_no_control_characters(argument, "Capture argument")
    if not command[0]:
        raise ValueError("Capture executable cannot be empty")
    if not 0 < args.timeout <= 3600:
        raise ValueError("Capture timeout must be from 1 through 3600 seconds")
    settings = _settings(args.settings)
    repository, commits = resolve_revision_pair(args.repository, args.before, args.after)
    run_id = "visual-" + uuid.uuid4().hex[:12]
    directory = _directory(args.output, run_id)
    settings_path = os.path.join(directory, "settings.json")
    # Compact serialization bounds whitespace expansion. Escaped Unicode can
    # still expand the caller's bounded UTF-8 input, so allow that internally.
    write_json_atomic(settings_path, settings, mode=0o400, indent=None)
    result = {"ok": False, "directory": directory, "captures": {}, "command": command}
    manifest_path = os.path.join(directory, "capture.json")
    images = {}
    try:
        for side in ("before", "after"):
            worktree = agent_workspace.create_agent_worktree(
                repository, f"{run_id}-{side}", base=commits[side],
            )
            record = {"revision": commits[side], "requested_revision": getattr(args, side),
                      "worktree": worktree["path"], "settings": settings, "status": "running",
                      "verification": {"status": "unverified"}}
            result["captures"][side] = record
            write_json_atomic(manifest_path, result)
            output = os.path.join(directory, side + ".png")
            receipt_path = os.path.join(directory, side + ".receipt.json")
            environment = {**os.environ, "BASALTWATER_VISUAL_EVIDENCE": directory,
                           "BASALTWATER_VISUAL_SETTINGS": settings_path,
                           "BASALTWATER_VISUAL_REVISION": commits[side],
                           "BASALTWATER_VISUAL_RECEIPT": receipt_path,
                           "BASALTWATER_VISUAL_VERIFY": "1" if args.verify_evidence or args.require_artifact_kind else "0"}
            argv = [arg.replace("{output}", output).replace("{settings}", settings_path) for arg in command]
            started = time.monotonic()
            log_path = os.path.join(directory, side + ".log")
            record["log"] = log_path
            try:
                descriptor = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "w", encoding="utf-8") as log:
                    completed = run(
                        argv, cwd=str(worktree["path"]), env=environment, timeout=args.timeout, check=False,
                        stdout=log, stderr=subprocess.STDOUT, input_data="",
                    )
                record["exit_status"] = completed.returncode
                if completed.returncode != 0:
                    raise RuntimeError(f"{side} capture failed; inspect {log_path}")
                if not _settings_unchanged(settings_path, settings):
                    raise RuntimeError(f"{side} capture changed the shared settings; refusing an inconsistent comparison")
                if args.verify_evidence or args.require_artifact_kind:
                    from lib.visual_evidence import verify_receipt

                    record["verification"] = verify_receipt(receipt_path, str(worktree["path"]), commits[side], settings, args.require_artifact_kind)
                images[side] = _image(output, record)
                record.update(status="captured", duration_seconds=round(time.monotonic() - started, 3))
                images[side]["metadata"].update(record)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                record["status"] = "failed"
                raise
        result.update(_write_viewer(directory, images["before"], images["after"]))
        result["ok"] = True
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        result["error"] = str(exc)
        if isinstance(exc, TimeoutError):
            result["issue"] = "wait_timeout"
    finally:
        write_json_atomic(manifest_path, result)
    return result


def run_visuals_command(args: argparse.Namespace) -> int:
    try:
        if args.visuals_command == "check":
            from lib.agent.visual_check import check_recipe

            result = check_recipe(args)
        elif args.visuals_command == "check-revisions":
            from lib.agent.visual_revision_check import check_revisions

            result = check_revisions(args)
        elif args.visuals_command == "batch":
            from lib.agent.visual_batch import review_batch

            result = review_batch(args)
        elif args.visuals_command == "import-captures":
            from lib.agent.visual_import import import_captures

            result = import_captures(args)
        elif args.visuals_command == "compare-cases":
            from lib.agent.visual_import import compare_case_captures

            result = compare_case_captures(args)
        elif args.visuals_command == "compare-runs":
            from lib.agent.visual_run_compare import compare_runs

            result = compare_runs(args)
        elif args.visuals_command == "repeat":
            from lib.agent.visual_repeat import repeat_recipe

            result = repeat_recipe(args)
        elif args.visuals_command == "contact-sheet":
            from lib.agent.visual_contact_sheet import export_contact_sheet

            result = export_contact_sheet(args)
        else:
            result = capture_revisions(args) if args.visuals_command == "capture" else compare_captures(args)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        result = {"ok": False, "issue": exception_issue(exc), "error": str(exc)}
    if result.get("ok") is False:
        result.update(stage=args.visuals_command, effect="partial" if result.get("directory") else
                      "none" if result.get("issue") == "invalid_input" else "unknown")
    result = from_report(result, ok=result.get("ok") is not False, issue="visual_check_failed",
                         error="The visual operation failed. Inspect its evidence.")
    if args.json:
        files = {"viewer": ("visual_review", "text/html"), "report": ("visual_report", "application/json"),
                 "review_manifest": ("visual_review_manifest", "application/json"),
                 "batch_report": ("visual_batch_report", "application/json"), "contact_sheet": ("contact_sheet", "image/png"),
                 "repeatability_report": ("repeatability_report", "application/json"),
                 "asset_lineage_report": ("asset_lineage", "application/json"),
                 "comparison_report": ("comparison_report", "application/json"), "log": ("job_log", "text/plain")}
        artifacts = report_artifacts(result, files)
        artifacts.extend(report_artifacts(result.get("review") or {}, files))
        if args.visuals_command == "capture" and result.get("directory"):
            artifacts.extend(report_artifacts({"manifest": os.path.join(result["directory"], "capture.json")},
                                              {"manifest": ("capture_report", "application/json")}))
        for side in ("before", "after"):
            artifacts.extend(report_artifacts(result.get(side) or {}, {"path": ("render", "image/png")}))
        return write_result({**result, "artifacts": artifacts})
    elif args.visuals_command == "repeat" and result.get("repeatability_report"):
        if result["ok"]:
            for pair in result["measurements"]:
                overall = pair["overall"]
                print(f"{pair['id']}  {overall['changed_pixels']:,} / {overall['pixels']:,} changed pixels")
                for crop in pair["crops"]:
                    print(f"  {crop['name']}  {crop['changed_pixels']:,} / {crop['pixels']:,} changed pixels")
        else:
            print(f"Error: {result['error']}")
        print(f"Repeatability report: {result['repeatability_report']}")
    elif result.get("review_manifest"):
        print(result["review_manifest"])
        print(result["viewer"])
    elif result.get("viewer"):
        print(result["viewer"])
    elif result.get("contact_sheet"):
        print(result["contact_sheet"])
    elif args.visuals_command == "contact-sheet" and result.get("ok"):
        for pair in result["choices"]:
            print(pair["id"])
            if "baseline_pair" in pair:
                print(f"  Quality grid baseline: {pair['baseline_pair']}")
            for name in pair["crops"]:
                print(f"  {name}")
    elif result.get("comparison_report"):
        print(f"{result['status']}: {result['comparison_report']}")
        if result.get("review"):
            print(f"Review gallery: {result['review']['viewer']}")
        if result.get("error"):
            print(result["error"])
    elif result.get("ok"):
        print(f"Project recipe passed: {result['recipe']} ({result['elapsed_seconds']}s)")
        print(f"Evidence: {result['directory']}")
        if result.get("review"):
            print(f"Review gallery: {result['review']['viewer']}")
        if result.get("asset_lineage_report"):
            print(f"Asset lineage: {result['asset_lineage_report']}")
        print("Review project observations for renderer, GPU and image-content verification")
    else:
        print(f"Error: {result['error']}")
        if result.get("directory"):
            print(f"Capture evidence retained: {result['directory']}")
    return exit_status(result)
