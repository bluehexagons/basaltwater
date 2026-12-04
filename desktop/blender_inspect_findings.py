"""Bounded mesh finding locations and project-configured UV observations."""

from __future__ import annotations

from collections import Counter, defaultdict
from itertools import islice, zip_longest
import math


class Findings:
    def __init__(self) -> None:
        self.counts = Counter()
        self.samples = defaultdict(list)

    def add(self, kind: str, name: str, element: str, index: int, **details) -> None:
        self.counts[kind] += 1
        if len(self.samples[kind]) < 64:
            self.samples[kind].append({"kind": kind, "object": name, "element": element, "index": index, **details})

    def locate(self, meshes: dict, surfaces: dict) -> dict:
        # Issue categories take turns so abundant boundary edges cannot fill the report.
        ordered = (item for row in zip_longest(*self.samples.values()) for item in row if item is not None)
        items = list(islice(ordered, 256))
        by_object = defaultdict(list)
        for index, item in enumerate(items, 1):
            item["id"] = index
            by_object[item["object"]].append(item)
        for name, findings in by_object.items():
            mesh = meshes[name][0]
            vertices, polygons = surfaces[name]
            wanted = {kind: {item["index"]: set() for item in findings if item["element"] == kind}
                      for kind in ("vertex", "edge")}
            if any(wanted.values()):
                for polygon in mesh.polygons:
                    for loop_index in polygon.loop_indices:
                        loop = mesh.loops[loop_index]
                        for kind, index in (("vertex", loop.vertex_index), ("edge", loop.edge_index)):
                            if index in wanted[kind]:
                                wanted[kind][index].add(polygon.material_index)
            for item in findings:
                element, index = item["element"], item["index"]
                if element == "face":
                    indices = polygons[index]
                    slots = [mesh.polygons[index].material_index]
                else:
                    indices = mesh.edges[index].vertices if element == "edge" else [index]
                    slots = sorted(wanted[element][index])
                points = [vertices[i] for i in indices]
                low, high = [min(axis) for axis in zip(*points)], [max(axis) for axis in zip(*points)]
                item.update(location=[sum(axis) / len(points) for axis in zip(*points)],
                            bounds={"min": low, "max": high},
                            material_slots=[{"index": slot if slot < len(mesh.materials) else None,
                                             "material": mesh.materials[slot].name if slot < len(mesh.materials)
                                             and mesh.materials[slot] else None}
                                            for slot in slots[:32]])
                if len(slots) > 32:
                    item["material_slots_truncated"] = True
        return {"counts": dict(self.counts), "truncated": sum(self.counts.values()) > len(items), "items": items}


def uv_metrics(points: list, uv: list, texture_size: list) -> tuple[float, float | None] | None:
    """Return area-based density and maximal/minimal directional scale ratio."""
    a, b = ([right - left for left, right in zip(points[0], point)] for point in points[1:])
    cross = [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]
    world_area = math.hypot(*cross)  # Twice the triangle's area.
    if world_area == 0:
        return None
    length = math.hypot(*a)
    parallel = sum(x * y for x, y in zip(a, b)) / length
    height = world_area / length
    du, dv = ([scale * (right - left) for left, right, scale in zip(uv[0], corner, texture_size)]
              for corner in uv[1:])
    determinant = abs(du[0] * dv[1] - du[1] * dv[0]) / world_area
    if determinant == 0:
        return 0.0, None
    first = [value / length for value in du]
    second = [(value - slope * parallel) / height for value, slope in zip(dv, first)]
    # The largest eigenvalue of JᵀJ is the square of the largest singular value.
    aa, bb = (sum(value * value for value in column) for column in (first, second))
    ab = sum(x * y for x, y in zip(first, second))
    largest = (aa + bb + math.hypot(aa - bb, 2 * ab)) / 2
    stretch = largest / determinant
    return math.sqrt(determinant), 1.0 if stretch < 1.0 else stretch


def observe_uv(mesh, vertices: list, name: str, settings: dict, findings: Findings) -> dict:
    layer = mesh.uv_layers.get(settings["layer"])
    if layer is None:
        return {"status": "unverified", "reason": "UV layer missing"}
    mesh.calc_loop_triangles()
    density_range = settings.get("density_range")
    max_stretch = settings.get("max_stretch")
    texture_size = settings.get("texture_size", [1, 1])
    counts = Counter()
    min_density, max_density, worst_stretch = math.inf, 0.0, None
    for triangle in mesh.loop_triangles:
        points = [vertices[index] for index in triangle.vertices]
        coordinates = [layer.uv[index].vector for index in triangle.loops]
        details = {"triangle": triangle.index, "layer": layer.name}
        if not all(math.isfinite(component) for corner in coordinates for component in corner):
            counts["invalid_uv"] += 1
            findings.add("invalid_uv", name, "face", triangle.polygon_index, **details)
            continue
        measured = uv_metrics(points, coordinates, texture_size)
        if measured is None:
            counts["zero_world_area"] += 1
            continue
        density, stretch = measured
        if not math.isfinite(density) or (stretch is not None and not math.isfinite(stretch)):
            counts["unrepresentable_metrics"] += 1
            findings.add("invalid_uv", name, "face", triangle.polygon_index, reason="unrepresentable_metrics", **details)
            continue
        min_density, max_density = min(min_density, density), max(max_density, density)
        counts["measured"] += 1
        if stretch is None:
            counts["degenerate_uv"] += 1
            findings.add("degenerate_uv", name, "face", triangle.polygon_index, **details)
        else:
            worst_stretch = max(worst_stretch or 1.0, stretch)
            if max_stretch is not None and stretch > max_stretch:
                counts["stretch_outside_tolerance"] += 1
                findings.add("uv_stretch", name, "face", triangle.polygon_index, stretch=stretch, **details)
        if density_range and not density_range[0] <= density <= density_range[1]:
            counts["density_outside_tolerance"] += 1
            findings.add("texel_density", name, "face", triangle.polygon_index, texels_per_world_unit=density, **details)
    result = {"status": "observed" if counts["measured"] else "unverified",
              "layer": layer.name, "triangles": len(mesh.loop_triangles), "counts": dict(counts)}
    if not counts["measured"]:
        result["reason"] = "No measurable UV triangles"
    if max_stretch is not None:
        result["maximum_stretch"] = worst_stretch
    if density_range is not None:
        result["observed_density_range"] = [min_density, max_density] if counts["measured"] else None
    return result
