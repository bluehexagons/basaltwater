"""Resolve a verified preview for the caller's local viewer, without displaying it."""

from __future__ import annotations

from pathlib import Path
import re

from desktop.capture_preview import make_preview
from desktop.decision_audit import _capture, _load_receipt
from desktop.observations import capture_image_artifacts, retain_capture_receipt
from desktop.qa_artifacts import MAX_MEDIA_BYTES
from desktop.record_bundles import _frame, _read


def local_view(result: str, presentation: str = "unattempted", *, preview_width: int | None = None) -> dict:
    response, _ = _load_receipt(result)
    observed = _capture(response)
    if (not observed and preview_width is not None and response.get("ok") is False
            and response.get("stage") == "capture_preview" and response.get("effect") == "applied"):
        candidate = response.get("observation", response)
        error = response.get("error")
        if (isinstance(candidate, dict) and isinstance(error, str) and error
                and candidate.get("preview_error") == error and (candidate is response or _capture(candidate))):
            observed = candidate
    if not observed.get("observation_id"):
        raise ValueError("Result has no successful capture observation")
    artifacts = response.get("artifacts")
    if not isinstance(artifacts, list):
        raise ValueError("Expected named capture artifacts in the saved result")
    selected = {}
    for item in artifacts:
        if not isinstance(item, dict):
            raise ValueError("Invalid capture artifact entry")
        kind = item.get("kind")
        if kind in ("screenshot_preview", "capture_receipt"):
            if kind in selected or not isinstance(item.get("path"), str):
                raise ValueError("Ambiguous preview or capture receipt")
            selected[kind] = item
    if "capture_receipt" not in selected:
        raise ValueError("Expected a named capture_receipt")
    receipt, _ = _load_receipt(selected["capture_receipt"]["path"])
    capture_fields = ("observation_id", "artifact_sha256", "output", "generation", "control_revision",
                      "geometry", "image_geometry", "image_origin", "capture_freshness")
    if (receipt.get("ok") is not True or any(receipt.get(key) != observed.get(key) for key in capture_fields)):
        raise ValueError("Named capture receipt does not match the observation")
    if preview_width is not None:
        return _resized_view(result, presentation, receipt, preview_width)
    if "screenshot_preview" not in selected:
        raise ValueError("Expected a named screenshot_preview. Use --preview-width to render one from the saved capture")
    preview = receipt.get("preview")
    item = selected["screenshot_preview"]
    if (not isinstance(preview, dict) or preview != observed.get("preview")
            or preview.get("output") != item["path"] or item.get("sha256") != preview.get("artifact_sha256")
            or preview.get("source_sha256") != receipt.get("artifact_sha256")):
        raise ValueError("Named preview and capture receipt do not match the observation")
    size = preview.get("geometry")
    if not isinstance(size, list) or len(size) != 2 or any(type(n) is not int or n <= 0 for n in size):
        raise ValueError("Invalid preview geometry")
    content = _read(item["path"], MAX_MEDIA_BYTES)
    _frame(content, {"sha256": item.get("sha256"), "bytes": len(content), "width": size[0], "height": size[1]})
    return _view_result(result, presentation, receipt, size, list(selected.values()))


def _view_result(result: str, presentation: str, receipt: dict, size: list[int], files: list[dict]) -> dict:
    return {"schema_version": 1, "ok": True, "capture_result": str(Path(result).absolute()),
            "observation_id": receipt["observation_id"], "artifacts": files,
            "geometry": size, "capture_freshness": receipt.get("capture_freshness"),
            "freshness_scope": "saved-capture", "presentation_reported": presentation,
            "input_authority": False}


def _resized_view(result: str, presentation: str, receipt: dict, width: int) -> dict:
    digest, source = receipt.get("artifact_sha256"), receipt.get("output")
    if (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or not isinstance(source, str) or not Path(source).is_absolute()):
        raise ValueError("Resizing requires a saved original PNG and its SHA-256 in the capture receipt")
    preview = make_preview(receipt, width)
    derivation = {**receipt, "preview": preview}
    files = [entry for entry in capture_image_artifacts(derivation) if entry["kind"] == "screenshot_preview"]
    view = _view_result(result, presentation, receipt, preview["geometry"], files)
    try:
        files.append(retain_capture_receipt(derivation))
    except (OSError, RuntimeError, ValueError) as exc:
        view.update(ok=False, issue="artifact_save_failed", error=str(exc), partial=True)
    return view
