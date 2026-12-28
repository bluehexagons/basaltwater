"""Prepare a private offline report from explicit, digest-pinned review selections."""

from __future__ import annotations

import base64
import hashlib
from html import escape
import json
from pathlib import Path
import re

from desktop import png_regions
from desktop.crop_verification import verify_crops
from desktop.qa_artifacts import MAX_MEDIA_BYTES, new_bundle
from desktop.record_bundles import _read
from desktop.research_workspace import identifier
from lib.atomic_io import parse_json, write_bytes_atomic
from lib.tool_results import failure, success
from lib.validation import validate_no_control_characters

_FIELDS = ("title", "build", "impact", "steps", "expected", "observed", "limits")
_MAX_DRAFT = 64 * 1024 * 1024
_HEADER = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'">
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
body{max-width:52rem;margin:auto;padding:2rem;color:#172b30;font:1rem/1.5 system-ui;overflow-wrap:anywhere}
h1,h2{line-height:1.22;text-wrap:balance}h2{border-top:2px solid #257063;padding-top:1rem}
dt,header{font-weight:650;color:#195b53}dd{margin:0 0 .7rem;white-space:pre-wrap}
figure{margin:1.4rem 0;break-inside:avoid}img{display:block;max-width:100%;max-height:7in}
figcaption{font-size:.93rem;margin-top:.35rem}h2,dt{break-after:avoid}
@media print{body{font-size:11pt;padding:0}article+article{break-before:page}}
</style>"""


class _Invalid(ValueError):
    """Fixed diagnostics without report text or paths."""


def _digest(content):
    return hashlib.sha256(content).hexdigest()


def _json(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode()


def _keys(row, keys):
    if not isinstance(row, dict) or set(row) != set(keys):
        raise _Invalid("Unexpected or missing report fields")


def _text(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 4096 or not value.strip():
        raise _Invalid("Expected a nonempty reviewed text field of at most 4096 characters")
    validate_no_control_characters(value, "Report text")
    return escape(value)


def _pinned(path, expected):
    data = _read(path, 1024 * 1024)
    if _digest(data) != expected:
        raise _Invalid("Document digest changed. Review the selected revision again")
    record = parse_json(data)
    if not isinstance(record, dict) or type(record.get("schema_version")) is not int or record["schema_version"] != 1:
        raise _Invalid("Expected a version 1 document")
    return record


def _figure(parent, row):
    _keys(row, ("manifest", "manifest_sha256", "caption"))
    caption = _text(row["caption"])
    manifest = parent / row["manifest"]
    result = verify_crops([str(manifest)])
    checked = result["results"][0]
    if not result["ok"] or checked["manifest_sha256"] != row["manifest_sha256"]:
        raise _Invalid("A selected crop failed verification or its reviewed manifest changed")
    raw = _read(manifest.with_name("crop.png"), 16 * 1024 * 1024)
    if _digest(raw) != checked["derivative_sha256"]:
        raise _Invalid("Crop changed during report preparation")
    # Emit only reviewed visible RGB pixels. Strip ancillary chunks and reject hidden alpha content.
    width, height, pixels = png_regions.decode(raw)
    clean = png_regions.encode(width, height, pixels)
    image = base64.b64encode(clean).decode("ascii")
    html = (f'<figure><img alt="{caption}" src="data:image/png;base64,{image}">'
            f'<figcaption>{caption}</figcaption></figure>')
    pin = {"manifest_sha256": checked["manifest_sha256"], "source_sha256": checked["source_sha256"],
           "crop_sha256": checked["derivative_sha256"], "caption_sha256": _digest(row["caption"].encode())}
    return html, pin


def _render(parent, doc):
    _keys(doc, ("schema_version", "workspace_id", "subject", "title", "findings"))
    title = _text(doc["title"])
    rows = doc["findings"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        raise _Invalid("Select 1–100 findings")
    pieces = [_HEADER, f"<title>{title}</title></head><body><header>Private review draft</header><h1>{title}</h1>"]
    findings = {}
    count = image_bytes = 0
    for row in rows:
        _keys(row, ("id", *_FIELDS, "figures"))
        key = identifier(row["id"])
        if key in findings or not isinstance(row["figures"], list):
            raise _Invalid("Each finding needs a unique ID and a figure list")
        fields = {name: _text(row[name]) for name in _FIELDS}
        pieces.append(f'<article><h2>{key} · {fields["title"]}</h2><dl>')
        for name in _FIELDS[1:]:
            pieces.append(f"<dt>{name.capitalize()}</dt><dd>{fields[name]}</dd>")
        pieces.append("</dl>")
        pins = []
        for figure in row["figures"]:
            count += 1
            if count > 64:
                raise _Invalid("Select at most 64 figures per report")
            fragment, pin = _figure(parent, figure)
            image_bytes += len(fragment.encode())
            if image_bytes > _MAX_DRAFT:
                raise _Invalid("Report exceeds 64 MiB")
            pieces.append(fragment)
            pins.append(pin)
        pieces.append("</article>")
        findings[key] = {**{name: _digest(row[name].encode()) for name in _FIELDS}, "figures": pins}
    draft = "\n".join([*pieces, "</body></html>"]).encode()
    if len(draft) > _MAX_DRAFT:
        raise _Invalid("Report exceeds 64 MiB")
    return draft, findings, count


def _compare(current, prior, document):
    if prior is None:
        if document is not None:
            raise _Invalid("Select the forwarded index and digest with its original document")
        return None
    path, digest = prior
    old = _pinned(path, digest)
    if any(current[key] != old[key] for key in ("workspace_id", "subject")):
        raise _Invalid("The selected baseline belongs to another workspace or subject")
    changes = {"basis": "caller_identified_forwarding", "baseline_sha256": digest}
    new = current["findings"]
    if old.get("kind") == "forwarded-index":
        _keys(old, ("schema_version", "kind", "workspace_id", "subject", "document_sha256", "finding_ids"))
        if document is None or _digest(_read(document, MAX_MEDIA_BYTES)) != old["document_sha256"]:
            raise _Invalid("Supply the exact previously forwarded document for this index")
        ids = old["finding_ids"]
        if (not isinstance(ids, list) or not 1 <= len(ids) <= 100
                or len({identifier(key) for key in ids}) != len(ids)):
            raise _Invalid("Expected distinct prior finding IDs")
        # A historical index may omit topics without stable IDs. Never call a difference a new bug.
        return {**changes, "document_sha256": old["document_sha256"],
                "manual_comparison": sorted(set(new).intersection(ids)),
                "not_indexed": sorted(set(new).difference(ids)), "omitted": sorted(set(ids).difference(new))}
    if (old.get("kind") != "research-report" or document is not None or Path(path).name != "manifest.json"
            or _digest(_read(Path(path).with_name("draft.html"), _MAX_DRAFT, private=True)) != old["draft_sha256"]):
        raise _Invalid("Expected a pinned prior report with its unchanged private draft")
    previous = old["findings"]
    if (not isinstance(previous, dict) or not 1 <= len(previous) <= 100
            or not isinstance(old["order"], list) or len(old["order"]) != len(previous)
            or set(old["order"]) != set(previous)):
        raise _Invalid("Invalid prior finding list")
    for key, row in previous.items():
        identifier(key)
        _keys(row, (*_FIELDS, "figures"))
        if not isinstance(row["figures"], list) or any(not re.fullmatch("[a-f0-9]{64}", row[name]) for name in _FIELDS):
            raise _Invalid("Invalid prior finding record")
    common = sorted(new.keys() & previous.keys())
    diffs = {key: [field for field in new[key] if new[key][field] != previous[key][field]] for key in common}
    return {**changes, "title_changed": old["title_sha256"] != current["title_sha256"],
            "reordered": [key for key in old["order"] if key in new] != [key for key in new if key in previous],
            "added": sorted(new.keys() - previous.keys()), "omitted": sorted(previous.keys() - new.keys()),
            "changed": {key: fields for key, fields in diffs.items() if fields},
            "unchanged": [key for key in common if not diffs[key]]}


def prepare(source, reviewed_sha256, *, output=None, since_forwarded=None, forwarded_document=None):
    """Render a local proposal. The comparison is private and cannot establish delivery."""
    try:
        selection = _pinned(source, reviewed_sha256)
        identity = {key: identifier(selection[key]) for key in ("workspace_id", "subject")}
        html, findings, count = _render(Path(source).absolute().parent, selection)
        record = {"kind": "research-report", "schema_version": 1, **identity, "selection_sha256": reviewed_sha256,
                  "title_sha256": _digest(selection["title"].encode()), "draft_sha256": _digest(html),
                  "findings": findings, "order": list(findings)}
        changes = _compare(record, since_forwarded, forwarded_document)
        manifest = _json({**record, "comparison": changes})
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, SyntaxError) as exc:
        message = str(exc) if isinstance(exc, _Invalid) else "Invalid, unreadable or unsupported report selection or baseline"
        return failure("invalid_input", message, effect="none", stage="review_selection")
    folder = None
    try:
        folder = new_bundle(output)
        write_bytes_atomic(str(folder / "draft.html"), html)
        write_bytes_atomic(str(folder / "manifest.json"), manifest)
    except (OSError, ValueError, RuntimeError):
        return failure("artifact_save_failed", "Use a new directory in private storage outside Git.",
                       stage="save_draft", effect="unknown" if folder else "none", partial=folder is not None,
                       bundle=str(folder) if folder else None)
    return success(artifact=str(folder / "manifest.json"), draft=str(folder / "draft.html"),
                   draft_sha256=record["draft_sha256"], manifest_sha256=_digest(manifest),
                   findings=len(findings), figures=count, comparison=changes, preparation="draft",
                   forwarding="unknown", receipt="unknown", response="unknown", sent=False)
