"""Asset inspection payload run by Blender; imports bpy only inside main."""

from __future__ import annotations

from collections import Counter
from colorsys import hsv_to_rgb
import json
import math
import os
from pathlib import Path
import sys


def bounds(vertices: list) -> dict | None:
    if not vertices:
        return None
    low = [min(v[axis] for v in vertices) for axis in range(3)]
    high = [max(v[axis] for v in vertices) for axis in range(3)]
    return {"min": low, "max": high, "dimensions": [b - a for a, b in zip(low, high)]}


def topology(vertices: list, edges: list, polygons: list, observe_edge=None) -> tuple[dict, list[int]]:
    """Return vertex-connected islands, including loose vertices and edges."""
    parents = list(range(len(vertices)))

    def root(index):
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    for a, b in edges:
        parents[root(b)] = root(a)
    groups = {}
    for index in range(len(vertices)):
        groups.setdefault(root(index), []).append(index)
    components = sorted(groups.values(), key=lambda group: (-len(group), group[0]))
    membership = [0] * len(vertices)
    records = []
    for index, group in enumerate(components):
        for vertex in group:
            membership[vertex] = index
        if index < 64:
            records.append({"id": index, "vertices": len(group), "bounds": bounds([vertices[v] for v in group])})
    uses = Counter(tuple(sorted((a, b))) for poly in polygons for a, b in zip(poly, [*poly[1:], poly[0]]))
    edge_counts = dict.fromkeys(("boundary_edge", "nonmanifold_edge", "loose_edge"), 0)
    kinds = {0: "loose_edge", 1: "boundary_edge"}
    for index, edge in enumerate(edges):
        count = uses[tuple(sorted(edge))]
        if count != 2:
            kind = kinds.get(count, "nonmanifold_edge")
            edge_counts[kind] += 1
            if observe_edge is not None:
                observe_edge(kind, index)
    return {"component_count": len(components), "components": records,
            "components_truncated": len(components) > 64,
            **{kind + "s": count for kind, count in edge_counts.items()}}, membership


def selected(elements) -> dict:
    indices = [item.index for item in elements if item.select]
    return {"count": len(indices), "indices": indices[:1000], "truncated": len(indices) > 1000}


def support_gaps(vertices: list, cast, tolerance: float, observe=None) -> dict:
    """Sample at most 4096 base vertices along world -Z; misses stay explicit."""
    if not vertices:
        return {"status": "unverified", "reason": "empty object"}
    bottom = min(vertex[2] for vertex in vertices)
    base = [index for index, vertex in enumerate(vertices) if vertex[2] <= bottom + tolerance]
    gaps, misses = [], 0
    for index in base[:4096]:
        x, y, z = vertices[index]
        # Offset above the base to observe contacts within tolerance as well.
        distance = cast((x, y, z + tolerance))
        if distance is None:
            misses += 1
            if observe is not None:
                observe("support_miss", index, None)
        else:
            gap = distance - tolerance
            gaps.append(gap)
            if gap > tolerance and observe is not None:
                observe("support_gap", index, gap)
    return {"status": "observed", "axis": "world -Z", "tolerance": tolerance,
            "base_vertices": len(base), "sampled_vertices": min(len(base), 4096),
            "truncated": len(base) > 4096, "missed_support": misses,
            "minimum_gap": min(gaps) if gaps else None, "maximum_gap": max(gaps) if gaps else None,
            "gaps_above_tolerance": sum(gap > tolerance for gap in gaps)}


def load_geometry(bpy, source: str) -> None:
    suffix = Path(source).suffix.lower()
    if suffix == ".obj":
        result = bpy.ops.wm.obj_import(filepath=source)
    else:
        result = bpy.ops.import_scene.gltf(filepath=source)
    if "FINISHED" not in result:
        raise ValueError(f"Geometry import did not finish: {source}")


