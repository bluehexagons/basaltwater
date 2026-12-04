"""Read saved gallery records for subsequent local review operations."""

from __future__ import annotations

import os
from pathlib import Path
import re

from lib.agent_visual_batch import _label, batch_identity
from lib.atomic_io import read_json_file


def report_path(value: str) -> Path:
    return Path(os.path.abspath(os.path.expanduser(value)))


def read_batch_report(path: Path) -> tuple[dict, dict[str, dict]]:
    report = read_json_file(str(path), max_bytes=16 * 1024 * 1024)
    if (not isinstance(report, dict) or type(report.get("schema_version")) is not int
            or report["schema_version"] != 1 or not isinstance(report.get("batch_id"), str)
            or not isinstance(report.get("pairs"), list) or not 1 <= len(report["pairs"]) <= 256):
        raise ValueError(f"Expected a saved version 1 batch report: {path}")
    entries = {}
    for pair in report["pairs"]:
        if not isinstance(pair, dict):
            raise ValueError(f"Invalid pair in batch report: {path}")
        identity = _label(pair.get("id"), "Pair ID")
        if identity in entries:
            raise ValueError(f"Duplicate saved pair ID: {identity}")
        entries[identity] = pair
    if batch_identity(report) != report["batch_id"]:
        raise ValueError(f"Saved batch contents differ from the batch ID: {path}")
    return report, entries


def recorded_capture(pair: dict, side: str) -> tuple[Path, str]:
    capture = pair.get(side)
    if (not isinstance(capture, dict) or not isinstance(capture.get("image_path"), str)
            or not isinstance(capture.get("sha256"), str) or not re.fullmatch(r"[a-f0-9]{64}", capture["sha256"])):
        raise ValueError(f"{pair['id']}: {side} requires a saved capture path and SHA-256")
    path = Path(capture["image_path"])
    if not path.is_absolute():
        raise ValueError(f"{pair['id']}: {side} capture path must be absolute")
    return report_path(str(path)), capture["sha256"]
