"""Verify literal PNG evidence offline, without trusting paths in the records."""

from __future__ import annotations

import hashlib
from pathlib import Path

from desktop import png_regions
from desktop.portal_capture import validate_crop
from desktop.qa_artifacts import MAX_MEDIA_BYTES
from desktop.record_bundles import _read
from lib.atomic_io import parse_json
from lib.tool_results import failure, success

MAX_BATCH = 32
MAX_PIXELS = 32 * 1024 * 1024
MAX_RECORD_BYTES = 65536


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _record(path: Path, result: dict, field: str) -> dict:
    data = _read(path, MAX_RECORD_BYTES)
    result[field] = _digest(data)
    record = parse_json(data)
    if not isinstance(record, dict):
        raise ValueError("Expected a JSON object")
    return record


def _manifest(path: Path, result: dict) -> dict:
    if path.name != "manifest.json":
        raise ValueError("Expected manifest.json")
    record = _record(path, result, "manifest_sha256")
    version = record.get("schema_version")
    if type(version) is not int or version != 1 or record.get("kind") != "literal-crop":
        raise ValueError("Expected a version 1 literal crop")
    geometry, rectangle = record.get("source_geometry"), record.get("rectangle")
    if (not isinstance(geometry, list) or len(geometry) != 2
            or any(type(n) is not int or not 0 < n <= 16384 for n in geometry)
            or geometry[0] * geometry[1] > MAX_PIXELS or rectangle is None):
        raise ValueError("Invalid crop geometry")
    validate_crop(rectangle, geometry)
    for role, name in (("source", "source.png"), ("derivative", "crop.png")):
        pin = record.get(role)
        if not isinstance(pin, dict) or pin.get("artifact") != name:
            raise ValueError("Invalid media reference")
        digest = pin.get("sha256")
        if (not isinstance(digest, str) or len(digest) != 64
                or any(char not in "0123456789abcdef" for char in digest)):
            raise ValueError("Invalid media digest")
    result.update(source_geometry=geometry, rectangle=rectangle)
    return record


def _media(folder: Path, pin: dict, name: str, result: dict, role: str) -> bytes | None:
    try:
        data = _read(folder / name, MAX_MEDIA_BYTES)
    except (OSError, ValueError):
        result[role] = "unavailable"
        return None
    digest = _digest(data)
    result[role + "_sha256"] = digest
    size = pin.get("bytes", len(data))
    if type(size) is not int or size != len(data) or pin.get("sha256") != digest:
        result[role] = "mismatched"
        return None
    result[role] = "verified"
    return data


def _pixels(source: bytes, crop: bytes, manifest: dict) -> str:
    width, height, channels, pixels = png_regions.decode_samples(
        source, max_pixels=MAX_PIXELS, max_bytes=MAX_MEDIA_BYTES, accelerate=True)
    rectangle = manifest["rectangle"]
    if [width, height] != manifest["source_geometry"]:
        return "invalid_geometry"
    expected = png_regions.region((width, height, pixels), rectangle, channels=channels)
    del pixels
    w, h, count, actual = png_regions.decode_samples(
        crop, max_pixels=MAX_PIXELS, max_bytes=MAX_MEDIA_BYTES, accelerate=True)
    if [w, h] != rectangle[2:]:
        return "invalid_geometry"
    return "verified" if count == channels and actual == expected else "mismatched"


def _receipt(path: Path, manifest: dict, result: dict) -> str:
    try:
        path.lstat()
    except FileNotFoundError:
        return "absent"
    receipt = _record(path, result, "source_receipt_sha256")
    for field, key in (("geometry", "source_geometry"), ("geometry_px", "rectangle")):
        values = receipt.get(field)
        if values != manifest[key] or any(type(n) is not int for n in values):
            return "mismatched"
    if (receipt.get("parent_sha256") != manifest["source"].get("sha256")
            or receipt.get("sha256") != manifest["derivative"].get("sha256")):
        return "mismatched"
    return "verified"


def _verify(path: Path, index: int, required: bool) -> dict:
    result = dict(index=index, ok=False, manifest="invalid", source="unchecked",
                  derivative="unchecked", pixels="unchecked", source_receipt="unchecked")
    try:
        manifest = _manifest(path, result)
    except (OSError, ValueError):
        return result
    result["manifest"] = "verified"
    source = _media(path.parent, manifest["source"], "source.png", result, "source")
    crop = _media(path.parent, manifest["derivative"], "crop.png", result, "derivative")
    if source is not None and crop is not None:
        try:
            result["pixels"] = _pixels(source, crop, manifest)
        except (OSError, ValueError, SyntaxError):
            result["pixels"] = "invalid_png"
    try:
        receipt = _receipt(path.with_name("source-receipt.json"), manifest, result)
    except (OSError, ValueError):
        receipt = "invalid"
    result["source_receipt"] = receipt
    result["ok"] = result["pixels"] == "verified" and (receipt == "verified" or (receipt == "absent" and not required))
    return result


def verify_crops(manifests: list[str], *, require_source_receipt: bool = False) -> dict:
    """Return one path-free result per selected bundle, including on partial failure."""
    if not 1 <= len(manifests) <= MAX_BATCH:
        raise ValueError(f"Select 1–{MAX_BATCH} literal crop manifests")
    results = [_verify(Path(path), index, require_source_receipt) for index, path in enumerate(manifests)]
    verified = sum(item["ok"] for item in results)
    if verified != len(results):
        return failure("invalid_input", "Some crops could not be verified. Inspect results by index.",
                       stage="verify_crop", effect="none", verified=verified, results=results)
    return success(verified=verified, results=results)