def load_source(bpy, request: dict) -> None:
    """Import into an empty scene, preserving hierarchy under assembly transforms."""
    source = request["source"]
    if Path(source).suffix.lower() == ".blend":
        if "FINISHED" not in bpy.ops.wm.open_mainfile(filepath=source, load_ui=False, use_scripts=False):
            raise ValueError(f"Blend load did not finish: {source}")
        return
    from mathutils import Matrix

    bpy.ops.object.select_all(action="SELECT")
    bpy.ops.object.delete(use_global=False)
    if not request["assembly"]:
        load_geometry(bpy, source)
        return
    for part in request["assembly"]:
        previous = set(bpy.context.scene.objects)
        load_geometry(bpy, part["source"])
        imported = set(bpy.context.scene.objects) - previous
        # Reserve deterministic namespaces before Blender applies length limits.
        names = [part["name"] + ":" + obj.name for obj in imported]
        if any(len(name.encode("utf-8")) > 63 for name in names):
            raise ValueError("Assembly object names exceed Blender's 63-byte name limit")
        for obj in imported:
            obj.name = part["name"] + ":" + obj.name
            if obj.parent not in imported:
                obj.matrix_world = Matrix(part["matrix"]) @ obj.matrix_world
        bpy.context.view_layer.update()


def slot_color(index: int) -> tuple:
    return (*hsv_to_rgb((index * 0.618033988749895 + 0.09) % 1, 0.78, 0.88), 1)


def diagnostic_material(bpy, mode: str, highlight: bool = False, color: tuple | None = None):
    material = bpy.data.materials.new(f"Inspection {mode} {highlight}")
    material.use_nodes = True
    nodes, links = material.node_tree.nodes, material.node_tree.links
    nodes.clear()
    output = nodes.new("ShaderNodeOutputMaterial")
    emission = nodes.new("ShaderNodeEmission")
    if color is None:
        color = (1, 0.22, 0.02, 1) if highlight else (0.12, 0.65, 0.62, 1)
    emission.inputs["Color"].default_value = color
    surface = emission.outputs[0]
    if mode in {"wire", "orientation"}:
        mix = nodes.new("ShaderNodeMixRGB")
        mix.inputs[1].default_value = (0.08, 0.3, 0.85, 1) if mode == "orientation" else color
        mix.inputs[2].default_value = (0.9, 0.04, 0.04, 1) if mode == "orientation" else (0.01, 0.02, 0.03, 1)
        if mode == "wire":
            source = nodes.new("ShaderNodeWireframe")
            source.use_pixel_size = True
            source.inputs["Size"].default_value = 1
            socket = source.outputs["Fac"]
        else:
            socket = nodes.new("ShaderNodeNewGeometry").outputs["Backfacing"]
        links.new(socket, mix.inputs[0])
        links.new(mix.outputs[0], emission.inputs["Color"])
    if mode == "context-wire":
        wire = nodes.new("ShaderNodeWireframe")
        wire.use_pixel_size = True
        wire.inputs["Size"].default_value = 1
        transparent = nodes.new("ShaderNodeBsdfTransparent")
        mix = nodes.new("ShaderNodeMixShader")
        links.new(wire.outputs["Fac"], mix.inputs[0])
        links.new(transparent.outputs[0], mix.inputs[1])
        links.new(surface, mix.inputs[2])
        surface = mix.outputs[0]
    links.new(surface, output.inputs["Surface"])
    return material


def auto_views(extent: dict) -> list[dict]:
    center = [(a + b) / 2 for a, b in zip(extent["min"], extent["max"])]
    span = max(max(extent["dimensions"]), 1e-6)
    return [{"name": view, "position": [value + axis * span * 3 for value, axis in zip(center, direction)],
             "target": center, "ortho_scale": span * 1.2, "clip_start": max(1e-6, span * 0.001),
             "clip_end": span * 10}
            for view, direction in (("front", (0, -1, 0)), ("rear", (0, 1, 0)), ("underside", (0, 0, -1)))]


