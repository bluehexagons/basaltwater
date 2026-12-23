"""Geometry contracts use synthetic meshes; Blender process calls remain mocked."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import shlex
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from desktop.blender_inspect_findings import Findings, observe_uv, uv_metrics
from desktop.blender_inspect_scene import auto_views, bounds, load_geometry, select_scene, support_gaps, topology
from lib.blender_inputs import assembly_inputs, uv_settings, view_plan
from lib.agent import blender_inspect as agent_blender_inspect, cli as agent_cli
from tests.test_agent_visuals import png_bytes


class BlenderInspectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.root / "model.blend"
        self.source.write_bytes(b"synthetic blend")
        self.output = self.root / "inspection"
        parser = argparse.ArgumentParser()
        agent_cli.add_agent_subparser(parser.add_subparsers())
        self.args = parser.parse_args(["agent", "blender", "inspect", str(self.source), "--output", str(self.output), "--size", "64"])
        self.enterContext(patch.object(agent_blender_inspect, "is_dry_run", return_value=False))
        self.enterContext(patch.object(agent_blender_inspect.shutil, "which", return_value="/usr/bin/blender"))
        self.run = self.enterContext(patch.object(agent_blender_inspect, "run", side_effect=self.inspect))

    def inspect(self, command, **options):
        directory = Path(command[-1])
        options["stdout"].write("Synthetic inspection\n")
        request = json.loads((directory / "request.json").read_text())
        views = request["views"] or auto_views({"min": [0, 0, 0], "max": [1, 1, 1], "dimensions": [1, 1, 1]})
        images = []
        identities = request["close_up_ids"] or ([1] if request["close_ups"] else [])
        findings = [{"id": identity, "kind": "marked_seam", "close_up": f"finding-{identity:03}.png"} for identity in identities]
        if request["render_views"]:
            (directory / "views.json").write_text(json.dumps({"version": 1, "size": request["size"], "views": views}))
            images = [{"image": f"{view['name']}-{mode}.png", "section": view.get("section")}
                      for view in views for mode in request["modes"]]
        images.extend({"image": finding["close_up"], "finding_id": finding["id"]} for finding in findings)
        if images:
            (directory / "diagnostics.blend").write_bytes(b"synthetic blend")
        for image in images:
            (directory / image["image"]).write_bytes(png_bytes(request["size"], request["size"]))
        (directory / "inspection.json").write_text(json.dumps({
            "schema_version": 1, "objects": [{"name": "Prop"}], "images": images, "findings": {"items": findings},
            "scene": request["scene"] or "Saved scene",
            "view_layer": request["view_layer"] or "Default layer",
        }))
        return subprocess.CompletedProcess(command, 0)

    def test_geometry_includes_isolated_vertices_edges_and_face_boundaries(self) -> None:
        vertices = [(0, 0, 0), (1, 0, 0), (0, 1, 0), (10, 0, 0), (11, 0, 0), (20, 0, 0)]
        result, membership = topology(vertices, [(0, 1), (1, 2), (2, 0), (3, 4)], [[0, 1, 2]])
        self.assertEqual(result["component_count"], 3)
        self.assertEqual([item["vertices"] for item in result["components"]], [3, 2, 1])
        self.assertEqual(result["boundary_edges"], 3)
        self.assertEqual(result["loose_edges"], 1)
        self.assertEqual(membership, [0, 0, 0, 1, 1, 2])
        self.assertEqual(result["components"][1]["bounds"]["dimensions"], [1, 0, 0])
        self.assertIsNone(bounds([]))

    def test_nonmanifold_edges_and_component_report_limits(self) -> None:
        result, _ = topology([(0, 0, 0)] * 70, [(0, 1)], [[0, 1, 2], [1, 0, 3], [0, 1, 4]])
        self.assertEqual(result["nonmanifold_edges"], 1)
        self.assertTrue(result["components_truncated"])
        self.assertEqual(len(result["components"]), 64)

    def test_isolated_process_verifies_views_and_retains_source_hash(self) -> None:
        self.args.render_views = True
        result = agent_blender_inspect.inspect_blender(self.args)
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["images"]), 12)
        self.assertEqual(self.source.read_bytes(), b"synthetic blend")
        command = self.run.call_args.args[0]
        self.assertIn("--disable-autoexec", command)
        self.assertIn("--factory-startup", command)
        self.assertEqual(self.run.call_args.kwargs["timeout"], 300)
        self.assertEqual((self.output / "report.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads((self.output / "report.json").read_text()), result)

    def test_invalid_requests_fail_before_launch(self) -> None:
        for attr, value in (("size", 63), ("timeout", 0), ("allow_intersection", [["a", "b"]]),
                            ("intersect", [["a", "a"]]), ("objects", ["bad\nname"]), ("close_ups", 33),
                            ("material_slots", True), ("scene", ""), ("view_layer", "bad\nname")):
            with self.subTest(attr=attr):
                original = getattr(self.args, attr)
                setattr(self.args, attr, value)
                with self.assertRaises(ValueError):
                    agent_blender_inspect.inspect_blender(self.args)
                setattr(self.args, attr, original)
        self.assertFalse(self.output.exists())
        self.run.assert_not_called()

    def test_scene_selection_and_object_lookup(self) -> None:
        active = SimpleNamespace(name="Saved scene", objects={"Floor": object()}, view_layers={})
        layer = SimpleNamespace(name="Geometry")
        other = SimpleNamespace(name="Other scene", objects={"Prop": object()}, view_layers={layer.name: layer})
        window = SimpleNamespace(scene=active)
        window.window = window
        bpy = SimpleNamespace(context=window, data=SimpleNamespace(scenes={active.name: active, other.name: other}))
        # Blender scene collections iterate over scenes, even when looked up by name.
        class Scenes(dict):
            def __iter__(self):
                return iter(self.values())

        bpy.data.scenes = Scenes(bpy.data.scenes)
        request = {"scene": None, "objects": [], "intersections": [], "supports": [["Prop", "Floor"]]}
        failure = select_scene(bpy, request)
        self.assertEqual(failure["active_scene"], active.name)
        self.assertEqual(failure["missing_objects"], {"Prop": [other.name]})
        self.assertEqual(failure["matching_scenes"], [])
        self.assertEqual(select_scene(bpy, dict(request, scene="wrong"))["available_scenes"],
                         [other.name, active.name])
        chosen = dict(request, scene=other.name, objects=["Prop"], supports=[])
        failure = select_scene(bpy, dict(chosen, scene=None, view_layer=layer.name))
        self.assertEqual(failure["matching_scenes"], [other.name])
        self.assertEqual(failure["matching_scenes_with_view_layer"], [other.name])
        self.assertEqual(select_scene(bpy, dict(chosen, view_layer="wrong"))["available_view_layers"], [layer.name])
        self.assertIsNone(select_scene(bpy, dict(chosen, view_layer=layer.name)))
        self.assertIs(window.scene, other)
        self.assertIs(window.view_layer, layer)

    def test_cli_surfaces_scene_failure_without_reading_log(self) -> None:
        def fail(command, **options):
            request = json.loads((self.output / "request.json").read_text())
            self.assertEqual((request["scene"], request["view_layer"]), ("Other scene", "Geometry"))
            (self.output / "inspection.json").write_text(json.dumps({
                "schema_version": 1, "issue": "unavailable_evaluated_meshes", "error": "Prop is excluded in Geometry",
                "active_scene": "Other scene", "view_layer": "Geometry", "unavailable_objects": ["Prop"],
            }))
            return subprocess.CompletedProcess(command, 1)

        self.run.side_effect = fail
        from lib.agent.blender import run_blender_command

        self.args.scene = "Other scene"
        self.args.view_layer = "Geometry"
        self.args.json = True
        with redirect_stdout(io.StringIO()) as stdout:
            status = run_blender_command(self.args)
        result = json.loads(stdout.getvalue())
        self.assertEqual(status, 1)
        self.assertEqual(result["issue"], "unavailable_evaluated_meshes")
        self.assertEqual(result["inspection"]["active_scene"], "Other scene")
        self.assertIn("Geometry", result["error"])

    def test_scene_retry_command_reparses_with_matching_scene_and_requested_checks(self) -> None:
        scene = "Prop's detail scene"
        failure = {"schema_version": 1, "issue": "unknown_scene_objects", "error": "Unknown objects in saved scene",
                   "matching_scenes": [scene], "matching_scenes_with_view_layer": ["Prop's detail scene"]}
        self.args.objects = ["Prop with spaces"]
        self.args.support = [["Prop with spaces", "Floor"]]
        self.args.view_layer = "Geometry layer"
        self.args.render_views = True
        self.args.close_up = [21]

        def fail(command, **options):
            (Path(command[-1]) / "inspection.json").write_text(json.dumps(failure))
            return subprocess.CompletedProcess(command, 1)

        self.run.side_effect = fail
        for json_mode in (False, True):
            with self.subTest(json_mode=json_mode):
                self.args.json = json_mode
                self.args.output = str(self.root / f"failed-{json_mode}")
                with redirect_stdout(io.StringIO()) as stdout:
                    status = agent_cli.run_agent_command(self.args)
                self.assertEqual(status, 1)
                if json_mode:
                    result = json.loads(stdout.getvalue())
                    self.assertEqual(result["inspection"]["matching_scenes"], [scene])
                    self.assertIsNone(result["retry_view_layer"])
                    argv = result["retry_argv"]
                else:
                    argv = shlex.split(stdout.getvalue().split("Retry command\n", 1)[1].splitlines()[0])
                parser = argparse.ArgumentParser()
                agent_cli.add_agent_subparser(parser.add_subparsers())
                retry = parser.parse_args(argv[1:])
                self.assertEqual(retry.scene, scene)
                self.assertEqual(retry.view_layer, None if json_mode else self.args.view_layer)
                self.assertEqual(retry.source, str(self.source))
                self.assertEqual(retry.objects, self.args.objects)
                self.assertEqual(retry.support, self.args.support)
                self.assertEqual(retry.close_up, self.args.close_up)
                self.assertTrue(retry.render_views)
                self.assertIsNone(retry.output)
                failure["matching_scenes_with_view_layer"] = []

    def test_fixed_view_plan_and_close_up_are_verified_with_observations(self) -> None:
        plan_path = self.root / "views.json"
        view = {"name": "section", "position": [0, -4, 0], "target": [0, 0, 0], "ortho_scale": 3,
                "section": {"point": [0, 0, 0], "normal": [1, 0, 0]}}
        plan_path.write_text(json.dumps({"version": 1, "size": 80, "views": [view]}))
        self.args.view_plan = str(plan_path)
        self.args.size = None
        self.args.material_slots = True
        self.args.close_ups = 2
        result = agent_blender_inspect.inspect_blender(self.args)
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["images"]), 6)
        self.assertEqual(result["images"]["section-materials"]["section"], view["section"])
        self.assertEqual(result["images"]["section-solid"]["width"], 80)
        self.assertEqual(result["images"]["finding-001"]["finding_id"], 1)
        self.assertIn(str(plan_path), result["input_sha256"])
        self.assertEqual(view_plan(result["view_plan"]), view_plan(str(plan_path)))

    def test_selected_finding_renders_without_overview_views(self) -> None:
        self.args.close_up = [37]
        result = agent_blender_inspect.inspect_blender(self.args)
        self.assertTrue(result["ok"])
        self.assertEqual(list(result["images"]), ["finding-037"])
        self.assertNotIn("view_plan", result)

    def test_invalid_view_and_uv_settings_fail_before_launch(self) -> None:
        path = self.root / "settings.json"
        view = {"name": "rear", "position": [0, 3, 0], "target": [0, 0, 0], "ortho_scale": 2}
        for views in [[view, view], [{**view, "name": "../rear"}], [{**view, "target": view["position"]}],
                      [{**view, "section": {"point": [0, 0, 0], "normal": [0, 0, 0]}}]]:
            path.write_text(json.dumps({"version": 1, "views": views}))
            self.args.view_plan = str(path)
            with self.subTest(views=views), self.assertRaises(ValueError):
                agent_blender_inspect.inspect_blender(self.args)
        self.args.view_plan = None
        path.write_text(json.dumps({"version": 1, "layer": "UVMap", "density_range": [0, 512]}))
        self.args.uv_settings = str(path)
        with self.assertRaisesRegex(ValueError, "texture_size"):
            agent_blender_inspect.inspect_blender(self.args)
        path.write_text(json.dumps({"version": 1, "layer": "UVMap", "max_stretch": 2}))
        self.assertEqual(uv_settings(str(path))["max_stretch"], 2)
        self.assertFalse(self.output.exists())
        self.run.assert_not_called()

    def test_uv_metrics_use_world_area_and_directional_stretch(self) -> None:
        points = [(0, 0, 0), (2, 0, 0), (0, 2, 0)]
        uv = [(0, 0), (1, 0), (0, 1)]
        self.assertEqual(uv_metrics(points, uv, [512, 512]), (256, 1))
        self.assertAlmostEqual(uv_metrics(points, uv, [1024, 256])[1], 4)
        self.assertEqual(uv_metrics(points, [(0, 0)] * 3, [512, 512]), (0, None))
        self.assertIsNone(uv_metrics([points[0]] * 3, uv, [512, 512]))

    def test_invalid_uv_is_localized_and_other_uv_triangles_remain_measured(self) -> None:
        vertices = [[0, 0, 0], [1, 0, 0], [0, 1, 0]]
        layer = SimpleNamespace(name="UVMap", uv=[SimpleNamespace(vector=uv)
                                                 for uv in [(0, 0), (1, 0), (0, 1), (float("nan"), 0)]])
        triangles = [
            SimpleNamespace(index=0, polygon_index=0, vertices=[0, 1, 2], loops=[0, 1, 3]),
            SimpleNamespace(index=1, polygon_index=1, vertices=[0, 1, 2], loops=[0, 1, 2]),
        ]
        mesh = SimpleNamespace(uv_layers={"UVMap": layer}, loop_triangles=triangles, calc_loop_triangles=lambda: None)
        findings = Findings()
        report = observe_uv(mesh, vertices, "Prop", {"layer": "UVMap", "max_stretch": 2}, findings)
        self.assertEqual(report["counts"], {"invalid_uv": 1, "measured": 1})
        self.assertEqual(report["maximum_stretch"], 1)
        self.assertEqual(findings.samples["invalid_uv"][0]["index"], 0)
        json.dumps(report, allow_nan=False)

    def test_finding_budget_leaves_room_for_other_categories(self) -> None:
        findings = Findings()
        for _ in range(100):
            findings.add("boundary_edge", "Prop", "edge", 0)
        findings.add("support_gap", "Prop", "vertex", 1, gap=0.1)
        mesh = SimpleNamespace(polygons=[], edges=[SimpleNamespace(vertices=[0, 1])], materials=[])
        result = findings.locate({"Prop": (mesh,)}, {"Prop": ([[0, 0, 0], [2, 0, 0]], [])})
        self.assertTrue(result["truncated"])
        self.assertEqual(result["counts"]["boundary_edge"], 100)
        self.assertEqual(result["items"][0]["location"], [1, 0, 0])
        self.assertEqual(result["items"][1]["location"], [2, 0, 0])
        self.assertEqual(result["items"][1]["kind"], "support_gap")

    def test_changed_source_fails_with_retained_report(self) -> None:
        def changed(command, **options):
            result = self.inspect(command, **options)
            self.source.write_bytes(b"concurrent edit")
            return result
        self.run.side_effect = changed
        result = agent_blender_inspect.inspect_blender(self.args)
        self.assertFalse(result["ok"])
        self.assertIn("Source changed", result["error"])
        self.assertTrue((self.output / "inspection.json").exists())

    def test_missing_view_fails_even_when_blender_exits_successfully(self) -> None:
        def omit_image(command, **options):
            result = self.inspect(command, **options)
            (self.output / "front-wire.png").unlink()
            return result

        self.args.render_views = True
        self.run.side_effect = omit_image
        result = agent_blender_inspect.inspect_blender(self.args)
        self.assertFalse(result["ok"])
        self.assertIn("front-wire.png", result["error"])
        self.assertEqual(result["inspection_file"], str(self.output / "inspection.json"))

    def test_timeout_retains_failure_report(self) -> None:
        self.run.side_effect = TimeoutError("deadline reached")
        result = agent_blender_inspect.inspect_blender(self.args)
        self.assertFalse(result["ok"])
        self.assertEqual(result["issue"], "wait_timeout")
        self.assertIsNone(result["returncode"])
        self.assertTrue((self.output / "report.json").exists())

    def test_support_gaps_distinguish_contacts_gaps_misses_and_truncation(self) -> None:
        distances = iter([0.001, 0.101, None])
        result = support_gaps([(0, 0, 1), (1, 0, 1), (2, 0, 1), (0, 0, 2)], lambda origin: next(distances), 0.001)
        self.assertEqual(result["base_vertices"], 3)
        self.assertEqual(result["minimum_gap"], 0)
        self.assertAlmostEqual(result["maximum_gap"], 0.1)
        self.assertEqual(result["missed_support"], 1)
        self.assertEqual(result["gaps_above_tolerance"], 1)
        self.assertTrue(support_gaps([(0, 0, 0)] * 4100, lambda origin: None, 0.001)["truncated"])

    def test_export_import_dispatch_and_operator_failure(self) -> None:
        from unittest.mock import Mock

        bpy = Mock()
        bpy.ops.wm.obj_import.return_value = {"FINISHED"}
        load_geometry(bpy, "model.obj")
        bpy.ops.wm.obj_import.assert_called_once_with(filepath="model.obj")
        bpy.ops.import_scene.gltf.return_value = {"CANCELLED"}
        with self.assertRaisesRegex(ValueError, "did not finish"):
            load_geometry(bpy, "model.glb")

    def test_assembly_resolves_geometry_and_rejects_unsafe_transforms(self) -> None:
        geometry = self.root / "part.obj"
        geometry.write_text("o Body\nv 0 0 0\n")
        assembly = self.root / "assembly.json"
        data = {"version": 1, "parts": [{"name": "prop", "source": "part.obj"}]}
        assembly.write_text(json.dumps(data))
        parts = assembly_inputs(str(assembly))
        self.assertEqual(parts[0]["source"], str(geometry))
        self.assertEqual(parts[0]["matrix"][3], [0, 0, 0, 1])
        for change in ({"matrix": [[0]]}, {"source": "../outside.obj"}, {"name": "bad\nname"}):
            assembly.write_text(json.dumps({"version": 1, "parts": [{**data["parts"][0], **change}]}))
            with self.subTest(change=change), self.assertRaises(ValueError):
                assembly_inputs(str(assembly))

    def test_export_companions_are_hashed_and_changes_fail(self) -> None:
        self.source = self.root / "model.gltf"
        self.source.write_text("synthetic glTF")
        companion = self.root / "model.bin"
        companion.write_bytes(b"geometry")
        self.args.source = str(self.source)
        self.args.dependency = [str(companion)]

        def changed(command, **options):
            result = self.inspect(command, **options)
            companion.write_bytes(b"concurrent export")
            return result

        self.run.side_effect = changed
        result = agent_blender_inspect.inspect_blender(self.args)
        self.assertFalse(result["ok"])
        self.assertIn("input changed", result["error"])
        self.assertIn(str(companion), result["input_sha256"])


if __name__ == "__main__":
    unittest.main()
