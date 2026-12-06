"""Build a review manifest from existing PNGs and project-defined JSON sidecars."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re

from lib.agent_visual_batch import CAPTURE_FIELDS, MAX_MANIFEST_BYTES, _keys, _label, build_batch
from lib.atomic_io import read_json_file
from lib.validation import validate_filesystem_path, validate_no_control_characters
from lib.visual_batch_records import report_path
from lib.visual_case_results import read_case_checkpoint


def _object(value: object, fields: set[str], label: str) -> dict:
    if not isinstance(value, dict) or value.keys() - fields:
        raise ValueError(f"{label} must be an object using only: {', '.join(sorted(fields))}")
    return value


def _path(base: Path, value: object, label: str) -> Path:
    if not isinstance(value, str):
        raise ValueError(f"{label} requires a path")
    validate_filesystem_path(value)
    return base / Path(value).expanduser()


def _mapping(path: Path) -> tuple[dict[str, str], list[str], str]:
    data = _object(read_json_file(str(path), max_bytes=64 * 1024),
                   {"version", "settings", "compare_keys", "sidecar_suffix"}, "Sidecar mapping")
    settings = data.get("settings")
    if type(data.get("version")) is not int or data["version"] != 1 or not isinstance(settings, dict) or not 1 <= len(settings) <= 64:
        raise ValueError("Sidecar mapping requires version 1 and 1–64 settings")
    for name, pointer in settings.items():
        _label(name, "Mapped setting")
        if name in CAPTURE_FIELDS:
            raise ValueError(f"Mapped setting is reserved for image observations: {name}")
        if (not isinstance(pointer, str) or len(pointer) > 1024 or not pointer.startswith("/")
                or re.search(r"~(?![01])", pointer)):
            raise ValueError(f"Mapped setting {name!r} requires a JSON Pointer beginning with /")
        validate_no_control_characters(pointer, "JSON Pointer")
    keys = _keys(data.get("compare_keys"))
    if set(keys) - settings.keys():
        raise ValueError("compare_keys must name mapped settings")
    suffix = data.get("sidecar_suffix", ".capture.json")
    if not isinstance(suffix, str) or not re.fullmatch(r"\.[A-Za-z0-9_.-]{1,63}", suffix):
        raise ValueError("sidecar_suffix must start with a dot and contain only letters, digits, dots, hyphens or underscores")
    return settings, keys, suffix


def _extract(value: object, pointer: str):
    for token in pointer[1:].split("/"):
        key = token.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict):
            value = value[key]
        elif isinstance(value, list) and re.fullmatch(r"0|[1-9][0-9]*", key):
            value = value[int(key)]
        else:
            raise KeyError(key)
    return value


def import_captures(args: argparse.Namespace) -> dict:
    plan_path = report_path(args.plan)
    plan = read_json_file(str(plan_path), max_bytes=MAX_MANIFEST_BYTES)
    return _import_plan(plan, plan_path.parent, args)


def _case_layout(path: Path) -> dict[str, dict]:
    layout = _object(read_json_file(str(path), max_bytes=MAX_MANIFEST_BYTES), {"version", "pairs"}, "Case layout")
    pairs = layout.get("pairs")
    if type(layout.get("version")) is not int or layout["version"] != 1 or not isinstance(pairs, list) or len(pairs) > 128:
        raise ValueError("Case layout requires version: 1 and up to 128 pair entries")
    by_id = {}
    for entry in pairs:
        entry = _object(entry, {"id", "label", "group", "variant", "baseline_pair", "quality_keys"}, "Case layout pair")
        identity = _label(entry.get("id"), "Case layout ID")
        if identity in by_id:
            raise ValueError(f"Duplicate case layout ID: {identity}")
        if "baseline_pair" in entry:
            if _label(entry["baseline_pair"], "Baseline pair ID") == identity:
                raise ValueError(f"{identity}: baseline_pair must name a different case")
        elif "quality_keys" in entry:
            raise ValueError(f"{identity}: quality_keys requires baseline_pair")
        by_id[identity] = entry
    return by_id


def compare_case_captures(args: argparse.Namespace) -> dict:
    paths = {side: report_path(getattr(args, side)) for side in ("before", "after")}
    selected = set(args.case) if args.case else None
    if selected is not None and (len(selected) > 128 or len(selected) != len(args.case)):
        raise ValueError("Select 1–128 distinct case IDs")
    cases = {}
    for side, path in paths.items():
        checkpoint = read_case_checkpoint(path, capture_ids=selected)
        if selected is None:
            if not checkpoint["complete"]:
                raise ValueError(f"{side}: checkpoint is incomplete; select passed cases explicitly with --case")
            if "renderer_error" in checkpoint:
                raise ValueError(f"{side}: checkpoint reported a renderer error; select passed cases explicitly with --case")
        cases[side] = {case["id"]: case for case in checkpoint["cases"]}
    before, after = cases["before"], cases["after"]
    identities = args.case or list(before)
    if not identities:
        raise ValueError("Both checkpoints must contain at least one case to compare")
    if selected is None and before.keys() != after.keys():
        raise ValueError(f"Case IDs differ. Missing from before: {sorted(after.keys() - before.keys())}. "
                         f"Missing from after: {sorted(before.keys() - after.keys())}. Select a subset with --case")
    layout = _case_layout(report_path(args.layout)) if args.layout else {}
    included = set(identities)
    pairs = []
    for identity in identities:
        pair = {"id": identity, **layout.get(identity, {})}
        if "baseline_pair" in pair and pair["baseline_pair"] not in included:
            del pair["baseline_pair"]
            pair.pop("quality_keys", None)
        for side in paths:
            case = cases[side].get(identity)
            if case is None or case["status"] != "passed":
                raise ValueError(f"{identity}: {side} checkpoint must contain a passed case")
            captures = case["captures"]
            if len(captures) != 1 or Path(captures[0]).suffix.lower() != ".png":
                raise ValueError(f"{identity}: {side} case must reference exactly one PNG")
            pair[side] = captures[0]
        pairs.append(pair)
    return _import_plan({"version": 1, "expected_categories": [], "pairs": pairs}, paths["before"].parent, args)


def _import_plan(plan: object, base: Path, args: argparse.Namespace) -> dict:
    mapping, keys, suffix = _mapping(report_path(args.mapping))
    plan = _object(plan, {"version", "title", "expected_categories", "sequence", "shared_crops", "before_dir", "after_dir", "pairs"},
                   "Import plan")
    if type(plan.get("version")) is not int or plan["version"] != 1:
        raise ValueError("Import plan requires version: 1")
    if not isinstance(plan.get("pairs"), list) or not 1 <= len(plan["pairs"]) <= 256:
        raise ValueError("Import plan requires 1–256 pairs")
    sides = ("before", "after")
    roots = {side: _path(base, plan.get(side + "_dir", "."), side + "_dir") for side in sides}
    manifest = {key: value for key, value in plan.items() if key not in {"before_dir", "after_dir", "pairs"}}
    manifest.update(compare_keys=keys, pairs=[])
    expanded_bytes = 0
    for entry in plan["pairs"]:
        entry = _object(entry, {"id", "label", "category", "group", "variant", "vary_keys", "crop_refs", "crops",
                                "baseline_pair", "quality_keys", "image", *sides}, "Import pair")
        identity = _label(entry.get("id"), "Pair id")
        if "image" in entry and any(side in entry for side in sides):
            raise ValueError(f"{identity}: provide image for both sides or explicit before and after inputs")
        pair = {key: value for key, value in entry.items() if key not in {"image", *sides}}
        for side in sides:
            context = f"{identity}: {side}"
            capture = entry.get("image") if "image" in entry else entry.get(side)
            if isinstance(capture, str):
                capture = {"image": capture}
            capture = _object(capture, {"image", "sidecar"}, context)
            image = _path(roots[side], capture.get("image"), context + " image")
            sidecar = (_path(roots[side], capture["sidecar"], context + " sidecar")
                       if "sidecar" in capture else image.with_name(image.name + suffix))
            try:
                data = read_json_file(str(sidecar), max_bytes=MAX_MANIFEST_BYTES)
            except ValueError as exc:
                raise ValueError(f"{context}: invalid sidecar {sidecar}: {exc}") from exc
            if not isinstance(data, dict):
                raise ValueError(f"{context}: sidecar must contain a JSON object: {sidecar}")
            settings = {}
            for name, pointer in mapping.items():
                try:
                    settings[name] = _extract(data, pointer)
                except (KeyError, IndexError) as exc:
                    raise ValueError(f"{context}: sidecar {sidecar} has no value at {pointer} for {name!r}") from exc
            pair[side] = {"image": os.path.abspath(image), "settings": settings}
        expanded_bytes += len(json.dumps(pair, ensure_ascii=True, separators=(",", ":")))
        if expanded_bytes > MAX_MANIFEST_BYTES:
            raise ValueError("Expanded review manifest exceeds 1 MiB; split the import plan")
        manifest["pairs"].append(pair)
    return build_batch(manifest, base, args.output, allow_incompatible=args.allow_incompatible, retain_manifest=True)