def section_mesh(mesh, matrix, plane: dict):
    import bmesh
    from mathutils import Vector

    clipped = mesh.copy()
    # Pull the world plane back into mesh space. Keep the object's transform so
    # Cycles still handles mirrored winding and nonuniform scale as usual.
    normal = Vector(plane["normal"]).normalized()
    local_normal = matrix.to_3x3().transposed() @ normal
    distance = normal.dot(Vector(plane["point"]) - matrix.translation)
    length = math.hypot(*local_normal)
    if not length:
        # A singular transform can collapse the entire mesh onto a parallel plane.
        if distance > 0:
            clipped.clear_geometry()
        return clipped, range(len(clipped.polygons))
    local_normal = Vector([component / length for component in local_normal])
    attribute = clipped.attributes.get("inspection_source_face")
    if attribute is not None:
        clipped.attributes.remove(attribute)
    bm = bmesh.new()
    try:
        bm.from_mesh(clipped)
        source_face = bm.faces.layers.int.new("inspection_source_face")
        for face in bm.faces:
            face[source_face] = face.index
        bmesh.ops.bisect_plane(bm, geom=[*bm.verts, *bm.edges, *bm.faces], dist=0.0,
                               plane_co=local_normal * (distance / length), plane_no=local_normal,
                               clear_inner=True)
        bm.to_mesh(clipped)
    finally:
        bm.free()
    face_indices = [entry.value for entry in clipped.attributes["inspection_source_face"].data]
    return clipped, face_indices


def apply_diagnostic_materials(mesh, source, face_indices, membership, highlights, mode, base, palette) -> None:
    mesh.materials.clear()
    if mode == "materials":
        # Preserve the slot-index palette, including empty slots.
        for index in range(len(source.materials)):
            mesh.materials.append(palette[index])
        mesh.materials.append(base["unassigned", False])
        for polygon, source_index in zip(mesh.polygons, face_indices):
            index = source.polygons[source_index].material_index
            polygon.material_index = min(index, len(source.materials))
    else:
        mesh.materials.append(base["wire" if mode == "finding" else mode, False])
        mesh.materials.append(base["solid" if mode == "finding" else mode, True])
        for polygon, source_index in zip(mesh.polygons, face_indices):
            polygon.material_index = int((mode in {"islands", "finding"} and source_index in highlights)
                                         or (mode == "islands" and membership[source.polygons[source_index].vertices[0]] > 0))


