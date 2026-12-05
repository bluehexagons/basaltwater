"""Validate project-owned batches and build private, portable inspection galleries."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import uuid

from lib.agent_visuals import _directory, _image
from lib.atomic_io import read_json_file, write_bytes_atomic, write_json_atomic
from lib.validation import validate_filesystem_path, validate_no_control_characters
from lib.visual_compare_viewer import render_batch_viewer


MAX_BATCH_BYTES = 128 * 1024 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024
CATEGORIES = ("silhouette", "underside", "junction", "detail")
CAPTURE_FIELDS = {"image_path", "sha256", "width", "height"}
MISSING = object()


def _label(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise ValueError(f"{name} must be a nonempty string of at most 200 characters")
    validate_no_control_characters(value, name)
    return value


def _keys(value: object, field: str = "compare_keys") -> list[str]:
    if not isinstance(value, list) or not 1 <= len(value) <= 32:
        raise ValueError(f"{field} must contain 1–32 top-level observed settings keys")
    keys = [_label(key, "Comparison key") for key in value]
    if len(set(keys)) != len(keys):
        raise ValueError(f"{field} must be unique")
    return keys


def _expected_categories(value: object) -> list[str]:
    if not isinstance(value, list) or len(value) > 32:
        raise ValueError("expected_categories must contain at most 32 labels")
    categories = [_label(category, "Expected category") for category in value]
    if len(set(categories)) != len(categories):
        raise ValueError("expected_categories must be unique")
    return categories


def _require_retained_path(path: Path, evidence_root: Path) -> None:
    if not path.resolve().is_relative_to(evidence_root):
        raise ValueError(f"Review input must remain inside the recipe evidence directory: {path}")


def _first_difference(before, after, path: str) -> tuple[str, object, object]:
    """Locate a differing JSON value, preserving numeric types and missing fields."""
    if isinstance(before, dict) and isinstance(after, dict):
        items = ((key, before.get(key, MISSING), after.get(key, MISSING))
                 for key in sorted(before.keys() | after.keys()))
    elif isinstance(before, list) and isinstance(after, list):
        items = ((str(i), before[i] if i < len(before) else MISSING, after[i] if i < len(after) else MISSING)
                 for i in range(max(len(before), len(after))))
    else:
        return path, before, after
    for key, prior, current in items:
        if prior is MISSING or current is MISSING or json.dumps(prior, sort_keys=True) != json.dumps(current, sort_keys=True):
            token = key.replace("~", "~0").replace("/", "~1")
            return _first_difference(prior, current, f"{path}/{token}")
    return path, before, after


def _observed_values(before, after) -> str:
    def display(value):
        if value is MISSING:
            return "<missing>"
        rendered = json.dumps(value, sort_keys=True)
        return rendered if len(rendered) <= 240 else rendered[:239] + "…"

    return f"before {display(before)}, after {display(after)}"


def _compatibility(before: dict, after: dict, keys: list[str]) -> list[str]:
    issues = []
    for key in keys:
        prior, current = before.get(key, MISSING), after.get(key, MISSING)
        if any(value is MISSING or value is None for value in (prior, current)):
            issues.append(f"Missing observed setting: {key} ({_observed_values(prior, current)})")
        elif json.dumps(prior, sort_keys=True) != json.dumps(current, sort_keys=True):
            path, prior, current = _first_difference(prior, current, key)
            path = json.dumps(path)[1:-1]
            issues.append(f"Different observed setting: {path} ({_observed_values(prior, current)})")
    prior, current = [before["width"], before["height"]], [after["width"], after["height"]]
    if prior != current:
        issues.append(f"Different image dimensions ({_observed_values(prior, current)})")
    return issues


def _setting_changes(before: dict, after: dict, vary_keys: list[str]) -> list[dict]:
    changes = []
    for key in sorted((before.keys() | after.keys()) - CAPTURE_FIELDS):
        observations = {side: settings[key] for side, settings in (("before", before), ("after", after))
                        if key in settings}
        # Keep Python's JSON spelling in the viewer and in downloaded records.
        encoded = {side + "_json": json.dumps(value, sort_keys=True, ensure_ascii=False)
                   for side, value in observations.items()}
        if encoded.get("before_json") != encoded.get("after_json"):
            changes.append({"key": key, "planned": key in vary_keys, **observations, **encoded})
    return changes


def _crops(value: object) -> dict[str, list]:
    if not isinstance(value, list) or len(value) > 32:
        raise ValueError("A crop list accepts at most 32 named crops")
    crops = {}
    for crop in value:
        if not isinstance(crop, dict) or set(crop) != {"name", "rect"}:
            raise ValueError("Each crop requires name and rect")
        name = _label(crop["name"], "Crop name")
        rect = crop["rect"]
        if (name in crops or name == "Full image" or not isinstance(rect, list)
                or len(rect) != 4 or any(type(n) is not int for n in rect)):
            raise ValueError("Crops require unique names and integer [x, y, width, height]")
        if min(rect[:2]) < 0 or min(rect[2:]) <= 0:
            raise ValueError(f"Crop {name} requires a nonnegative origin and positive dimensions")
        crops[name] = rect
    return crops


def batch_identity(report: dict) -> str:
    version = report.get("identity_version", 1)
    identity = {"sequence": report.get("sequence")}
    if type(version) is not int or version not in (1, 2):
        raise ValueError("Unsupported batch identity version")
    if version == 1:
        identity["pairs"] = [{key: value for key, value in pair.items() if key != "setting_changes"}
                             for pair in report["pairs"]]
    else:
        identity.update(identity_version=version, compare_keys=report.get("compare_keys"), pairs=report["pairs"])
        if "source_runs" in report:
            identity["source_runs"] = report["source_runs"]
    if "expected_categories" in report:
        identity["expected_categories"] = report["expected_categories"]
    return hashlib.sha256(json.dumps(identity, sort_keys=True, allow_nan=False).encode()).hexdigest()


def review_batch(args: argparse.Namespace, *, evidence_root: Path | None = None) -> dict:
    """Reject incomplete/incompatible inputs before writing any review artifacts."""
    path = Path(os.path.abspath(os.path.expanduser(args.manifest)))
    if evidence_root is not None:
        evidence_root = evidence_root.resolve()
        _require_retained_path(path, evidence_root)
    validate_filesystem_path(str(path), must_exist=True)
    manifest = read_json_file(str(path), max_bytes=MAX_MANIFEST_BYTES)
    return build_batch(manifest, path.parent, args.output, allow_incompatible=args.allow_incompatible,
                       evidence_root=evidence_root)


def build_batch(
    manifest: object, base: Path, output: str | None, *, allow_incompatible: bool,
    evidence_root: Path | None = None, required_settings: dict[str, list[str]] | None = None,
    expected_hashes: dict[Path, str] | None = None, source_runs: dict | None = None, retain_manifest: bool = False,
) -> dict:
    if not isinstance(manifest, dict) or type(manifest.get("version")) is not int or manifest["version"] != 1:
        raise ValueError("Batch manifest requires version: 1")
    json.dumps(manifest, allow_nan=False)
    keys = _keys(manifest.get("compare_keys"))
    shared_crops = _crops(manifest.get("shared_crops", []))
    categories = _expected_categories(manifest["expected_categories"]) if "expected_categories" in manifest else CATEGORIES
    sequence = manifest.get("sequence")
    frame_ids = []
    if sequence is not None:
        if not isinstance(sequence, dict) or set(sequence) - {"fps", "pair_ids"}:
            raise ValueError("sequence requires fps and accepts optional pair_ids")
        fps = sequence.get("fps")
        if type(fps) not in (int, float) or not 0 < fps <= 60:
            raise ValueError("sequence fps must be greater than zero and at most 60")
        if "pair_ids" in sequence:
            frame_ids = sequence["pair_ids"]
            if not isinstance(frame_ids, list) or not 1 <= len(frame_ids) <= 256:
                raise ValueError("sequence pair_ids must contain 1–256 pair IDs")
            frame_ids = [_label(identity, "Sequence pair ID") for identity in frame_ids]
            if len(set(frame_ids)) != len(frame_ids):
                raise ValueError("sequence pair_ids must be unique")
    entries = manifest.get("pairs")
    if not isinstance(entries, list) or not 1 <= len(entries) <= 256:
        raise ValueError("Batch manifest requires 1–256 pairs")
    pairs, ids, total_bytes = [], set(), 0
    images, captured_hashes = {}, {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Each pair must be an object")
        identity = _label(entry.get("id"), "Pair id")
        if identity in ids:
            raise ValueError(f"Duplicate pair id: {identity}")
        ids.add(identity)
        pair = {"id": identity, "label": _label(entry.get("label", identity), "Pair label"),
                "category": _label(entry.get("category", "other"), "View category")}
        for field in ("group", "variant"):
            if field in entry:
                pair[field] = _label(entry[field], f"Pair {field}")
        vary_keys = _keys(entry["vary_keys"], "vary_keys") if "vary_keys" in entry else []
        pair_keys = keys
        if required_settings is not None:
            pair_keys = list(dict.fromkeys([*keys, *required_settings[identity]]))
            pair["compare_keys"] = pair_keys
        if "baseline_pair" in entry:
            pair["baseline_pair"] = _label(entry["baseline_pair"], "Baseline pair ID")
            quality_keys = entry.get("quality_keys", [])
            pair["quality_keys"] = _keys(quality_keys, "quality_keys") if quality_keys != [] else []
            if set(pair["quality_keys"]) - set(pair_keys) or CAPTURE_FIELDS.intersection(pair["quality_keys"]):
                raise ValueError(f"{identity}: quality_keys must name compared project observations")
        elif "quality_keys" in entry:
            raise ValueError(f"{identity}: quality_keys requires baseline_pair")
        if set(pair_keys).intersection(vary_keys):
            raise ValueError(f"{identity}: compare_keys and vary_keys must be disjoint")
        if CAPTURE_FIELDS.intersection(vary_keys):
            raise ValueError(f"{identity}: vary_keys must name project observations, excluding image path, hash and dimensions")
        if vary_keys:
            pair["vary_keys"] = vary_keys
        for side in ("before", "after"):
            capture = entry.get(side)
            if not isinstance(capture, dict) or not isinstance(capture.get("settings"), dict):
                raise ValueError(f"{identity}: {side} requires image and observed settings object")
            image_path = capture.get("image")
            if not isinstance(image_path, str) or not image_path:
                raise ValueError(f"{identity}: {side} image path is required")
            if "sha256" in capture and (not isinstance(capture["sha256"], str)
                                        or not re.fullmatch(r"[0-9a-f]{64}", capture["sha256"])):
                raise ValueError(f"{identity}: {side} sha256 must be a lowercase SHA-256 digest")
            validate_filesystem_path(image_path)
            image_path = Path(os.path.expanduser(image_path))
            capture_path = Path(os.path.abspath(base / image_path))
            if evidence_root is not None:
                if image_path.is_absolute():
                    raise ValueError(f"{identity}: {side} image path must be relative to the batch manifest")
                _require_retained_path(capture_path, evidence_root)
            pair[side] = _image(str(capture_path), capture["settings"])
            image = pair[side].pop("image")
            digest = pair[side]["metadata"]["sha256"]
            if "sha256" in capture and capture["sha256"] != digest:
                raise ValueError(f"{identity}: {side} capture differs from the manifest SHA-256: {capture_path}")
            if expected_hashes is not None and expected_hashes[capture_path] != digest:
                raise ValueError(f"{identity}: capture differs from the saved report: {capture_path}")
            if captured_hashes.setdefault(capture_path, digest) != digest:
                raise ValueError(f"{identity}: capture changed while building the batch: {capture_path}")
            if digest not in images:
                total_bytes += len(image)
                if total_bytes > MAX_BATCH_BYTES:
                    raise ValueError("Batch embedded images exceed 128 MiB; split the manifest")
                images[digest] = image
        pair["issues"] = _compatibility(pair["before"]["metadata"], pair["after"]["metadata"], pair_keys)
        before, after = (entry[side]["settings"] for side in ("before", "after"))
        pair["setting_changes"] = _setting_changes(before, after, vary_keys)
        changed_keys = {change["key"] for change in pair["setting_changes"]}
        for key in vary_keys:
            observed = _observed_values(before.get(key, MISSING), after.get(key, MISSING))
            if before.get(key) is None or after.get(key) is None:
                pair["issues"].append(f"Missing observed setting: {key} ({observed})")
            elif key not in changed_keys:
                pair["issues"].append(f"Expected a changed observed setting: {key} ({observed})")
        if pair["issues"] and not allow_incompatible:
            raise ValueError(f"{identity}: {'; '.join(pair['issues'])}; repair metadata/captures or use "
                             "--allow-incompatible for side-by-side inspection")
        refs = entry.get("crop_refs", [])
        if not isinstance(refs, list) or len(refs) > 32:
            raise ValueError("crop_refs must contain at most 32 shared crop names")
        refs = [_label(name, "Shared crop name") for name in refs]
        if len(set(refs)) != len(refs) or set(refs) - shared_crops.keys():
            raise ValueError(f"{identity}: crop_refs must name unique shared crops")
        crops = _crops(entry.get("crops", []))
        if set(refs).intersection(crops) or len(refs) + len(crops) > 32:
            raise ValueError(f"{identity}: a pair accepts up to 32 unique local and shared crops")
        if refs:
            pair["crop_refs"] = refs
        pair["crops"] = []
        for name, rect in {**{name: shared_crops[name] for name in refs}, **crops}.items():
            x, y, width, height = rect
            if any(
                x + width > pair[side]["metadata"]["width"] or y + height > pair[side]["metadata"]["height"]
                for side in ("before", "after")
            ):
                raise ValueError(f"{identity}: crop {name} lies outside a capture")
            pair["crops"].append({"name": name, "rect": rect})
        pairs.append(pair)
    if unknown := set(frame_ids) - ids:
        raise ValueError("Unknown sequence pair IDs: " + ", ".join(sorted(unknown)))
    by_id = {pair["id"]: pair for pair in pairs}
    for pair in pairs:
        if "baseline_pair" in pair:
            baseline = by_id.get(pair["baseline_pair"])
            if baseline is None or "baseline_pair" in baseline:
                raise ValueError(f"{pair['id']}: baseline_pair must name a different pair without a baseline")
            baseline_crops = _crops(baseline["crops"])
            if any(baseline_crops.get(crop["name"]) != crop["rect"] for crop in pair["crops"]):
                raise ValueError(f"{pair['id']}: each grid crop must use the same name and rectangle in the baseline")
    # Identity binds downloaded review records to the exact images, metadata and crops.
    records = [{**pair, "before": pair["before"]["metadata"], "after": pair["after"]["metadata"]} for pair in pairs]
    result = {"schema_version": 1, "identity_version": 2, "compare_keys": keys, "pairs": records,
              "missing_categories": sorted(set(categories) - {pair["category"] for pair in pairs}),
              "visual_correctness": "unverified"}
    if "expected_categories" in manifest:
        result["expected_categories"] = categories
    if sequence is not None:
        result["sequence"] = sequence
    if source_runs is not None:
        result["source_runs"] = source_runs
    result["batch_id"] = batch_identity(result)
    title = _label(manifest.get("title", "Batch visual review"), "Batch title")
    if retain_manifest:
        retained = {**manifest, "pairs": []}
        for entry, record in zip(entries, records, strict=True):
            pair = dict(entry)
            for side in ("before", "after"):
                pair[side] = {**entry[side], "sha256": record[side]["sha256"]}
            retained["pairs"].append(pair)
        manifest_bytes = (json.dumps(retained, ensure_ascii=True, separators=(",", ":")) + "\n").encode()
        if len(manifest_bytes) > MAX_MANIFEST_BYTES:
            raise ValueError("Expanded review manifest exceeds 1 MiB; split the import plan")
    directory = _directory(output, "batch-" + uuid.uuid4().hex[:12])
    viewer = os.path.join(directory, "index.html")
    with os.fdopen(os.open(viewer, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
        file.write(render_batch_viewer({**result, "title": title, "pairs": pairs, "images": images}))
    result.update(viewer=viewer, directory=directory, batch_report=os.path.join(directory, "batch.json"))
    write_json_atomic(result["batch_report"], result, mode=0o600)
    if retain_manifest:
        result["review_manifest"] = os.path.join(directory, "review.json")
        write_bytes_atomic(result["review_manifest"], manifest_bytes, mode=0o600)
    return result
