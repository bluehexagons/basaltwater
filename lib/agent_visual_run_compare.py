"""Pair retained captures from two successful runs of the same visual recipe."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from lib.agent_visual_batch import CAPTURE_FIELDS, _crops, _keys, _label, _require_retained_path, build_batch
from lib.atomic_io import read_json_file
from lib.visual_batch_records import read_batch_report, recorded_capture, report_path


def _load_run(path: Path) -> tuple[dict, dict, dict]:
    check = read_json_file(str(path), max_bytes=16 * 1024 * 1024)
    if (not isinstance(check, dict) or type(check.get("schema_version")) is not int
            or check["schema_version"] != 1 or check.get("ok") is not True
            or not isinstance(check.get("review"), dict) or not isinstance(check["review"].get("batch_report"), str)):
        raise ValueError(f"Expected a successful visual check report with a review gallery: {path}")
    recipe = _label(check.get("recipe"), "Recipe name")
    batch_path = path.parent / check["review"]["batch_report"]
    _require_retained_path(batch_path, path.parent.resolve())
    batch, pairs = read_batch_report(batch_path)
    if batch["batch_id"] != check["review"].get("batch_id"):
        raise ValueError(f"Saved batch ID does not match the visual check report: {path}")
    return {"recipe": recipe, "report": str(path), "batch_report": str(batch_path),
            "batch_id": batch["batch_id"], "revision": check.get("revision")}, batch, pairs


def compare_runs(args: argparse.Namespace) -> dict:
    paths = {side: report_path(getattr(args, side)) for side in ("before", "after")}
    sources, batches, pairs = {}, {}, {}
    for side, path in paths.items():
        sources[side], batches[side], pairs[side] = _load_run(path)
    if sources["before"]["recipe"] != sources["after"]["recipe"]:
        raise ValueError("Both reports must be for the same visual recipe")
    before, after = pairs["before"], pairs["after"]
    if before.keys() != after.keys():
        raise ValueError(f"Recipe pair IDs differ. Missing from before: {sorted(after.keys() - before.keys())}. "
                         f"Missing from after: {sorted(before.keys() - after.keys())}")
    keys = _keys(batches["before"].get("compare_keys"))
    if set(keys) != set(_keys(batches["after"].get("compare_keys"))):
        raise ValueError("Recipe reports declare different compare_keys")

    ordered = []
    baselines, required, hashes = {}, {}, {}
    shared_crops: dict[str, list | None] = {}
    for identity, prior in before.items():
        current = after[identity]
        vary = [_keys(pair["vary_keys"], "vary_keys") if "vary_keys" in pair else [] for pair in (prior, current)]
        if (set(vary[0]) != set(vary[1]) or CAPTURE_FIELDS.intersection(vary[0])
                or set(keys).intersection(vary[0])):
            raise ValueError(f"{identity}: reports must declare the same project observations in vary_keys")
        if prior.get("issues") != [] or current.get("issues") != []:
            raise ValueError(f"{identity}: both source pairs must have passed their original compatibility checks")
        crops = _crops(prior.get("crops"))
        for name, rect in _crops(current.get("crops")).items():
            if crops.setdefault(name, rect) != rect:
                raise ValueError(f"{identity}: crop {name!r} uses different rectangles across runs")
        common = {field: current[field] for field in ("category", "group") if field in current}
        common["crops"] = [{"name": name, "rect": rect} for name, rect in crops.items()]
        crop_refs = [pair.get("crop_refs", []) for pair in (prior, current)]
        if any(not isinstance(refs, list) for refs in crop_refs):
            raise ValueError(f"{identity}: saved crop_refs must be arrays")
        refs = [name for name in crops if all(name in refs for refs in crop_refs)]
        for name in refs:
            if shared_crops.setdefault(name, crops[name]) != crops[name]:
                shared_crops[name] = None
        if refs:
            common["crop_refs"] = refs
        for capture_side in ("before", "after"):
            entry = dict(common)
            for run_side, pair in (("before", prior), ("after", current)):
                path, digest = recorded_capture(pair, capture_side)
                _require_retained_path(path, paths[run_side].parent.resolve())
                if hashes.setdefault(path, digest) != digest:
                    raise ValueError(f"{identity}: conflicting hashes for saved capture {path}")
                entry[run_side] = {"image": str(path), "settings": {key: value for key, value in pair[capture_side].items()
                                                                  if key not in CAPTURE_FIELDS}}
            if capture_side == "before":
                # A recipe can use the same baseline for several variants.
                signature = json.dumps(entry, sort_keys=True)
                baseline = baselines.get(signature)
                if baseline is not None:
                    required[baseline].extend(vary[0])
                    continue
                baseline = f"{identity[:180]}/baseline"
                suffix = 1
                while baseline in before or baseline in required:
                    baseline = f"{identity[:180]}/baseline-{suffix}"
                    suffix += 1
                baselines[signature] = baseline
                label = _label(current.get("label", identity), "Pair label")
                entry.update(id=baseline, label=f"{label[:189]} (baseline)", variant="Baseline")
            else:
                entry.update(id=identity, label=current.get("label", identity))
                if "variant" in current:
                    entry["variant"] = current["variant"]
            ordered.append(entry)
            required[entry["id"]] = vary[0].copy()

    manifest = {"version": 1, "title": f"{sources['before']['recipe'][:175]} — run comparison",
                "compare_keys": keys, "pairs": ordered}
    manifest["shared_crops"] = [{"name": name, "rect": rect} for name, rect in shared_crops.items() if rect is not None]
    for entry in ordered:
        if "crop_refs" in entry:
            refs = [name for name in entry["crop_refs"] if shared_crops[name] is not None]
            entry["crop_refs"] = refs
            entry["crops"] = [crop for crop in entry["crops"] if crop["name"] not in refs]
    if "expected_categories" in batches["after"]:
        manifest["expected_categories"] = batches["after"]["expected_categories"]
    sequence = batches["after"].get("sequence")
    if sequence != batches["before"].get("sequence"):
        raise ValueError("Recipe reports declare different playback sequences")
    if sequence is not None:
        if not isinstance(sequence, dict):
            raise ValueError("Saved sequence must be an object")
        manifest["sequence"] = {"pair_ids": list(after), **sequence}
    return build_batch(manifest, paths["before"].parent, args.output, allow_incompatible=args.allow_incompatible,
                       required_settings=required, expected_hashes=hashes, source_runs=sources)