def render_views(
    bpy, directory: Path, meshes: dict, highlights: dict, extent, request: dict, findings: list,
    frame: int, subframe: float,
) -> list[dict]:
    from mathutils import Vector

    size = request["size"]
    views = request["views"]
    if request["render_views"] and views is None:
        if extent is None or max(extent["dimensions"]) <= 0:
            raise ValueError("No nonzero mesh bounds available for automatic diagnostic views")
        views = auto_views(extent)
    if views:
        (directory / "views.json").write_text(json.dumps({"version": 1, "size": size, "views": views}, indent=2) + "\n")
    if not views and not findings:
        return []

    scene = bpy.data.scenes.new("Asset inspection diagnostics")
    bpy.context.window.scene = scene
    scene.frame_set(frame, subframe=subframe)
    objects = {}
    for name, (mesh, matrix, _) in meshes.items():
        obj = bpy.data.objects.new(name + " inspection", mesh.copy())
        obj.matrix_world = matrix
        scene.collection.objects.link(obj)
        objects[name] = obj
    camera = bpy.data.objects.new("Inspection camera", bpy.data.cameras.new("Inspection camera"))
    scene.collection.objects.link(camera)
    camera.data.type = "ORTHO"
    scene.camera = camera
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples = 4
    scene.cycles.seed = 0
    scene.cycles.use_denoising = False
    scene.render.threads_mode = "FIXED"
    scene.render.threads = 2
    scene.render.resolution_x = scene.render.resolution_y = size
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = "PNG"
    scene.render.image_settings.color_mode = "RGBA"
    scene.render.film_transparent = True
    scene.view_settings.view_transform = "Standard"
    scene.use_nodes = False
    images = []
    materials = {(mode, flag): diagnostic_material(bpy, mode, flag)
                 for mode in ("solid", "wire", "orientation", "islands") for flag in (False, True)}
    materials["unassigned", False] = diagnostic_material(bpy, "unassigned", color=(0.35, 0.35, 0.35, 1))
    if findings:
        gray = (0.36, 0.42, 0.5, 1)
        context_materials = {
            "overlap_face": diagnostic_material(bpy, "context-wire", color=gray),
            "support": diagnostic_material(bpy, "context", color=gray),
        }
    palette = []
    if "materials" in request["modes"]:
        slots = max((len(mesh.materials) for mesh, _, _ in meshes.values()), default=0)
        palette = [diagnostic_material(bpy, f"slot {index}", color=slot_color(index)) for index in range(slots)]

    def aim(view):
        # Derive rotation from the full-precision input before Blender stores the transform.
        direction = Vector([target - position for target, position in zip(view["target"], view["position"])])
        camera.location = view["position"]
        camera.rotation_euler = direction.to_track_quat("-Z", "Y").to_euler()
        camera.data.ortho_scale = view["ortho_scale"]
        camera.data.clip_start = view["clip_start"]
        camera.data.clip_end = view["clip_end"]

    def capture(filename, view, mode, **details):
        scene.render.filepath = str(directory / filename)
        if "FINISHED" not in bpy.ops.render.render(write_still=True):
            raise RuntimeError(f"Blender did not finish rendering {filename}")
        images.append({"image": filename, "camera": view["name"], "mode": mode,
                       "frame": scene.frame_current, "frame_subframe": scene.frame_subframe,
                       "camera_position": list(camera.location), "target": view["target"],
                       "camera_rotation_euler": list(camera.rotation_euler),
                       "ortho_scale": camera.data.ortho_scale, "clip_start": camera.data.clip_start,
                       "clip_end": camera.data.clip_end, "section": view.get("section"),
                       "width": size, "height": size, "engine": "CYCLES", "device": "CPU", "samples": 4, "seed": 0,
                       **details})

    for view in views or []:
        aim(view)
        original_meshes, face_indices = {}, {}
        for name, obj in objects.items():
            source, matrix, _ = meshes[name]
            face_indices[name] = range(len(source.polygons))
            if "section" in view:
                original_meshes[name] = obj.data
                obj.data, face_indices[name] = section_mesh(source, matrix, view["section"])
        for mode in request["modes"]:
            for name, obj in objects.items():
                source, _, membership = meshes[name]
                apply_diagnostic_materials(obj.data, source, face_indices[name], membership,
                                           highlights.get(name, ()), mode, materials, palette)
            capture(f"{view['name']}-{mode}.png", view, mode)
        for name, mesh in original_meshes.items():
            obj = objects[name]
            clipped = obj.data
            obj.data = mesh
            source, _, membership = meshes[name]
            apply_diagnostic_materials(mesh, source, range(len(source.polygons)), membership, highlights.get(name, ()),
                                       request["modes"][-1], materials, palette)
            bpy.data.meshes.remove(clipped)

    for finding in findings:
        name = finding["object"]
        context_name = finding.get("other_object")
        obj = objects[name]
        source, matrix, membership = meshes[name]
        center = Vector(finding["location"])
        low, high = finding["bounds"]["min"], finding["bounds"]["max"]
        span = max(b - a for a, b in zip(low, high))
        segment = None
        gap = finding.get("gap")
        if gap is not None:
            segment = Vector((0, 0, -gap))
            center += segment / 2
            span = max(span, gap)
        if not span:
            span = max(bounds([matrix @ Vector(corner) for corner in obj.bound_box])["dimensions"]) * 0.015
        span = max(span * 1.6, 1e-4)
        direction = Vector((0.3, -1, 0.4)).normalized()
        highlighted = ()
        if finding["element"] == "face":
            index = finding["index"]
            polygon = source.polygons[index]
            normal = matrix.to_3x3().inverted_safe().transposed() @ polygon.normal
            if normal.length:
                direction = normal.normalized()
            highlighted = (index,)
        if finding["element"] == "edge":
            a, b = (matrix @ source.vertices[index].co for index in source.edges[finding["index"]].vertices)
            segment = b - a
        visible = [name]
        if context_name is not None:
            visible.append(context_name)
            context = objects[context_name].data
            context.materials.clear()
            context.materials.append(context_materials["overlap_face" if finding["kind"] == "overlap_face" else "support"])
        for other, detail in objects.items():
            detail.hide_render = other not in visible
        apply_diagnostic_materials(obj.data, source, range(len(source.polygons)), membership,
                                   highlighted, "finding", materials, palette)
        view = {"name": f"finding-{finding['id']:03}", "position": list(center + direction * span * 3),
                "target": list(center), "ortho_scale": span, "clip_start": span * 0.01, "clip_end": span * 8}
        aim(view)
        # Draw a small diamond in the camera plane to locate even loose or obscured geometry.
        rotation = camera.rotation_euler.to_quaternion()
        marker_center = center + direction * span * 2.98
        marker_mesh = bpy.data.meshes.new("Finding marker")
        points = [marker_center + rotation @ Vector(point) * span * 0.024
                  for point in ((1, 0, 0), (0, 1, 0), (-1, 0, 0), (0, -1, 0))]
        faces = [(0, 1, 2, 3)]
        if segment is not None:
            segment -= direction * segment.dot(direction)
            if segment.length:
                side = direction.cross(segment).normalized() * span * 0.008
                points.extend(marker_center + offset for offset in
                              (-segment / 2 - side, segment / 2 - side, segment / 2 + side, -segment / 2 + side))
                faces.append((4, 5, 6, 7))
        marker_mesh.from_pydata(points, [], faces)
        marker_mesh.materials.append(materials["solid", True])
        marker = bpy.data.objects.new("Finding marker", marker_mesh)
        scene.collection.objects.link(marker)
        filename = view["name"] + ".png"
        capture(filename, view, "finding", finding_id=finding["id"], objects=visible)
        finding["close_up"] = filename
        bpy.data.objects.remove(marker, do_unlink=True)
        bpy.data.meshes.remove(marker_mesh)
    for obj in objects.values():
        obj.hide_render = False
    bpy.ops.wm.save_as_mainfile(filepath=str(directory / "diagnostics.blend"))
    return images


