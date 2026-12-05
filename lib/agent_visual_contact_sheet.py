"""Export bounded, side-by-side thumbnails from reviewed capture pairs."""

from __future__ import annotations

import argparse
import io
import json
import os
import uuid

from lib.agent_visual_batch import _crops, _keys
from lib.agent_visuals import _directory
from lib.atomic_io import write_bytes_atomic
from lib.visual_batch_records import open_recorded_png, read_batch_report, report_path


DEFAULT_TILE_SIZE = (360, 200)
MAX_TILE_SIDE = 2048
MAX_SHEET_PIXELS = 32 * 1024 * 1024
PADDING = 12


def _selection(entries: dict, selection: str | list[str], quality_grid: bool) -> list[tuple[dict, str | None, list | None]]:
    identity, name = (selection, None) if isinstance(selection, str) else selection
    if identity not in entries:
        raise ValueError(f"Unknown pair ID: {identity}")
    pair = entries[identity]
    crops = _crops(pair.get("crops"))
    if name is not None and name not in crops:
        raise ValueError(f"{identity}: unknown crop {name!r}")
    rect = crops.get(name)
    if not quality_grid:
        return [(pair, name, rect)]
    baseline_id = pair.get("baseline_pair")
    if not isinstance(baseline_id, str) or baseline_id == identity or baseline_id not in entries:
        raise ValueError(f"{identity}: --quality-grid requires a variant with a linked baseline pair")
    baseline = entries[baseline_id]
    if name is not None and _crops(baseline.get("crops")).get(name) != rect:
        raise ValueError(f"{identity}: crop {name!r} must use the same rectangle in the baseline")
    return [(baseline, name, rect), (pair, name, rect)]


def _row_title(pair: dict, row: dict, quality_keys: list[str], is_baseline: bool) -> str:
    title = row["pair_id"]
    if row["crop"] is not None:
        title += " / " + row["crop"]
    if "quality_role" in row:
        label = pair.get("variant") or ("Baseline" if is_baseline else "Variant")
        values = []
        for key in quality_keys:
            before, after = (json.dumps(pair[side].get(key), ensure_ascii=False, sort_keys=True) for side in ("before", "after"))
            value = before if before == after else f"{before} → {after}"
            values.append(f"{key}={value[:100]}")
        title = " · ".join([str(label), title, *values])
    return "Incompatible · " + title if row["issues"] else title


def export_contact_sheet(args: argparse.Namespace) -> dict:
    if args.list and (args.selection or args.output or args.tile_size or args.quality_grid):
        raise ValueError("--list accepts a saved gallery without export options")
    if not args.list and (not args.selection or len(args.selection) > 12):
        raise ValueError("Make 1–12 selections with --pair PAIR_ID or --crop PAIR_ID NAME")
    path = report_path(args.batch_report)
    if path.name == "index.html":
        path = path.with_name("batch.json")
    batch, entries = read_batch_report(path)
    if args.list:
        return {"batch_report": str(path), "batch_id": batch["batch_id"],
                "choices": [{"id": pair["id"], "crops": list(_crops(pair.get("crops"))),
                             **({"baseline_pair": pair["baseline_pair"]} if "baseline_pair" in pair else {})}
                            for pair in entries.values()]}
    tile_size = tuple(args.tile_size or DEFAULT_TILE_SIZE)
    if not all(64 <= dimension <= MAX_TILE_SIDE for dimension in tile_size):
        raise ValueError("Contact sheet tile dimensions must each be 64–2048 pixels")
    tile_width, _ = tile_size
    sheet_width = 2 * tile_width + 3 * PADDING
    selections = [_selection(entries, selection, args.quality_grid) for selection in args.selection]

    try:
        from PIL import Image, ImageDraw
    except ImportError as exc:
        raise RuntimeError("Contact sheet export requires Pillow installed for this Python interpreter") from exc

    rows, previews = [], []
    sheet_height = 36
    for selection in selections:
        quality_keys = selection[-1][0].get("quality_keys", []) if args.quality_grid else []
        if quality_keys != []:
            quality_keys = _keys(quality_keys, "quality_keys")
        for index, (pair, name, rect) in enumerate(selection):
            tiles = []
            for side in ("before", "after"):
                with open_recorded_png(pair, side) as original:
                    x, y, width, height = rect or (0, 0, original.width, original.height)
                    if x + width > original.width or y + height > original.height:
                        raise ValueError(f"{pair['id']}: crop {name!r} lies outside a capture")
                    tile = original.crop((x, y, x + width, y + height)).convert("RGBA")
                tile.thumbnail(tile_size, Image.Resampling.LANCZOS)
                tiles.append(tile)
            issues = pair.get("issues")
            if not isinstance(issues, list):
                raise ValueError(f"{pair['id']}: saved pair is missing compatibility results")
            row = {"pair_id": pair["id"], "crop": name, "rect": rect, "issues": issues}
            if args.quality_grid:
                row["quality_role"] = "baseline" if index == 0 else "variant"
            height = max(tile.height for tile in tiles)
            sheet_height += height + 34
            if sheet_width * sheet_height > MAX_SHEET_PIXELS:
                raise ValueError("Contact sheet exceeds 32 megapixels; select fewer views or smaller tiles")
            rows.append(row)
            previews.append((tiles, height, _row_title(pair, row, quality_keys, index == 0)))

    sheet = Image.new("RGB", (sheet_width, sheet_height), "#15191f")
    draw = ImageDraw.Draw(sheet)
    columns = (PADDING, tile_width + 2 * PADDING)
    for left, label in zip(columns, ("Before", "After")):
        draw.text((left, PADDING), label, fill="#ffffff")
    top = 36
    for row, (tiles, height, title) in zip(rows, previews):
        if len(title) > 512:
            title = title[:511] + "…"
        while draw.textlength(title) > sheet_width - 2 * PADDING:
            title = title[:-2].rstrip("…") + "…"
        draw.text((PADDING, top), title, fill="#ffd38b" if row["issues"] else "#ffffff")
        for left, tile in zip(columns, tiles):
            draw.rectangle((left, top + 22, left + tile_width - 1, top + 22 + height - 1), fill="#282e36")
            sheet.paste(tile, (left + (tile_width - tile.width) // 2, top + 22 + (height - tile.height) // 2), tile)
        top += height + 34
    buffer = io.BytesIO()
    sheet.save(buffer, "PNG", optimize=True)
    directory = _directory(args.output, "contact-sheet-" + uuid.uuid4().hex[:12])
    destination = os.path.join(directory, "contact-sheet.png")
    write_bytes_atomic(destination, buffer.getvalue())
    return {"directory": directory, "contact_sheet": destination, "batch_report": str(path),
            "batch_id": batch["batch_id"], "rows": rows, "width": sheet.width, "height": sheet.height,
            "tile_size": list(tile_size), "layout": "quality-grid" if args.quality_grid else "pairs"}
