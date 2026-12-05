"""Isolated, deliberate Blender asset inspection with retained failure evidence."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import math
import os
from pathlib import Path
import shutil
import stat
import subprocess
import time

from desktop import blender_inspect_scene
from lib.agent_blender import _directory, _environment
from lib.agent_visuals import _image
from lib.atomic_io import read_json_file, write_json_atomic
from lib.blender_inputs import VIEW_MODES, VIEW_NAMES, assembly_inputs, uv_settings, view_plan
from lib.remote_utils import is_dry_run, run
from lib.validation import validate_filesystem_path, validate_no_control_characters


def _source_hash(path: str) -> str:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise ValueError("Inspection inputs must be regular files")
        return hashlib.file_digest(file, "sha256").hexdigest()


def _scene_retry(args: argparse.Namespace, source: str, dependencies: list[str], failure: dict) -> dict:
    scenes_with_layer = failure.get("matching_scenes_with_view_layer", [])
    candidates = [*scenes_with_layer, *failure.get("matching_scenes", [])]
    scene = next((name for name in candidates if isinstance(name, str) and 0 < len(name) <= 200
                  and all(ord(character) >= 32 and character != "\x7f" for character in name)), None)
    if scene is None:
        return {}
    layer = args.view_layer if scene in scenes_with_layer else None
    argv = ["basaltw", "agent", "blender", "inspect", source, f"--scene={scene}"]
    for option, value in (("view-layer", layer), ("size", args.size), ("timeout", args.timeout),
                          ("support-tolerance", args.support_tolerance), ("close-ups", args.close_ups or None)):
        if value is not None:
            argv.append(f"--{option}={value}")
    for option, path in (("view-plan", args.view_plan), ("uv-settings", args.uv_settings)):
        if path is not None:
            argv.append(f"--{option}={os.path.abspath(os.path.expanduser(path))}")
    for option, values in (("dependency", dependencies), ("object", args.objects), ("close-up", args.close_up)):
        argv.extend(f"--{option}={value}" for value in values)
    for option, pairs in (("intersect", args.intersect), ("allow-intersection", args.allow_intersection), ("support", args.support)):
        for pair in pairs:
            argv.extend((f"--{option}", *pair))
    for option, enabled in (("render-views", args.render_views), ("material-slots", args.material_slots), ("json", args.json)):
        if enabled:
            argv.append(f"--{option}")
    # Use the default managed destination; the original output already exists.
    return {"retry_scene": scene, "retry_view_layer": layer, "retry_argv": argv}


def inspect_blender(args: argparse.Namespace) -> dict:
    if type(args.timeout) is not int or not 1 <= args.timeout <= 3600:
        raise ValueError("Inspection timeout must be 1–3600 seconds")
    if args.size is not None and (type(args.size) is not int or not 64 <= args.size <= 2048):
        raise ValueError("Diagnostic size must be 64–2048 pixels")
    if type(args.close_ups) is not int or not 0 <= args.close_ups <= 32:
        raise ValueError("Close-up count must be 0–32")
    if len(args.close_up) > 32 or len(set(args.close_up)) != len(args.close_up) or any(
        type(identity) is not int or not 1 <= identity <= 256 for identity in args.close_up
    ):
        raise ValueError("Supply up to 32 unique finding IDs from 1–256")
    if args.material_slots and not (args.render_views or args.view_plan):
        raise ValueError("--material-slots requires --render-views or --view-plan")
    if is_dry_run():
        raise ValueError("Blender inspection requires execution")
    source = os.path.abspath(os.path.expanduser(args.source))
    for option, name in (("--scene", args.scene), ("--view-layer", args.view_layer)):
        if name is not None:
            if Path(source).suffix.lower() != ".blend":
                raise ValueError(f"{option} requires a .blend source")
            if not name or len(name) > 200:
                raise ValueError(f"{option} must be a nonempty name of at most 200 characters")
            validate_no_control_characters(name, option)
    validate_filesystem_path(source, must_exist=True)
    digest = _source_hash(source)
    assembly = assembly_inputs(source)
    dependencies = [os.path.abspath(os.path.expanduser(path)) for path in args.dependency]
    if len(dependencies) > 256:
        raise ValueError("Inspect at most 256 declared companion files")
    for path in dependencies:
        validate_filesystem_path(path, must_exist=True)
    inputs = {path: _source_hash(path) for path in {source, *dependencies, *(part["source"] for part in assembly)}}

    def read_settings(option, reader):
        if option is None:
            return None
        path = os.path.abspath(os.path.expanduser(option))
        validate_filesystem_path(path, must_exist=True)
        inputs[path] = _source_hash(path)
        data = reader(path)
        if _source_hash(path) != inputs[path]:
            raise ValueError("Inspection settings changed during input validation")
        return data

    plan = read_settings(args.view_plan, view_plan) or {}
    uv = read_settings(args.uv_settings, uv_settings)
    render_views = bool(args.render_views or plan)
    size = args.size if args.size is not None else plan.get("size", 512)
    modes = (*VIEW_MODES, "materials") if args.material_slots else VIEW_MODES
    if not math.isfinite(args.support_tolerance) or args.support_tolerance <= 0:
        raise ValueError("Support tolerance must be finite and positive")
    objects = args.objects
    pairs, allowed = args.intersect, args.allow_intersection
    if len(objects) > 256 or len(pairs) > 32 or len(allowed) > 32 or len(args.support) > 32:
        raise ValueError("Inspect at most 256 objects and 32 intersection pairs")
    for name in [*objects, *(name for pair in pairs + allowed + args.support for name in pair)]:
        if not isinstance(name, str) or not name or len(name) > 200:
            raise ValueError("Object names must be nonempty strings of at most 200 characters")
        validate_no_control_characters(name, "Object name")
    if any(a == b for a, b in pairs + allowed + args.support):
        raise ValueError("Intersection checks require two distinct objects")
    if any(set(pair) not in [set(item) for item in pairs] for pair in allowed):
        raise ValueError("Allowed intersections must also be designated with --intersect")
    executable = shutil.which("blender")
    if not executable:
        raise RuntimeError("Blender is not on PATH; select --blender in setup")
    directory = _directory(args.output)
    request = {"source": source, "scene": args.scene, "view_layer": args.view_layer,
               "objects": objects, "intersections": pairs,
               "allowed_intersections": allowed, "render_views": render_views, "size": size,
               "views": plan.get("views"), "modes": modes, "close_ups": args.close_ups, "close_up_ids": args.close_up, "uv": uv,
               "assembly": assembly, "supports": args.support, "support_tolerance": args.support_tolerance}
    write_json_atomic(os.path.join(directory, "request.json"), request, mode=0o600)
    command = [executable, "--background", "--factory-startup", "--disable-autoexec", "--threads", "2",
               "--python-exit-code", "1", "--python", str(Path(blender_inspect_scene.__file__).resolve()), "--", directory]
    report = {"schema_version": 1, "ok": False, "directory": directory, "source": source,
              "source_sha256": digest, "input_sha256": inputs, "command": command, "timeout": args.timeout,
              "started_at": datetime.now(timezone.utc).isoformat(), "returncode": None,
              "visual_correctness": "unverified", "consumer_appearance": "unverified"}
    log_path = os.path.join(directory, "blender.log")
    report["log"] = log_path
    inspection_path = os.path.join(directory, "inspection.json")
    started = time.monotonic()
    try:
        environment = _environment(directory)
        with os.fdopen(os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as log:
            completed = run(command, cwd=directory, env=environment, timeout=args.timeout, check=False,
                            stdout=log, stderr=subprocess.STDOUT, input_data="")
        report["returncode"] = completed.returncode
        if completed.returncode:
            if os.path.isfile(inspection_path):
                failure = read_json_file(inspection_path, max_bytes=16 * 1024 * 1024)
                if (isinstance(failure, dict) and failure.get("schema_version") == 1
                        and failure.get("issue") in ("unknown_scene", "unknown_view_layer", "unknown_scene_objects",
                                                     "unavailable_evaluated_meshes", "no_evaluated_meshes")
                        and isinstance(failure.get("error"), str) and failure["error"]):
                    report["issue"] = failure["issue"]
                    report["inspection"] = failure
                    if failure["issue"] == "unknown_scene_objects":
                        report.update(_scene_retry(args, source, dependencies, failure))
                    raise RuntimeError(failure["error"])
            raise RuntimeError(f"Blender exited with status {completed.returncode}; inspect {log_path}")
        inspection = read_json_file(inspection_path, max_bytes=16 * 1024 * 1024)
        if (not isinstance(inspection, dict) or inspection.get("schema_version") != 1
                or not isinstance(inspection.get("objects"), list)
                or not isinstance(inspection.get("scene"), str) or not isinstance(inspection.get("view_layer"), str)):
            raise ValueError("Blender did not produce a supported inspection report")
        if args.scene is not None and inspection["scene"] != args.scene:
            raise ValueError("Blender inspected a different scene from the request")
        if args.view_layer is not None and inspection["view_layer"] != args.view_layer:
            raise ValueError("Blender inspected a different view layer from the request")
        report["inspection"] = inspection
        if render_views or args.close_ups or args.close_up:
            names = [view["name"] for view in plan["views"]] if plan else VIEW_NAMES
            expected = [f"{name}-{mode}.png" for name in names for mode in modes] if render_views else []
            close_up_ids = args.close_up or [item["id"] for item in inspection["findings"]["items"][:args.close_ups]]
            expected.extend(f"finding-{identity:03}.png" for identity in close_up_ids)
            settings = {item["image"]: item for item in inspection.get("images", [])}
            if set(expected) != settings.keys():
                raise ValueError("Blender did not report all requested diagnostic renders")
            report["images"] = {Path(filename).stem: _image(os.path.join(directory, filename), settings[filename])["metadata"]
                                for filename in expected}
            if any((item["width"], item["height"]) != (size, size) for item in report["images"].values()):
                raise ValueError("Diagnostic render dimensions differ from the request")
            if expected:
                scene = os.path.join(directory, "diagnostics.blend")
                if not os.path.isfile(scene):
                    raise ValueError("Blender did not save the diagnostic scene")
                report["scene"] = scene
        if render_views:
            report["view_plan"] = os.path.join(directory, "views.json")
            view_plan(report["view_plan"])
        if _source_hash(source) != digest:
            raise ValueError("Source changed during inspection; recapture from a stable checkpoint")
        if any(_source_hash(path) != expected for path, expected in inputs.items()):
            raise ValueError("Inspection input changed; recapture from stable geometry, companions and settings")
        report["ok"] = True
    except TimeoutError:
        report["issue"] = "wait_timeout"
        report["error"] = f"Blender inspection timed out after {args.timeout} seconds; inspect {log_path}"
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        report["error"] = str(exc)
    except KeyboardInterrupt:
        report["error"] = "Blender inspection interrupted"
    report["elapsed_seconds"] = round(time.monotonic() - started, 3)
    if os.path.isfile(inspection_path):
        report["inspection_file"] = inspection_path
    report["report"] = os.path.join(directory, "report.json")
    write_json_atomic(report["report"], report, mode=0o600)
    return report
