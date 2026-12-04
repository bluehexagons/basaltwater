"""Verify project-declared links from Blender inspection to exports and runtime captures."""

from __future__ import annotations

from pathlib import Path

from lib.agent_visual_batch import _label, _require_retained_path
from lib.agent_visuals import read_png_capture
from lib.atomic_io import read_json_file
from lib.validation import validate_filesystem_path
from lib.visual_batch_records import recorded_capture
from lib.visual_evidence import MAX_VISUAL_ARTIFACT_TOTAL, verify_artifact_bytes


def _relative(root: Path, name: object, label: str) -> Path:
    if not isinstance(name, str):
        raise ValueError(f"{label} requires a relative path")
    validate_filesystem_path(name)
    relative = Path(name)
    if not relative.parts or relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"{label} requires a relative path without parent traversal")
    candidate = root / relative
    _require_retained_path(candidate, root)
    return candidate


def verify_asset_lineage(manifest: str, directory: str, repository: str, batch: dict) -> dict:
    evidence, checkout = Path(directory).resolve(), Path(repository).resolve()
    path = _relative(evidence, manifest, "Asset lineage manifest")
    data = read_json_file(str(path), max_bytes=1024 * 1024)
    if (not isinstance(data, dict) or set(data) != {"version", "assets"} or type(data["version"]) is not int
            or data["version"] != 1 or not isinstance(data["assets"], list) or not 1 <= len(data["assets"]) <= 64):
        raise ValueError("Asset lineage requires version 1 and 1–64 assets")
    pairs = {pair["id"]: pair for pair in batch["pairs"]}
    assets, identities, files, captures = [], set(), {}, {}
    remaining = MAX_VISUAL_ARTIFACT_TOTAL

    def verify_file(path: Path, digest: object) -> dict:
        nonlocal remaining
        if path not in files:
            size = verify_artifact_bytes(path, digest, remaining)
            remaining -= size
            files[path] = {"path": str(path), "sha256": digest, "bytes": size}
        elif files[path]["sha256"] != digest:
            raise ValueError(f"Conflicting lineage hashes: {path}")
        return files[path]

    for asset in data["assets"]:
        if not isinstance(asset, dict) or set(asset) != {"id", "inspection", "exports", "captures"}:
            raise ValueError("Each asset requires id, inspection, exports and captures")
        identity = _label(asset["id"], "Asset ID")
        if identity in identities:
            raise ValueError(f"Duplicate asset ID: {identity}")
        identities.add(identity)
        report_path = _relative(evidence, asset["inspection"], "Blender inspection report")
        report = read_json_file(str(report_path), max_bytes=16 * 1024 * 1024)
        inspection = report.get("inspection") if isinstance(report, dict) else None
        if (not isinstance(inspection, dict) or report.get("schema_version") != 1 or report.get("ok") is not True
                or not isinstance(report.get("source"), str) or not isinstance(inspection.get("scene"), str)
                or not isinstance(inspection.get("view_layer"), str) or type(inspection.get("frame")) is not int):
            raise ValueError(f"{identity}: expected a successful Blender inspection with scene, view layer and frame")
        source = Path(report["source"])
        validate_filesystem_path(str(source))
        if (not source.is_absolute() or source.suffix.lower() != ".blend"
                or not any(source.resolve().is_relative_to(root) for root in (evidence, checkout))):
            raise ValueError(f"{identity}: inspected .blend checkpoint must be in the evidence or repository directory")
        checkpoint = verify_file(source, report.get("source_sha256"))
        if not isinstance(asset["exports"], list) or not 1 <= len(asset["exports"]) <= 64:
            raise ValueError(f"{identity}: supply 1–64 exported files")
        exports = []
        for export in asset["exports"]:
            if not isinstance(export, dict) or set(export) - {"path", "sha256", "root"} or "path" not in export or "sha256" not in export:
                raise ValueError(f"{identity}: exported files require path and sha256, with an optional root")
            root = export.get("root", "evidence")
            if root not in ("evidence", "repository"):
                raise ValueError(f"{identity}: export root must be evidence or repository")
            export_path = _relative(evidence if root == "evidence" else checkout, export["path"], "Export")
            exports.append(verify_file(export_path, export["sha256"]))
        if not isinstance(asset["captures"], list) or not 1 <= len(asset["captures"]) <= 64:
            raise ValueError(f"{identity}: supply 1–64 runtime capture references")
        runtime = []
        for capture in asset["captures"]:
            if (not isinstance(capture, dict) or set(capture) != {"pair", "side"}
                    or not isinstance(capture["pair"], str) or capture["side"] not in ("before", "after")
                    or capture["pair"] not in pairs):
                raise ValueError(f"{identity}: runtime reference requires a gallery pair ID and before or after side")
            pair_id, side = capture["pair"], capture["side"]
            key = (pair_id, side)
            if key not in captures:
                capture_path, digest = recorded_capture(pairs[pair_id], side)
                _require_retained_path(capture_path, evidence)
                _, observed = read_png_capture(str(capture_path))
                if observed["sha256"] != digest:
                    raise ValueError(f"{identity}: runtime capture differs from the gallery: {capture_path}")
                captures[key] = {**pairs[pair_id][side], "pair": pair_id, "side": side}
            runtime.append(captures[key])
        assets.append({"id": identity, "inspection_report": str(report_path), "checkpoint": checkpoint,
                       "scene": inspection["scene"], "view_layer": inspection["view_layer"],
                       "frame": inspection["frame"], "frame_subframe": inspection.get("frame_subframe"),
                       "exports": exports, "captures": runtime})
    return {"schema_version": 1, "ok": True, "manifest": str(path), "batch_id": batch["batch_id"], "assets": assets,
            "scope": "checkpoint, export and capture bytes checked; source-to-export and runtime usage links declared by recipe"}
