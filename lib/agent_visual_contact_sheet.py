"""Export bounded, side-by-side thumbnails from reviewed capture pairs."""

from __future__ import annotations

import argparse
import io
import os
import uuid

from lib.agent_visual_batch import _crops
from lib.agent_visuals import _directory, read_png_capture
from lib.atomic_io import write_bytes_atomic
from lib.visual_batch_records import read_batch_report, recorded_capture, report_path


TILE_WIDTH = 360
TILE_HEIGHT = 200
PADDING = 12
SHEET_WIDTH = 2 * TILE_WIDTH + 3 * PADDING


def export_contact_sheet(args: argparse.Namespace) -> dict:
    if args.list:
        if args.selection or args.output:
            raise ValueError("--list accepts a batch report without selections or --output")
        path = report_path(args.batch_report)
        batch, entries = read_batch_report(path)
        return {"batch_report": str(path), "batch_id": batch["batch_id"],
                "choices": [{"id": pair["id"], "crops": list(_crops(pair.get("crops")))} for pair in entries.values()]}
    if not args.selection or len(args.selection) > 12:
        raise ValueError("Select 1–12 rows with --pair PAIR_ID or --crop PAIR_ID NAME")
    path = report_path(args.batch_report)
    batch, entries = read_batch_report(path)
    selections = []
    for selection in args.selection:
        identity, name = (selection, None) if isinstance(selection, str) else selection
        if identity not in entries:
            raise ValueError(f"Unknown pair ID: {identity}")
        pair = entries[identity]
        crops = _crops(pair.get("crops"))
        if name is not None and name not in crops:
            raise ValueError(f"{identity}: unknown crop {name!r}")
        selections.append((pair, name, crops.get(name)))

    try:
        from PIL import Image, ImageDraw
    except ImportError as exc:
        raise RuntimeError("Contact sheet export requires Pillow installed for this Python interpreter") from exc

    rows, thumbnails = [], []
    for pair, name, rect in selections:
        tiles = []
        for side in ("before", "after"):
            capture_path, digest = recorded_capture(pair, side)
            data, capture = read_png_capture(str(capture_path))
            if capture["sha256"] != digest:
                raise ValueError(f"{pair['id']}: capture differs from the saved report: {capture_path}")
            x, y, width, height = rect or (0, 0, capture["width"], capture["height"])
            if x + width > capture["width"] or y + height > capture["height"]:
                raise ValueError(f"{pair['id']}: crop {name!r} lies outside a capture")
            with Image.open(io.BytesIO(data), formats=["PNG"]) as original:
                if original.is_animated:
                    raise ValueError(f"{pair['id']}: contact sheets require still PNG captures: {capture_path}")
                # Decode the full PNG so a damaged image cannot yield a sheet.
                original.load()
                tile = original.crop((x, y, x + width, y + height)).convert("RGBA")
            tile.thumbnail((TILE_WIDTH, TILE_HEIGHT), Image.Resampling.LANCZOS)
            tiles.append(tile)
        issues = pair.get("issues")
        if not isinstance(issues, list):
            raise ValueError(f"{pair['id']}: saved pair is missing compatibility results")
        rows.append({"pair_id": pair["id"], "crop": name, "rect": rect, "issues": issues})
        thumbnails.append(tiles)

    heights = [max(tile.height for tile in tiles) for tiles in thumbnails]
    sheet = Image.new("RGB", (SHEET_WIDTH, 36 + sum(height + 34 for height in heights)), "#15191f")
    draw = ImageDraw.Draw(sheet)
    columns = (PADDING, TILE_WIDTH + 2 * PADDING)
    for left, label in zip(columns, ("Before", "After")):
        draw.text((left, PADDING), label, fill="#ffffff")
    top = 36
    for row, tiles, height in zip(rows, thumbnails, heights):
        title = row["pair_id"]
        if row["crop"] is not None:
            title += " / " + row["crop"]
        if row["issues"]:
            title = "Incompatible · " + title
        while draw.textlength(title) > SHEET_WIDTH - 2 * PADDING:
            title = title[:-2].rstrip("…") + "…"
        draw.text((PADDING, top), title, fill="#ffd38b" if row["issues"] else "#ffffff")
        for left, tile in zip(columns, tiles):
            draw.rectangle((left, top + 22, left + TILE_WIDTH - 1, top + 22 + height - 1), fill="#282e36")
            sheet.paste(tile, (left + (TILE_WIDTH - tile.width) // 2, top + 22 + (height - tile.height) // 2), tile)
        top += height + 34
    buffer = io.BytesIO()
    sheet.save(buffer, "PNG", optimize=True)
    directory = _directory(args.output, "contact-sheet-" + uuid.uuid4().hex[:12])
    destination = os.path.join(directory, "contact-sheet.png")
    write_bytes_atomic(destination, buffer.getvalue())
    return {"directory": directory, "contact_sheet": destination, "batch_report": str(path),
            "batch_id": batch["batch_id"], "rows": rows, "width": sheet.width, "height": sheet.height}
