"""Validated declarative scene assemblies for isolated geometry inspection."""

from __future__ import annotations

import math
from pathlib import Path
import re

from lib.atomic_io import read_json_file
from lib.validation import validate_filesystem_path, validate_no_control_characters


FORMATS = {".obj", ".gltf", ".glb"}
VIEW_NAMES = ("front", "rear", "underside")
VIEW_MODES = ("solid", "wire", "orientation", "islands")


def _inspection_json(path: str, fields: set[str], label: str) -> dict:
    data = read_json_file(path, max_bytes=64 * 1024)
    if (not isinstance(data, dict) or set(data) - fields - {"version"}
            or type(data.get("version")) is not int or data["version"] != 1):
        raise ValueError(f"{label} requires version: 1 and accepts {', '.join(sorted(fields))}")
    return data


def _vector(value: object, label: str) -> list:
    if (not isinstance(value, list) or len(value) != 3
            or any(type(n) not in (int, float) or not -1e15 <= n <= 1e15 for n in value)):
        raise ValueError(f"{label} must contain three numeric coordinates in [-1e15, 1e15]")
    return value


def _positive(value: object, label: str, minimum: float = 1e-6) -> float:
    if type(value) not in (int, float) or not minimum <= value <= 1e16:
        raise ValueError(f"{label} must be a number between {minimum:g} and 1e16")
    return float(value)


def view_plan(path: str) -> dict:
    plan = _inspection_json(path, {"views", "size"}, "View plan")
    views = plan.get("views")
    if not isinstance(views, list) or not 1 <= len(views) <= 12:
        raise ValueError("View plan requires 1–12 views")
    if "size" in plan and (type(plan["size"]) is not int or not 64 <= plan["size"] <= 2048):
        raise ValueError("View plan size must be 64–2048 pixels")
    names = set()
    for view in views:
        fields = {"name", "position", "target", "ortho_scale", "clip_start", "clip_end", "section"}
        if not isinstance(view, dict) or set(view) - fields:
            raise ValueError(f"Views accept {', '.join(sorted(fields))}")
        name = view.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", name) or name in names:
            raise ValueError("View names must be unique, 1–40 lowercase ASCII letters, digits, hyphens or underscores")
        names.add(name)
        position = _vector(view.get("position"), "Camera position")
        target = _vector(view.get("target"), "Camera target")
        distance = math.dist(position, target)
        if distance < 1e-6:
            raise ValueError("Camera position and target must be separated by at least 1e-6 world units")
        _positive(view.get("ortho_scale"), "Orthographic scale")
        view["clip_start"] = _positive(view.get("clip_start", max(1e-6, distance / 3000)), "Near clip")
        view["clip_end"] = _positive(view.get("clip_end", distance * 10 / 3), "Far clip")
        if not view["clip_start"] < distance < view["clip_end"]:
            raise ValueError("Camera target distance must lie between the near and far clip distances")
        if "section" in view:
            plane = view["section"]
            if not isinstance(plane, dict) or set(plane) != {"point", "normal"}:
                raise ValueError("Section plane requires point and normal")
            _vector(plane["point"], "Section point")
            normal = _vector(plane["normal"], "Section normal")
            if math.hypot(*normal) < 1e-6:
                raise ValueError("Section normal must have length of at least 1e-6")
    return plan


def uv_settings(path: str) -> dict:
    fields = {"layer", "max_stretch", "texture_size", "density_range"}
    settings = _inspection_json(path, fields, "UV settings")
    layer = settings.get("layer")
    if not isinstance(layer, str) or not layer.strip() or len(layer) > 63:
        raise ValueError("UV settings require an exact layer name")
    validate_no_control_characters(layer, "UV layer")
    if "max_stretch" not in settings and "density_range" not in settings:
        raise ValueError("UV settings require max_stretch or density_range")
    if "max_stretch" in settings:
        _positive(settings["max_stretch"], "UV stretch ratio", 1)
    if "texture_size" in settings or "density_range" in settings:
        dimensions = settings.get("texture_size")
        if (not isinstance(dimensions, list) or len(dimensions) != 2
                or any(type(n) is not int or not 1 <= n <= 65536 for n in dimensions)):
            raise ValueError("texture_size requires [width, height] in texels from 1–65536")
    if "density_range" in settings:
        limits = settings["density_range"]
        if not isinstance(limits, list) or len(limits) != 2:
            raise ValueError("density_range requires [minimum, maximum] texels per world unit")
        low, high = (_positive(n, "Texel density tolerance", 0) for n in limits)
        if high <= 0 or low > high:
            raise ValueError("density_range requires 0 <= minimum <= maximum and a positive maximum")
    return settings


def assembly_inputs(source: str) -> list[dict]:
    """Resolve an assembly's geometry files; never execute project scripts."""
    if Path(source).suffix.lower() != ".json":
        if Path(source).suffix.lower() not in FORMATS | {".blend"}:
            raise ValueError("Source must be .blend, .obj, .gltf, .glb or an assembly .json")
        return []
    data = read_json_file(source, max_bytes=256 * 1024)
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
        raise ValueError("Assembly requires version: 1")
    entries = data.get("parts")
    if not isinstance(entries, list) or not 1 <= len(entries) <= 64:
        raise ValueError("Assembly requires 1–64 parts")
    parts, names = [], set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) - {"name", "source", "matrix"}:
            raise ValueError("Assembly parts accept name, source and matrix")
        name, relative = entry.get("name"), entry.get("source")
        if not isinstance(name, str) or not name or len(name) > 64 or name in names:
            raise ValueError("Assembly part names must be unique, nonempty and at most 64 characters")
        validate_no_control_characters(name, "Assembly name")
        names.add(name)
        if not isinstance(relative, str) or not relative or Path(relative).is_absolute() or ".." in Path(relative).parts:
            raise ValueError("Assembly source must be relative without parent traversal")
        path = (Path(source).parent / relative).resolve()
        validate_filesystem_path(str(path), must_exist=True)
        if not path.is_relative_to(Path(source).parent.resolve()) or path.suffix.lower() not in FORMATS:
            raise ValueError("Assembly geometry must be OBJ/glTF/GLB below the assembly directory")
        matrix = entry.get("matrix", [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]])
        if (not isinstance(matrix, list) or len(matrix) != 4 or any(
            not isinstance(row, list) or len(row) != 4 or any(type(n) not in (int, float) or not math.isfinite(n) for n in row)
            for row in matrix
        ) or matrix[3] != [0, 0, 0, 1]):
            raise ValueError("Assembly matrix must be a finite affine 4×4 row-major matrix")
        parts.append({"name": name, "source": str(path), "matrix": matrix})
    return parts