def select_scene(bpy, request: dict) -> dict | None:
    active = bpy.context.scene
    if (name := request.get("scene")) is not None:
        scene = bpy.data.scenes.get(name)
        if scene is None:
            available = sorted(bpy.data.scenes.keys())
            suffix = " (first 32)" if len(available) > 32 else ""
            return {"issue": "unknown_scene", "active_scene": active.name, "requested_scene": name,
                    "available_scenes": available[:32], "output_truncated": bool(suffix),
                    "error": f"Unknown scene {name!r}. Saved active scene is {active.name!r}. "
                             f"Available scenes{suffix}: {available[:32]}"}
        bpy.context.window.scene = scene
    scene = bpy.context.scene
    names = set(request["objects"])
    names.update(name for pair in request["intersections"] + request["supports"] for name in pair)
    missing = names - set(scene.objects.keys())
    if missing:
        locations = {name: [] for name in sorted(missing)}
        matches, matches_with_layer = [], []
        for other in bpy.data.scenes:
            if other != scene:
                other_names = set(other.objects.keys())
                for name in missing.intersection(other_names):
                    locations[name].append(other.name)
                if names <= other_names:
                    matches.append(other.name)
                    if request.get("view_layer") and request["view_layer"] in other.view_layers:
                        matches_with_layer.append(other.name)
        listed = {name: sorted(scenes)[:32] for name, scenes in locations.items()}
        details = ", ".join(f"{name!r} (other scenes: {scenes[:8]}{' …' if len(scenes) > 8 else ''})"
                            for name, scenes in list(listed.items())[:8])
        if len(listed) > 8:
            details += f", and {len(listed) - 8} more (see inspection.json)"
        return {"issue": "unknown_scene_objects", "active_scene": scene.name, "saved_active_scene": active.name,
                "missing_objects": listed, "matching_scenes": sorted(matches)[:32],
                "matching_scenes_with_view_layer": sorted(matches_with_layer)[:32],
                "output_truncated": len(matches) > 32 or any(len(scenes) > 32 for scenes in locations.values()),
                "error": f"Unknown objects in active scene {scene.name!r}: {details}"}
    if (name := request.get("view_layer")) is not None:
        layer = scene.view_layers.get(name)
        if layer is None:
            available = sorted(scene.view_layers.keys())
            return {"issue": "unknown_view_layer", "active_scene": scene.name, "requested_view_layer": name,
                    "available_view_layers": available[:32], "output_truncated": len(available) > 32,
                    "error": f"Unknown view layer {name!r} in scene {scene.name!r}. "
                             f"Available layers (up to 32): {available[:32]}"}
        bpy.context.window.view_layer = layer
    return None


def report_failure(directory: Path, failure: dict) -> None:
    (directory / "inspection.json").write_text(json.dumps({"schema_version": 1, **failure}, indent=2) + "\n")
    raise ValueError(failure["error"])


def main() -> None:
    import bpy
    from mathutils.bvhtree import BVHTree

    # Background Blender runs with an isolated Python environment.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from desktop.blender_inspect_findings import Findings, observe_uv

    os.umask(0o077)
    directory = Path(sys.argv[sys.argv.index("--") + 1])
    request = json.loads((directory / "request.json").read_text())
    load_source(bpy, request)
    if failure := select_scene(bpy, request):
        report_failure(directory, failure)
    scene = bpy.context.scene
    view_layer = bpy.context.view_layer
    # Synchronize edit selection back to the source mesh before evaluating it.
    if bpy.context.object and bpy.context.object.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    names = set(request["objects"])
    objects = sorted((obj for obj in scene.objects if not names or obj.name in names), key=lambda obj: obj.name)
    if len(objects) > 256:
        raise ValueError("Scene exceeds 256 objects; restrict with --object")
    depsgraph = bpy.context.evaluated_depsgraph_get()
    evaluated_objects = {obj.name: obj.evaluated_get(depsgraph) for obj in objects if obj.type == "MESH"}
    unavailable = {name for name, obj in evaluated_objects.items() if not obj.is_evaluated}
    explicitly_requested = names | {name for pair in request["intersections"] + request["supports"] for name in pair}
    if missing_geometry := sorted(unavailable & explicitly_requested):
        report_failure(directory, {
            "issue": "unavailable_evaluated_meshes", "active_scene": scene.name, "view_layer": view_layer.name,
            "unavailable_objects": missing_geometry,
            "error": f"Meshes outside the viewport dependency graph in scene {scene.name!r}, "
                     f"view layer {view_layer.name!r}: {missing_geometry[:8]}."
                     f"{' See inspection.json for the full list.' if len(missing_geometry) > 8 else ''}"
                     " Select a layer that evaluates these objects with --view-layer.",
        })
    records, meshes, surfaces, highlights = [], {}, {}, {}
    findings = Findings()
    extents = []
    total = 0
    for obj in objects:
        record = {"name": obj.name, "type": obj.type, "parent": obj.parent.name if obj.parent else None,
                  "selected": obj.select_get(), "hidden_viewport": obj.hide_get(), "hidden_render": obj.hide_render,
                  "matrix_world": [list(row) for row in obj.matrix_world],
                  "location": list(obj.location), "rotation_euler": list(obj.rotation_euler), "scale": list(obj.scale),
                  "negative_determinant": obj.matrix_world.determinant() < 0,
                  "modifiers": [{"name": mod.name, "type": mod.type, "viewport": mod.show_viewport, "render": mod.show_render} for mod in obj.modifiers]}
        records.append(record)
        if obj.type != "MESH":
            continue
        record["source_selection"] = {"vertices": selected(obj.data.vertices), "edges": selected(obj.data.edges), "faces": selected(obj.data.polygons)}
        if obj.name in unavailable:
            record["evaluation_status"] = "unavailable"
            continue
        evaluated = evaluated_objects[obj.name]
        mesh = bpy.data.meshes.new_from_object(evaluated, preserve_all_data_layers=request["uv"] is not None,
                                               depsgraph=depsgraph)
        # Mesh copies carry data-linked slots. Resolve object overrides on the inspection copy.
        for index, slot in enumerate(evaluated.material_slots):
            if slot.link == "OBJECT" and index < len(mesh.materials):
                mesh.materials[index] = slot.material
        total += len(mesh.vertices) + len(mesh.edges) + len(mesh.polygons)
        if total > 1000000:
            raise ValueError("Evaluated geometry exceeds one million elements; restrict with --object")
        matrix = evaluated.matrix_world.copy()
        vertices = [list(matrix @ vertex.co) for vertex in mesh.vertices]
        polygons = [list(polygon.vertices) for polygon in mesh.polygons]

        def observe_edge(kind, index):
            findings.add(kind, obj.name, "edge", index)

        graph, membership = topology(vertices, [list(edge.vertices) for edge in mesh.edges], polygons, observe_edge)
        meshes[obj.name] = mesh, matrix, membership
        surfaces[obj.name] = vertices, polygons
        extent = bounds(vertices)
        if extent:
            extents.extend((extent["min"], extent["max"]))
        seams = 0
        for edge in mesh.edges:
            if edge.use_seam:
                seams += 1
                observe_edge("marked_seam", edge.index)
        zero_area = zero_normals = 0
        located_components = {0}
        for polygon in mesh.polygons:
            component = membership[polygon.vertices[0]]
            if component not in located_components:
                findings.add("disconnected_island", obj.name, "face", polygon.index, component=component)
                located_components.add(component)
            if polygon.area <= 1e-12:
                zero_area += 1
                findings.add("zero_area_face", obj.name, "face", polygon.index)
            if polygon.normal.length == 0:
                zero_normals += 1
                findings.add("zero_length_normal", obj.name, "face", polygon.index)
        if len(located_components) < graph["component_count"]:
            for index, component in enumerate(membership):
                if component not in located_components:
                    findings.add("disconnected_island", obj.name, "vertex", index, component=component)
                    located_components.add(component)
        record.update(evaluated={"vertices": len(mesh.vertices), "edges": len(mesh.edges), "faces": len(mesh.polygons),
                                 "bounds": extent, **graph, "marked_seams": seams,
                                 "zero_area_faces": zero_area, "zero_length_normals": zero_normals,
                                 "materials": [material.name if material else None for material in mesh.materials],
                                 "material_face_counts": dict(Counter(str(poly.material_index) for poly in mesh.polygons)),
                                 "uv_layers": [layer.name for layer in mesh.uv_layers]})
        if request["uv"] is not None:
            record["evaluated"]["uv_observations"] = observe_uv(mesh, vertices, obj.name, request["uv"], findings)
        if "materials" in request["modes"]:
            record["evaluated"]["material_colors"] = [slot_color(index) for index in range(len(mesh.materials))]
    intersections = []
    for first, second in request["intersections"]:
        if first not in meshes or second not in meshes:
            raise ValueError(f"Intersection pair must name inspected scene meshes: {first}, {second}")
        a, b = surfaces[first], surfaces[second]
        # BVH.overlap materializes its result; bound the theoretical pair count.
        cost = sum(max(0, len(poly) - 2) for poly in a[1]) * sum(max(0, len(poly) - 2) for poly in b[1])
        intentional = {first, second} in [set(pair) for pair in request["allowed_intersections"]]
        if cost > 2000000:
            intersections.append({"objects": [first, second], "intentional": intentional, "status": "unverified", "reason": "triangle pair budget exceeded"})
            continue
        overlap = BVHTree.FromPolygons(*a).overlap(BVHTree.FromPolygons(*b)) if a[1] and b[1] else []
        intersections.append({"objects": [first, second], "intentional": intentional, "status": "observed",
                              "overlapping_face_pairs": len(overlap), "face_pairs": overlap[:1000], "truncated": len(overlap) > 1000})
        if not intentional:
            for name, other, side in ((first, second, 0), (second, first, 1)):
                indices = {pair[side] for pair in overlap}
                highlights.setdefault(name, set()).update(indices)
                for index in sorted(indices):
                    findings.add("overlap_face", name, "face", index, other_object=other)
    supports = []
    from mathutils import Vector

    for first, second in request["supports"]:
        if first not in surfaces or second not in surfaces:
            raise ValueError(f"Support pair must name inspected scene meshes: {first}, {second}")
        vertices, polygons = surfaces[second]
        if not polygons:
            supports.append({"objects": [first, second], "status": "unverified", "reason": "empty support"})
            continue
        tree = BVHTree.FromPolygons(vertices, polygons)

        def cast(origin):
            return tree.ray_cast(Vector(origin), Vector((0, 0, -1)))[3]

        def observe_gap(kind, index, gap):
            findings.add(kind, first, "vertex", index, other_object=second, gap=gap)

        supports.append({"objects": [first, second], **support_gaps(surfaces[first][0], cast, request["support_tolerance"], observe_gap)})
    result = {"schema_version": 1, "blender_version": bpy.app.version_string, "scene": scene.name, "view_layer": view_layer.name,
              "frame": scene.frame_current, "frame_subframe": scene.frame_subframe,
              "evaluation": "viewport dependency graph", "objects": records,
              "intersections": intersections, "supports": supports, "findings": findings.locate(meshes, surfaces),
              "uv_settings": request["uv"], "images": [],
              "limits": ["Instances are not expanded; inspect source scene mesh objects.",
                         "Surface overlap does not detect full containment or prove a defect.",
                         "Coplanar overlap, unusual protrusions and outward normals need visual review.",
                         "Diagnostic materials do not represent consumer appearance."]}
    result["limits"].extend(["Support rays sample lowest vertices along world -Z; misses and truncation do not prove stability.",
                             "Only declared inputs are hashed; undeclared companions and texture loading remain unverified."])
    if request["render_views"] and not meshes:
        report_failure(directory, {
            **result, "issue": "no_evaluated_meshes",
            "error": f"No evaluated meshes to render in scene {scene.name!r}, view layer {view_layer.name!r}.",
        })
    # Retain geometry observations if optional rendering fails or times out.
    (directory / "inspection.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    if request["render_views"] or request["close_ups"] or request["close_up_ids"]:
        items = result["findings"]["items"]
        close_ups = items[:request["close_ups"]]
        if identities := request["close_up_ids"]:
            if max(identities) > len(items):
                raise ValueError(f"Finding IDs must be present among this inspection's {len(items)} items")
            close_ups = [items[identity - 1] for identity in identities]
        result["images"] = render_views(bpy, directory, meshes, highlights, bounds(extents), request,
                                        close_ups, result["frame"], result["frame_subframe"])
        (directory / "inspection.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
