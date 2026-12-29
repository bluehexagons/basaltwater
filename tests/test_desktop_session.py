"""Behavioral tests for shared desktop control without host mutations."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import ANY, Mock, patch

from desktop import session_runtime as runtime
from desktop import client, control_state
from desktop import setup_logout
from desktop.session_steps import assert_desktop_idle, configure_session_service, install_session_runtime, prepare_shared_desktop
from lib.config import SetupConfig
from lib.arg_parser import create_setup_argument_parser
from lib.desktop_cli import add_desktop_subparser, run_desktop_command
from lib.setup_report import SetupReport


class DesktopControlTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        ready = patch.object(runtime, "window_manager_ready", return_value=True)
        ready.start()
        self.addCleanup(ready.stop)
        self.geometry = patch.object(runtime, "geometry", return_value=[1280, 720])
        self.geometry.start()
        self.addCleanup(self.geometry.stop)
        self.environment = patch.dict("os.environ", {"DISPLAY": ":10"})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.process = Mock(pid=54321)
        self.process.poll.return_value = None
        self.session = runtime.DesktopSession({"desktop": "xfce", "username": "agent"}, self.process)

    def mutation_context(self):
        return {"generation": self.session.generation,
                "control_revision": control_state.status()["control_revision"]}

    def test_human_takeover_revokes_revision_but_keeps_observation(self):
        context = self.mutation_context()
        self.session.handle({"action": "control", "mode": "human-override", "human_approved": True})
        with self.assertRaisesRegex(RuntimeError, "human-override"):
            self.session.handle({"action": "exec", **context, "argv": ["editor"]})
        self.assertEqual(self.session.handle({"action": "status"})["state"], "running")
        self.session.handle({"action": "control", "mode": "enabled", "human_approved": True})
        with self.assertRaisesRegex(ValueError, "control changed"):
            self.session.handle({"action": "exec", **context, "argv": ["editor"]})

    @patch.object(runtime.subprocess, "Popen", return_value=Mock(pid=42))
    def test_enabled_tasks_launch_without_acquiring_or_releasing_control(self, popen):
        context = self.mutation_context()
        for _ in range(2):
            self.session.handle({"action": "exec", **context, "argv": ["editor"]})
        self.assertEqual(popen.call_count, 2)
        self.assertEqual(self.mutation_context(), context)

    def test_observation_discards_references_after_external_control_change(self):
        for mode in ("disabled", "human-override", "enabled"):
            self.session.elements["old"] = {"pid": 42, "observed_at": 1}
            current = control_state.change(mode, seconds=None, human_approved=True)
            observed = self.session.handle({"action": "status"})
            self.assertEqual(observed["control_revision"], current["control_revision"])
            self.assertFalse(self.session.elements)

    @patch.object(runtime, "run_tool")
    @patch.object(runtime.subprocess, "Popen")
    def test_maintenance_logout_preserves_each_mode_and_blocks_later_input(self, popen, tool):
        for mode in control_state.MODES:
            with self.subTest(mode=mode):
                current = control_state.change(mode, seconds=None, human_approved=True)
                result = self.session.handle({"action": "maintenance-logout", "generation": self.session.generation})
                self.assertTrue(result["logout_requested"])
                self.assertEqual(control_state.status(), current)
                for action in ("input", "exec", "logout"):
                    with self.assertRaises(RuntimeError):
                        self.session.handle({"action": action, **self.mutation_context(),
                                             "geometry": [1280, 720], "kind": "key", "key": "Return"})
        self.assertEqual(popen.call_count, len(control_state.MODES))
        tool.assert_not_called()
        self.process.terminate.assert_not_called()

    @patch.object(runtime, "run_tool")
    @patch.object(runtime.subprocess, "Popen", side_effect=OSError("logout unavailable"))
    def test_failed_maintenance_logout_still_blocks_inputs_and_preserves_permission(self, popen, tool):
        current = control_state.status()
        with self.assertRaisesRegex(OSError, "logout unavailable"):
            self.session.handle({"action": "maintenance-logout", "generation": self.session.generation})
        with self.assertRaisesRegex(RuntimeError, "logging out"):
            self.session.handle({"action": "input", **self.mutation_context(), "kind": "key", "key": "Return"})
        self.assertEqual(control_state.status(), current)
        tool.assert_not_called()

    @patch.object(runtime.subprocess, "Popen")
    def test_unapproved_control_and_legacy_actions_do_not_change_permission(self, popen):
        before = control_state.status()
        for mode in control_state.MODES:
            with self.subTest(mode=mode), self.assertRaises(PermissionError):
                self.session.handle({"action": "control", "mode": mode})
        for action in ("acquire", "release", "pause", "resume"):
            with self.subTest(action=action), self.assertRaises(ValueError):
                self.session.handle({"action": action, **self.mutation_context()})
        self.assertEqual(control_state.status(), before)
        popen.assert_not_called()

    @patch.object(runtime, "run_tool")
    def test_stale_session_and_geometry_never_send_input(self, tool):
        context = self.mutation_context()
        payload = {"action": "input", **context, "geometry": [800, 600], "kind": "click", "x": 20, "y": 30}
        with self.assertRaisesRegex(ValueError, "geometry changed"):
            self.session.handle(payload)
        payload["generation"] = "old-session"
        with self.assertRaisesRegex(ValueError, "session changed"):
            self.session.handle(payload)
        tool.assert_not_called()

    @patch.object(runtime.subprocess, "Popen")
    def test_application_launch_uses_argv_and_desktop_process_group(self, popen):
        popen.return_value.pid = 42
        result = self.session.handle({"action": "exec", **self.mutation_context(), "argv": ["editor", "$(not-a-shell)"]})
        self.assertEqual(result["pid"], 42)
        self.assertEqual(popen.call_args.args[0], ["editor", "$(not-a-shell)"])
        self.assertEqual(popen.call_args.kwargs["process_group"], self.process.pid)

    @patch.object(runtime.subprocess, "Popen")
    def test_application_launch_preserves_caller_directory(self, popen):
        with tempfile.TemporaryDirectory() as directory:
            self.session.handle({"action": "exec", **self.mutation_context(),
                                 "argv": ["editor", "relative.txt"], "cwd": directory})
            self.assertEqual(popen.call_args.kwargs["cwd"], directory)

    @patch.object(runtime.subprocess, "Popen")
    def test_launch_exit_status_remains_observable_during_pause(self, popen):
        popen.return_value.pid = 42
        popen.return_value.poll.return_value = 7
        result = self.session.handle({"action": "exec", **self.mutation_context(), "argv": ["editor"]})
        self.session.handle({"action": "control", "mode": "human-override", "human_approved": True})
        observed = self.session.handle({"action": "launch-status", "generation": self.session.generation,
                                        "launch": result["launch"]})
        self.assertEqual(observed["returncode"], 7)
        self.assertEqual(observed["state"], "exited")

    @patch.object(runtime, "window_ids", side_effect=[["0x123"], []])
    @patch.object(runtime, "window_details", side_effect=RuntimeError("inspection failed"))
    def test_failed_window_inspection_marks_inventory_incomplete(self, details, ids):
        observed = self.session.handle({"action": "windows", "generation": self.session.generation})
        self.assertTrue(observed["truncated"])
        self.assertEqual(observed["windows"], [])

    @patch.object(runtime, "run_tool")
    @patch.object(runtime, "window_details")
    def test_missing_stacking_property_uses_client_list_for_visibility_wait(self, details, tool):
        window = {"id": "0xe00007", "title": "labdesktop - Thunar", "pid": 42, "visible": True}
        details.return_value = window
        outputs = {
            '_NET_CLIENT_LIST_STACKING': '_NET_CLIENT_LIST_STACKING:  not found.',
            '_NET_CLIENT_LIST': '_NET_CLIENT_LIST(WINDOW): window id # 0xe00007',
            '_NET_ACTIVE_WINDOW': '_NET_ACTIVE_WINDOW(WINDOW): window id # 0xe00007',
        }
        tool.side_effect = lambda argv, **_kwargs: outputs[argv[-1]]
        with patch.object(runtime, 'request', side_effect=self.session.handle):
            result = client.wait_for_window(self.session.generation, title='Thunar')
        self.assertEqual(result['windows'], [window])
        details.assert_called_once_with('0xe00007')

    @patch.object(runtime, "run_tool", return_value='_NET_CLIENT_LIST:  not found.')
    def test_missing_metadata_never_satisfies_absence_or_permits_window_mutation(self, tool):
        inventory = self.session.handle({'action': 'windows', 'generation': self.session.generation})
        self.assertTrue(inventory['truncated'])
        self.assertEqual(inventory['coverage'], 'unavailable')
        self.assertEqual(inventory['windows'], [])
        with patch.object(runtime, 'request', side_effect=self.session.handle), \
                patch.object(client.time, 'monotonic', side_effect=[0, 1]):
            with self.assertRaisesRegex(RuntimeError, 'window metadata unavailable'):
                client.wait_for_window(self.session.generation, window='0x123', condition='absent', timeout=0.1)
        tool.reset_mock()
        with self.assertRaisesRegex(RuntimeError, 'window metadata unavailable'):
            self.session.handle({'action': 'window', **self.mutation_context(),
                                 'window': '0x123', 'identity': 'old', 'operation': 'close'})
        self.assertTrue(all(call.args[0][0] == 'xprop' for call in tool.call_args_list))

    @patch.object(runtime.subprocess, "Popen")
    def test_invalid_application_directory_does_not_launch(self, popen):
        context = self.mutation_context()
        for cwd in ("relative", 12):
            with self.subTest(cwd=cwd), self.assertRaisesRegex(ValueError, "absolute directory"):
                self.session.handle({"action": "exec", **context, "argv": ["editor"], "cwd": cwd})
        popen.assert_not_called()

    @patch.object(runtime.subprocess, "Popen")
    def test_missing_or_stale_revision_is_rejected_before_launch(self, popen):
        for revision in (None, "old"):
            with self.subTest(revision=revision), self.assertRaisesRegex(ValueError, "control changed"):
                self.session.handle({"action": "exec", "generation": self.session.generation,
                                     "control_revision": revision, "argv": ["editor"]})
        popen.assert_not_called()

    @patch.object(runtime, "window_manager_ready", return_value=False)
    def test_starting_desktop_is_not_reported_ready(self, ready):
        self.assertEqual(self.session.snapshot_status()["state"], "starting")

    @patch.object(runtime, "geometry", side_effect=RuntimeError("display initializing"))
    def test_temporary_geometry_failure_keeps_status_available(self, geometry):
        result = self.session.snapshot_status()
        self.assertEqual(result["state"], "starting")
        self.assertIsNone(result["geometry"])
        self.assertEqual(result["detail"], "display initializing")
        self.assertTrue(self.session.handle({"action": "control", "mode": "human-override", "human_approved": True})["paused"])

    @patch.object(runtime, "geometry")
    def test_stopping_status_does_not_query_dead_display(self, geometry):
        self.process.poll.return_value = 0
        self.assertEqual(self.session.snapshot_status()["state"], "stopping")
        geometry.assert_not_called()

    @patch.object(runtime, "run_tool")
    def test_repeated_pointer_moves_and_clicks_do_not_wait_for_motion(self, tool):
        def respond(argv, **_options):
            if argv[1] == "mousemove":
                # Reproduce xdotool --sync blocking when already at (10, 20).
                if "--sync" in argv:
                    raise subprocess.TimeoutExpired(argv, 8)
                return "X=10\nY=20\nSCREEN=0\nWINDOW=291"
            return ""

        tool.side_effect = respond
        context = self.mutation_context()
        for kind in ("move", "move", "click", "click"):
            result = self.session.handle({"action": "input", **context,
                "geometry": [1280, 720], "kind": kind, "x": 10, "y": 20})
            self.assertEqual(result["geometry"], [1280, 720])
        self.assertEqual(sum(call.args[0][1] == "click" for call in tool.call_args_list), 2)

    @patch.object(runtime, "run_tool")
    def test_unconfirmed_pointer_destination_never_clicks(self, tool):
        context = self.mutation_context()
        for location in ("X=11\nY=20", "X=10\nY=21", "X=10", "invalid"):
            with self.subTest(location=location):
                tool.reset_mock()
                tool.return_value = location
                with self.assertRaisesRegex(RuntimeError, "Pointer did not reach"):
                    self.session.handle({"action": "input", **context,
                        "geometry": [1280, 720], "kind": "click", "x": 10, "y": 20})
                self.assertEqual(tool.call_count, 1)

    @patch.object(runtime, "run_tool")
    def test_invalid_pointer_coordinates_never_move(self, tool):
        context = self.mutation_context()
        for x, y in ((-1, 20), (1280, 20), (10, 720), (True, 20)):
            with self.subTest(x=x, y=y), self.assertRaisesRegex(ValueError, "outside"):
                self.session.handle({"action": "input", **context,
                    "geometry": [1280, 720], "kind": "move", "x": x, "y": y})
        tool.assert_not_called()

    @patch.object(runtime, "run_tool")
    def test_invalid_click_does_not_even_move_pointer(self, tool):
        with self.assertRaisesRegex(ValueError, "Button"):
            self.session.handle({"action": "input", **self.mutation_context(), "geometry": [1280, 720],
                                 "kind": "click", "x": 10, "y": 10, "button": 9})
        tool.assert_not_called()

    @patch.object(runtime, "run_tool")
    def test_malformed_input_kind_is_rejected_without_losing_session(self, tool):
        context = self.mutation_context()
        for kind in ([], {}, None):
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, "input kind"):
                self.session.handle({"action": "input", **context,
                                     "geometry": [1280, 720], "kind": kind})
        self.assertEqual(self.session.snapshot_status()["state"], "running")
        tool.assert_not_called()

    @patch.object(runtime, "run_tool")
    def test_screenshot_reports_captured_pixels_and_private_permissions(self, tool):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "screen.png"
            tool.side_effect = lambda _: path.write_bytes(
                b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", 1280, 720))
            result = self.session.handle({"action": "screenshot", "generation": self.session.generation,
                                          "output": str(path)})
            self.assertEqual(result["geometry"], [1280, 720])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    @patch.object(runtime, "window_ids", return_value=["0x123"])
    @patch.object(runtime, "window_details")
    @patch.object(runtime, "run_tool")
    def test_window_capture_preserves_desktop_coordinates_and_does_not_focus(self, tool, details, ids):
        details.return_value = {"id": "0x123", "title": "Editor", "origin": [10, 20],
                                "geometry": [640, 480], "visible": True}
        control_state.change("human-override", human_approved=True)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "app.png"
            tool.side_effect = lambda argv: path.write_bytes(
                b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", 640, 480))
            result = self.session.handle({"action": "screenshot", "generation": self.session.generation,
                                          "window": "291", "output": str(path)})
            self.assertEqual(result["geometry"], [1280, 720])
            self.assertEqual(result["image_geometry"], [640, 480])
            self.assertEqual(result["window"]["origin"], [10, 20])
            tool.assert_called_once_with(["scrot", "--overwrite", "--autoselect", "10,20,640,480", str(path)])
            self.assertNotIn("overlaid_by", result)

    def stacked(self, *windows):
        """Serve window metadata for a stacking order listed from bottom to top."""
        rows = {window["id"]: {"pid": None, "system_window": False, "visible": True, "identity": window["id"],
                               "class": "", "hints": "", **window} for window in windows}

        def output(argv, **kwargs):
            if argv[0] == "scrot":
                x, y, width, height = map(int, argv[argv.index("--autoselect") + 1].split(","))
                Path(argv[-1]).write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", width, height))
                return ""
            if argv[:2] == ["xprop", "-root"]:
                return f"{argv[2]}(WINDOW): window id # " + ", ".join(rows)
            return rows[argv[2]]["hints"]

        self.enterContext(patch.object(runtime, "run_tool", side_effect=output))
        self.enterContext(patch.object(runtime, "window_details", side_effect=lambda window_id: {
            key: value for key, value in rows[window_id].items() if key != "hints"}))
        return rows

    def capture(self, window):
        path = self.home / f"{window}.png"
        return self.session.handle({"action": "screenshot", "generation": self.session.generation,
                                    "window": window, "output": str(path)})

    def test_covered_window_is_refused_without_raising_it(self):
        target = {"id": "0x1", "title": "Game", "pid": 7, "origin": [100, 100], "geometry": [200, 200]}
        cover = {"id": "0x2", "title": "Notes", "pid": 8, "origin": [299, 299], "geometry": [50, 50]}
        for label, covering in (
            ("one pixel", cover), ("no process ID", {**cover, "pid": None}),
            ("title bar only", {**cover, "origin": [100, 320], "hints": "_NET_FRAME_EXTENTS(CARDINAL) = 5, 5, 29, 5"}),
        ):
            with self.subTest(label):
                self.stacked(target, covering)
                with self.assertRaisesRegex(ValueError, r"covered by 'Notes' \(0x2\)"):
                    self.capture("0x1")
                self.assertFalse((self.home / "0x1.png").exists())
                self.assertFalse(any(call.args[0][0] in ("wmctrl", "xdotool", "scrot")
                                     for call in runtime.run_tool.call_args_list))

    def test_window_beside_below_hidden_or_with_only_a_shadow_does_not_cover(self):
        target = {"id": "0x1", "title": "Game", "origin": [100, 100], "geometry": [200, 200]}
        other = {"id": "0x2", "title": "Notes", "origin": [100, 100], "geometry": [200, 200]}
        for index, windows in enumerate((
            ({**other, "id": "0x3"}, target), (target, {**other, "origin": [300, 100]}),
            (target, {**other, "visible": False}),
            (target, {**other, "origin": [280, 100], "hints": "_GTK_FRAME_EXTENTS(CARDINAL) = 20, 20, 20, 20"}),
        )):
            with self.subTest(index):
                self.stacked(*windows)
                result = self.capture("0x1")
                self.assertEqual(result["image_geometry"], [200, 200])
                self.assertNotIn("overlaid_by", result)
                (self.home / "0x1.png").unlink()

    def test_own_dialogs_and_panels_are_captured_and_named(self):
        self.stacked(
            {"id": "0x1", "title": "Editor", "pid": 7, "origin": [0, 0], "geometry": [200, 200]},
            {"id": "0x2", "title": "Save", "pid": 7, "origin": [10, 10], "geometry": [50, 50]},
            {"id": "0x3", "title": "Find", "origin": [10, 10], "geometry": [50, 50],
             "hints": "WM_TRANSIENT_FOR(WINDOW): window id # 0x1"},
            {"id": "0x4", "title": "panel", "pid": 9, "system_window": True, "origin": [0, 0], "geometry": [200, 20]})
        self.assertEqual([(row["title"], row["same_application"]) for row in self.capture("0x1")["overlaid_by"]],
                         [("Save", True), ("Find", True), ("panel", False)])

    def test_window_that_appears_during_capture_discards_the_image(self):
        target = {"id": "0x1", "title": "Game", "origin": [0, 0], "geometry": [200, 200], "pid": 7}
        self.stacked(target)
        appeared = [{"id": "0x2", "title": "Notes", "same_application": False, "system_window": False}]
        with patch.object(runtime, "windows_above", side_effect=[[], appeared]), \
                self.assertRaisesRegex(RuntimeError, "Window changed"):
            self.capture("0x1")
        self.assertFalse((self.home / "0x1.png").exists())

    @patch.object(runtime, "run_tool", side_effect=lambda argv, **kwargs: (
        "_NET_CLIENT_LIST(WINDOW): window id # 0x1, 0x2" if argv[2] == "_NET_CLIENT_LIST" else f"{argv[2]}:  not found."))
    def test_creation_order_is_not_accepted_as_stacking_order(self, tool):
        self.assertEqual(runtime.window_ids(), ["0x1", "0x2"])
        with self.assertRaisesRegex(RuntimeError, "metadata unavailable"):
            runtime.windows_above({"id": "0x1", "origin": [0, 0], "geometry": [1, 1], "pid": None})

    @patch.object(runtime, "window_ids", return_value=["0x123"])
    @patch.object(runtime, "window_details", return_value={"visible": False})
    @patch.object(runtime, "run_tool")
    def test_hidden_or_stale_window_never_captures_desktop_as_fallback(self, tool, details, ids):
        for window, message in (("0x123", "hidden"), ("0x456", "no longer"), ("--exec", "Window ID")):
            with self.subTest(window=window), self.assertRaisesRegex(ValueError, message):
                self.session.handle({"action": "screenshot", "generation": self.session.generation,
                                     "window": window, "output": "/tmp/unused.png"})
        tool.assert_not_called()

    @patch.object(runtime, "capture_window")
    @patch.object(runtime, "run_tool")
    def test_clipped_window_capture_reports_bounds_without_creating_an_artifact(self, tool, selected):
        for origin, size in (
            ([5, 56], [1240, 755]),  # Inkscape exceeds a 1280x720 display.
            ([-1, 0], [640, 480]), ([0, -1], [640, 480]),
            ([641, 0], [640, 480]),
        ):
            with self.subTest(origin=origin, size=size), tempfile.TemporaryDirectory() as directory:
                selected.return_value = {"id": "0x123", "origin": origin,
                                         "geometry": size, "visible": True}
                path = Path(directory) / "clipped.png"
                with self.assertRaisesRegex(ValueError, "Window extends beyond.*minimum size"):
                    self.session.handle({"action": "screenshot", "generation": self.session.generation,
                                         "window": "0x123", "output": str(path)})
                self.assertFalse(path.exists())
        tool.assert_not_called()

    @patch.object(runtime, "window_ids", side_effect=[["0x123"], ["0x123"]])
    @patch.object(runtime, "window_details", return_value={"id": "0x123", "visible": True})
    def test_active_window_resolves_to_a_specific_managed_window(self, details, ids):
        self.assertEqual(runtime.capture_window({"active_window": True})["id"], "0x123")
        self.assertEqual(ids.call_args_list[0].args, ("_NET_ACTIVE_WINDOW",))

    @patch.object(runtime, "run_tool", return_value='''
xwininfo: Window id: 0x123 "Editor"
  Absolute upper-left X:  -10
  Absolute upper-left Y:  20
  Width: 640
  Height: 480
  Map State: IsViewable
''')
    def test_window_inspection_parses_client_coordinates(self, tool):
        result = runtime.window_details("0x123")
        self.assertEqual(result["origin"], [-10, 20])
        self.assertEqual(result["geometry"], [640, 480])
        self.assertEqual(result["title"], "Editor")
        self.assertTrue(result["visible"])

    @patch.object(runtime, "run_tool")
    def test_window_title_keeps_unicode_with_stable_english_geometry_labels(self, tool):
        title = "…/模型–touchup.mlt - Shotcut"

        def output(argv, **kwargs):
            if argv[0] != "env":
                return '_NET_WM_PID(CARDINAL) = 42\nWM_CLASS(STRING) = "shotcut", "Shotcut"'
            # Xlib cannot convert UTF8_STRING titles to the plain C locale.
            name = title if "LC_ALL=C.UTF-8" in argv else " (failure in conversion from UTF8_STRING to ANSI_X3.4-1968)"
            return (f'xwininfo: Window id: 0x123 "{name}"\n'
                    '  Absolute upper-left X: 0\n  Absolute upper-left Y: 51\n'
                    '  Width: 1280\n  Height: 669\n  Map State: IsViewable\n')

        tool.side_effect = output
        window = runtime.window_details("0x123")
        self.assertEqual(window["title"], title)
        self.assertEqual(window["origin"], [0, 51])
        self.assertEqual(window["geometry"], [1280, 669])
        self.assertEqual(window["pid"], 42)

    @patch.object(runtime, "capture_window")
    @patch.object(runtime, "window_details")
    @patch.object(runtime, "run_tool")
    @patch.object(runtime, "windows_above", return_value=[])
    def test_window_move_during_capture_discards_image(self, above, tool, details, selected):
        selected.return_value = {"id": "0x123", "origin": [10, 20], "geometry": [640, 480], "visible": True}
        details.return_value = {**selected.return_value, "origin": [30, 40]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "moving.png"
            tool.side_effect = lambda argv: path.write_bytes(
                b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", 640, 480))
            with self.assertRaisesRegex(RuntimeError, "Window changed"):
                self.session.handle({"action": "screenshot", "generation": self.session.generation,
                                     "window": "0x123", "output": str(path)})
            self.assertFalse(path.exists())

    @patch.object(runtime, "geometry", side_effect=[[1280, 720], [800, 600]])
    @patch.object(runtime, "run_tool")
    def test_desktop_resize_during_final_status_discards_image(self, tool, geometry):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "resizing.png"
            tool.side_effect = lambda argv: path.write_bytes(
                b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", 1280, 720))
            with self.assertRaisesRegex(RuntimeError, "Desktop resized"):
                self.session.handle({"action": "screenshot", "generation": self.session.generation,
                                     "output": str(path)})
            self.assertFalse(path.exists())

    @patch.object(runtime, "run_tool")
    def test_screenshot_rejects_scrot_filename_expansion(self, tool):
        with self.assertRaisesRegex(ValueError, "format characters"):
            self.session.handle({"action": "screenshot", "generation": self.session.generation,
                                 "output": "/tmp/$w.png"})
        tool.assert_not_called()

    @patch.object(runtime, "run_tool")
    def test_screenshot_refuses_overwrite_and_cleans_failed_capture(self, tool):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "screen.png"
            path.write_text("existing")
            payload = {"action": "screenshot", "generation": self.session.generation, "output": str(path)}
            with self.assertRaises(FileExistsError):
                self.session.handle(payload)
            self.assertEqual(path.read_text(), "existing")
            path.unlink()
            tool.side_effect = RuntimeError("capture failed")
            with self.assertRaisesRegex(RuntimeError, "capture failed"):
                self.session.handle(payload)
            self.assertFalse(path.exists())

    def test_debian_screenshot_records_frame_timestamp_pixel_digest_and_changed(self):
        import hashlib
        from desktop import png_regions

        first_png = png_regions.encode(4, 3, b"\x10\x20\x30" * 12)
        second_png = png_regions.encode(4, 3, b"\x40\x50\x60" * 12)
        expected_first = hashlib.sha256(b"\x10\x20\x30\xff" * 12).hexdigest()
        expected_second = hashlib.sha256(b"\x40\x50\x60\xff" * 12).hexdigest()
        window = {"id": "0x1", "title": "Game", "pid": 7, "origin": [10, 20], "geometry": [4, 3],
                  "visible": True, "system_window": False, "identity": "id1", "class": ""}
        payloads = [first_png, first_png, second_png]

        def fake_tool(argv, **kwargs):
            if argv[0] == "scrot":
                Path(argv[-1]).write_bytes(payloads.pop(0))
                return ""
            raise AssertionError(f"Unexpected tool {argv}")

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(runtime, "capture_window", return_value=window), \
                patch.object(runtime, "window_details", return_value=window), \
                patch.object(runtime, "windows_above", return_value=[]), \
                patch.object(runtime, "run_tool", side_effect=fake_tool):
            results = []
            for idx in range(3):
                results.append(self.session.handle({
                    "action": "screenshot", "generation": self.session.generation,
                    "window": "0x1", "output": str(Path(directory) / f"f{idx}.png"),
                }))
        for res in results:
            self.assertIsInstance(res["frame_received_monotonic_ns"], int)
            self.assertGreater(res["frame_received_monotonic_ns"], 0)
            self.assertIsInstance(res["frame_received_at"], str)
        self.assertEqual(results[0]["pixel_sha256"], expected_first)
        self.assertIsNone(results[0]["changed"])
        self.assertEqual(results[1]["pixel_sha256"], expected_first)
        self.assertFalse(results[1]["changed"])
        self.assertEqual(results[2]["pixel_sha256"], expected_second)
        self.assertTrue(results[2]["changed"])
        self.assertLessEqual(results[0]["frame_received_monotonic_ns"], results[1]["frame_received_monotonic_ns"])
        self.assertIn("safe-window-capture", self.session.snapshot_status()["capabilities"])
        self.assertIn("frame-timestamps", self.session.snapshot_status()["capabilities"])

    def test_require_active_refuses_inactive_window_without_scrot(self):
        window = {"id": "0x1", "title": "Game", "pid": 7, "origin": [10, 20], "geometry": [200, 100],
                  "visible": True, "system_window": False, "identity": "id1", "class": ""}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(runtime, "capture_window", return_value=window), \
                patch.object(runtime, "window_ids", return_value=["0x2"]), \
                patch.object(runtime, "run_tool") as tool:
            path = Path(directory) / "inactive.png"
            with self.assertRaises(runtime.DesktopRequestError) as refused:
                self.session.handle({
                    "action": "screenshot", "generation": self.session.generation,
                    "window": "0x1", "require_active": True, "output": str(path),
                })
            self.assertEqual(refused.exception.receipt["issue"], "window_not_active")
            self.assertEqual(refused.exception.receipt["active_window"], "0x2")
            self.assertFalse(path.exists())
            tool.assert_not_called()

    def test_cli_require_active_uses_server_flag_or_falls_back_for_older_supervisors(self):
        from lib import desktop_cli
        import argparse
        from contextlib import redirect_stdout
        from io import StringIO

        parser = argparse.ArgumentParser()
        desktop_cli.add_desktop_subparser(parser.add_subparsers())
        with tempfile.TemporaryDirectory() as directory:
            out_path = str(Path(directory) / "cap.png")
            base_status = {"state": "running", "generation": "g", "control_revision": "r",
                           "agent_control": "enabled"}
            # New supervisor advertises safe-window-capture: zero windows enumeration needed.
            with patch.object(runtime, "status", return_value={**base_status, "capabilities": ["safe-window-capture"]}), \
                    patch.object(runtime, "request", return_value={
                        **base_status, "observation_id": "a" * 32, "output": out_path,
                        "geometry": [1600, 900], "image_geometry": [200, 100], "image_origin": [0, 0],
                    }) as req, redirect_stdout(StringIO()):
                args = parser.parse_args(["desktop", "screenshot", "--window", "0x1", "--require-active",
                                          "--output", out_path])
                self.assertEqual(desktop_cli.run_desktop_command(args), 0)
            req.assert_called_once()
            self.assertEqual(req.call_args.args[0]["action"], "screenshot")
            self.assertTrue(req.call_args.args[0]["require_active"])

            # Older supervisor lacks safe-window-capture: CLI checks windows and refuses inactive without screenshot.
            with patch.object(runtime, "status", return_value={**base_status, "capabilities": []}), \
                    patch.object(runtime, "request", return_value={"active_window": "0x9", "windows": []}) as req, \
                    redirect_stdout(out := StringIO()):
                args = parser.parse_args(["desktop", "screenshot", "--window", "0x1", "--require-active",
                                          "--output", out_path])
                self.assertEqual(desktop_cli.run_desktop_command(args), 1)
            req.assert_called_once_with({"action": "windows", "generation": "g"})
            reply = json.loads(out.getvalue())
            self.assertEqual(reply["issue"], "window_not_active")
            self.assertEqual(reply["active_window"], "0x9")

    @patch.object(runtime.subprocess, "Popen")
    def test_logout_requests_desktop_logout_without_killing_other_services(self, popen):
        result = self.session.handle({"action": "logout", **self.mutation_context()})
        self.assertTrue(result["logout_requested"])
        popen.assert_called_once_with(["xfce4-session-logout", "--logout"], process_group=self.process.pid)
        self.process.terminate.assert_not_called()


class DesktopProductivityTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(runtime, "status", return_value={
            "state": "running", "generation": "g", "control_revision": "r", "agent_control": "enabled"}))

    @patch.object(client.time, "sleep")
    @patch.object(runtime, "request", return_value={"generation": "g", "geometry": [1280, 720]})
    def test_paced_text_preserves_unicode_and_reuses_observed_revision(self, request, sleep):
        payload = {"action": "input", "generation": "g", "control_revision": "r", "geometry": [1280, 720],
                   "kind": "text", "text": "Aé中", "delay_ms": 10}
        self.assertEqual(client.send_action(payload)["submitted_characters"], 3)
        self.assertEqual([call.args[0]["text"] for call in request.call_args_list], list("Aé中"))
        for call in request.call_args_list:
            self.assertEqual(call.args[0]["control_revision"], "r")
            self.assertEqual(call.args[0]["geometry"], [1280, 720])
            self.assertNotIn("delay_ms", call.args[0])
        self.assertEqual(sleep.call_count, 2)

    @patch.object(client.time, "sleep")
    @patch.object(runtime, "request", side_effect=[{"generation": "g"}, RuntimeError("paused")])
    def test_paced_text_stops_after_takeover_without_replaying(self, request, sleep):
        result = client.send_action({"action": "input", "generation": "g", "control_revision": "r",
            "geometry": [1280, 720], "kind": "text", "text": "abc", "delay_ms": 10})
        self.assertEqual(result["submitted_characters"], 1)
        self.assertIn("paused", result["error"])
        self.assertIn("inspect input", result["error"])
        self.assertEqual(request.call_count, 2)

    @patch.object(client.time, "monotonic", side_effect=[0, 21])
    @patch.object(runtime, "request")
    def test_paced_text_deadline_prevents_more_input(self, request, clock):
        result = client.send_action({"action": "input", "generation": "g", "control_revision": "r",
            "geometry": [1280, 720], "kind": "text", "text": "abc", "delay_ms": 10})
        self.assertEqual(result["submitted_characters"], 0)
        self.assertIn("budget", result["error"])
        request.assert_not_called()

    @patch.object(runtime, "request")
    def test_invalid_pacing_never_sends_input(self, request):
        payload = {"action": "input", "kind": "text", "text": "abc", "delay_ms": 10}
        for values in ({"delay_ms": 0}, {"delay_ms": True}, {"delay_ms": 101},
                       {"text": "bad\0text"}, {"text": "a" * 1025}, {"kind": "key"},
                       {"text": "a" * 201, "delay_ms": 100}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                client.send_action({**payload, **values})
        request.assert_not_called()

    @patch.object(client.time, "sleep")
    @patch.object(runtime, "request", side_effect=[{"generation": "g"}, RuntimeError("geometry changed")])
    def test_paced_sequence_stops_on_partial_input_without_replaying(self, request, sleep):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "steps.json"
            path.write_text(json.dumps([{"action": "input", "kind": "text", "text": "abc",
                                        "geometry": [1280, 720], "delay_ms": 10},
                                       {"action": "input", "kind": "key", "key": "Return", "geometry": [1280, 720]}]))
            result = client.run_sequence(str(path), "g")
        self.assertEqual(result["completed"], 0)
        self.assertEqual(result["failed_action"]["submitted_characters"], 1)
        self.assertEqual(request.call_count, 2)
        self.assertTrue(all(call.args[0]["control_revision"] == "r" for call in request.call_args_list))
        self.assertFalse(any(call.args[0].get("key") == "Return" for call in request.call_args_list))

    @patch.object(client, "check_dependencies", return_value={"available": True})
    @patch.object(runtime, "status", return_value={"state": "stopped"})
    @patch.object(runtime, "runtime_directory", return_value=Path("/private/runtime"))
    @patch.object(client.shutil, "which", return_value=None)
    @patch.object(client.importlib.util, "find_spec", return_value=None)
    @patch.object(client.subprocess, "run", return_value=Mock(stdout="active\n"))
    @patch.object(runtime, "start")
    def test_doctor_reports_missing_tools_without_starting_or_repairing(self, start, run, spec, which, directory, status, bindings):
        result = client.doctor()
        self.assertFalse(result["healthy"])
        self.assertIn("python3-tk", result["suggestions"][0])
        self.assertEqual([call.args[0] for call in run.call_args_list],
                         [["systemctl", "is-active", "xrdp"], ["systemctl", "is-active", "xrdp-sesman"]])
        start.assert_not_called()

    @patch.object(runtime, "window_ids", return_value=["0x123"])
    @patch.object(runtime, "window_details", return_value={"identity": "fresh", "system_window": False})
    @patch.object(runtime, "run_tool")
    def test_window_changes_reject_stale_identity_and_use_normal_close(self, tool, details, ids):
        payload = {"window": "0x123", "identity": "stale", "operation": "close"}
        with self.assertRaisesRegex(ValueError, "identity changed"):
            runtime.change_window(payload)
        tool.assert_not_called()
        payload["identity"] = "fresh"
        self.assertEqual(runtime.change_window(payload)["requested"], "close")
        tool.assert_called_once_with(["wmctrl", "-ic", "0x123"])
        tool.reset_mock()
        details.return_value["system_window"] = True
        with self.assertRaisesRegex(ValueError, "panel"):
            runtime.change_window(payload)
        tool.assert_not_called()

    @patch.object(runtime, "window_ids", return_value=["0x123"])
    @patch.object(runtime, "window_details", return_value={"identity": "fresh", "system_window": False})
    @patch.object(runtime, "geometry", return_value=[1280, 720])
    @patch.object(runtime, "run_tool")
    def test_invalid_placement_never_moves_window(self, tool, geometry, details, ids):
        for x in (-1, True, 1280):
            with self.subTest(x=x), self.assertRaisesRegex(ValueError, "outside"):
                runtime.change_window({"window": "0x123", "identity": "fresh", "operation": "move", "x": x, "y": 0})
        tool.assert_not_called()

    @patch.object(client.time, "sleep")
    @patch.object(runtime, "request", side_effect=[
        {"generation": "g", "windows": [], "truncated": True},
        {"generation": "g", "windows": [], "truncated": False}])
    def test_absence_wait_requires_complete_inventory_without_control(self, request, sleep):
        self.assertEqual(client.wait_for_window("g", window="0x123", condition="absent")["windows"], [])
        self.assertEqual([call.args[0]["action"] for call in request.call_args_list], ["windows", "windows"])
        sleep.assert_called_once()

    @patch.object(runtime, "request", return_value={"generation": "new", "windows": []})
    def test_wait_aborts_when_session_changes(self, request):
        with self.assertRaisesRegex(RuntimeError, "session changed"):
            client.wait_for_window("old", title="Editor")

    @patch.object(runtime, "request", return_value={"returncode": 7})
    def test_failed_launch_is_reported_without_relaunching(self, request):
        with self.assertRaisesRegex(RuntimeError, "code 7"):
            client.wait_for_window("g", title="Editor", launch="launch")
        request.assert_called_once_with({"action": "launch-status", "generation": "g", "launch": "launch"})

    @patch.object(client.time, "monotonic", side_effect=[0, 2])
    @patch.object(runtime, "request", return_value={"generation": "g", "windows": [{"id": "0x123", "title": "unsaved"}]})
    def test_canceled_close_times_out_instead_of_claiming_success(self, request, clock):
        with self.assertRaisesRegex(RuntimeError, "Timed out"):
            client.wait_for_window("g", window="0x123", condition="absent", timeout=1)

    @patch.object(runtime, "request", side_effect=[{"ok": True}, RuntimeError("human-override")])
    def test_sequence_reports_partial_completion_without_further_mutations(self, request):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "steps.json"
            path.write_text(json.dumps([{"action": "windows"},
                                        {"action": "input", "kind": "key", "key": "Return", "geometry": [1280, 720]}]))
            result = client.run_sequence(str(path), "g")
        self.assertEqual(result["completed"], 1)
        self.assertIn("human-override", result["error"])
        self.assertIn("do not replay", result["error"])
        self.assertEqual([call.args[0]["action"] for call in request.call_args_list], ["windows", "input"])

    @patch.object(runtime, "request", return_value={"output": "/private/first.png"})
    def test_sequence_stops_even_read_only_steps_after_control_or_session_changes(self, request):
        before = {"state": "running", "generation": "g", "control_revision": "r", "agent_control": "enabled"}
        for change in ({"generation": "new"}, {"control_revision": "new"},
                       {"agent_control": "human-override"}, {"agent_control": "disabled"}):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "steps.json"
                output = str(Path(directory) / "first.png")
                path.write_text(json.dumps([{"action": "screenshot", "output": output},
                                            {"action": "windows"}]))
                request.reset_mock()
                request.return_value = {"output": output}
                with patch.object(runtime, "status", side_effect=[before, before, {**before, **change}]):
                    result = client.run_sequence(str(path), "g")
                self.assertEqual(result["completed"], 1)
                self.assertIn("error", result)
                request.assert_called_once_with({"action": "screenshot", "output": output,
                                                "generation": "g", "control_revision": "r", "deadline": ANY})

    @patch.object(runtime, "request")
    def test_sequence_rejects_embedded_control_before_sending_actions(self, request):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "steps.json"
            for field in ("generation", "control_revision", "lease"):
                with self.subTest(field=field):
                    path.write_text(json.dumps([{"action": "input", field: "other"}]))
                    with self.assertRaisesRegex(ValueError, "Unknown input sequence field"):
                        client.run_sequence(str(path), "g")
        request.assert_not_called()

    def test_capture_artifact_paths_are_private_unique_and_reject_symlinks(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(client.Path, "home", return_value=Path(directory)):
            first, second = Path(client.artifact_path()), Path(client.artifact_path())
            self.assertNotEqual(first, second)
            self.assertEqual(first.parent.stat().st_mode & 0o777, 0o700)
            first.parent.rmdir()
            first.parent.symlink_to(Path(directory), target_is_directory=True)
            with self.assertRaisesRegex(RuntimeError, "owned by you"):
                client.artifact_path()

    @patch.object(runtime, "status", return_value={"state": "running", "generation": "g", "control_revision": "r"})
    @patch.object(runtime, "request")
    def test_invalid_launch_wait_does_not_start_an_application(self, request, status):
        parser = argparse.ArgumentParser()
        add_desktop_subparser(parser.add_subparsers())
        for title in ("", "x" * 513):
            args = parser.parse_args(["desktop", "exec", "--wait-window", title, "--", "editor"])
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(run_desktop_command(args), 2)
        request.assert_not_called()


class DesktopStartTests(unittest.TestCase):
    @patch.object(runtime, "configuration")
    @patch.object(runtime, "session_lock")
    @patch.object(runtime, "status", side_effect=[{"state": "stopped"}, {"state": "running"}])
    @patch.object(runtime.subprocess, "run", return_value=Mock(returncode=1))
    def test_failed_start_request_joins_a_racing_human_login(self, run, status, lock, config):
        self.assertEqual(runtime.start()["state"], "running")
        self.assertEqual(run.call_count, 1)

    @patch.object(runtime, "configuration")
    @patch.object(runtime, "session_lock")
    @patch.object(runtime, "status", side_effect=[{"state": "stopped"}, {"state": "running"}])
    @patch.object(runtime.subprocess, "run", side_effect=subprocess.TimeoutExpired("sesrun", 30))
    def test_timed_out_request_can_still_have_started_the_session(self, run, status, lock, config):
        self.assertEqual(runtime.start()["state"], "running")
        self.assertEqual(run.call_count, 1)

    @patch.object(runtime, "configuration")
    @patch.object(runtime, "session_lock")
    @patch.object(runtime, "status", return_value={"state": "stopped"})
    @patch.object(runtime.subprocess, "run", return_value=Mock(returncode=1))
    @patch.object(runtime.time, "monotonic", side_effect=[0, 31])
    def test_failed_start_is_bounded_and_does_not_repeat_login(self, clock, run, status, lock, config):
        with self.assertRaisesRegex(RuntimeError, "startup request failed"):
            runtime.start()
        self.assertEqual(run.call_count, 1)

    @patch.object(runtime, "configuration")
    @patch.object(runtime, "session_lock")
    @patch.object(runtime, "status", side_effect=[{"state": "starting"}, {"state": "running"}])
    @patch.object(runtime.subprocess, "run")
    def test_join_human_start_without_a_second_start_request(self, run, status, lock, config):
        self.assertEqual(runtime.start()["state"], "running")
        run.assert_not_called()

    @patch.object(runtime, "configuration")
    @patch.object(runtime, "session_lock")
    @patch.object(runtime, "status", return_value={"state": "running", "generation": "same"})
    @patch.object(runtime.subprocess, "run")
    def test_repeated_start_reuses_running_session(self, run, status, lock, config):
        self.assertEqual(runtime.start()["generation"], "same")
        run.assert_not_called()

    @patch.object(runtime, "configuration")
    @patch.object(runtime, "session_lock")
    @patch.object(runtime, "status", side_effect=[{"state": "stopped"}, {"state": "running"}])
    @patch.object(runtime.subprocess, "run", return_value=Mock(returncode=0))
    def test_start_authenticates_as_current_uid_without_password(self, run, status, lock, config):
        self.assertEqual(runtime.start()["state"], "running")
        self.assertEqual(run.call_args.args[0], ["xrdp-sesrun", "-t", "Xorg", "-g", "1600x900", "-b", "32"])


class DesktopMigrationTests(unittest.TestCase):
    def setUp(self):
        logout = patch("desktop.session_steps.logout_managed_desktop", return_value=False)
        self.logout = logout.start()
        self.addCleanup(logout.stop)
        capability = patch("desktop.session_steps.can_manage_system_services", return_value=True)
        self.capability = capability.start()
        self.addCleanup(capability.stop)

    @patch("desktop.session_steps.is_dry_run", return_value=False)
    @patch("desktop.session_steps.time.sleep")
    @patch("desktop.session_steps._assert_no_graphical_sessions", side_effect=[RuntimeError("teardown"), None])
    def test_setup_waits_for_logind_after_managed_logout(self, idle, sleep, dry):
        self.logout.return_value = True
        assert_desktop_idle(SetupConfig(host="vm", username="agent", system_type="agent_vm"))
        self.logout.assert_called_once()
        self.assertEqual(idle.call_count, 2)

    @patch("desktop.session_steps.is_dry_run", return_value=True)
    @patch("desktop.session_steps.run")
    def test_dry_run_never_logs_out(self, run, dry):
        assert_desktop_idle(SetupConfig(host="vm", username="agent", system_type="agent_vm"))
        self.logout.assert_not_called()
        run.assert_not_called()

    @patch("common.agent_steps.install_managed_agent_skills")
    @patch("common.agent_steps.install_agent_cli_launcher")
    @patch("desktop.session_steps.pwd.getpwnam", return_value=Mock(pw_uid=1000))
    @patch("desktop.session_steps.assert_desktop_idle")
    @patch("desktop.session_steps.is_dry_run", return_value=False)
    @patch("desktop.session_steps.run")
    def test_install_is_repeatable_and_backs_up_prior_owner_declaration(self, run, dry, idle, account, cli, skills):
        with tempfile.TemporaryDirectory() as directory:
            declaration = Path(directory) / "desktop.json"
            wrapper = Path(directory) / "startwm.sh"
            config = SetupConfig(host="vm", username="agent", system_type="agent_vm", agent_tools=["codex"])
            with patch("desktop.session_steps.CONFIG_PATH", declaration), patch("desktop.session_steps.STARTWM", str(wrapper)), \
                    patch("desktop.session_steps.configure_session_service"), \
                    patch("desktop.session_steps.install_package", return_value=True), \
                    patch("desktop.session_steps.HANDOFF_LAUNCHER", str(Path(directory) / "control")), \
                    patch("desktop.session_steps.HANDOFF_ENTRY", str(Path(directory) / "control.desktop")):
                install_session_runtime(config)
                first = declaration.read_text()
                self.assertIn("export XDG_CURRENT_DESKTOP=XFCE\n", wrapper.read_text())
                self.assertIn("export XDG_MENU_PREFIX=xfce-\n", wrapper.read_text())
                config.desktop = "i3"
                install_session_runtime(config)
            self.assertEqual(json.loads(declaration.read_text())["desktop"], "i3")
            self.assertEqual(declaration.with_suffix(".json.bak").read_text(), first)
            self.assertEqual(wrapper.stat().st_mode & 0o777, 0o755)
            self.assertIn("dbus-run-session", wrapper.read_text())
            self.assertIn("export XDG_CURRENT_DESKTOP=i3\n", wrapper.read_text())
            self.assertNotIn("XDG_MENU_PREFIX=xfce-", wrapper.read_text())
            self.assertIn(["gpasswd", "-M", "agent", "basaltwater-desktop"], [call.args[0] for call in run.call_args_list])
            self.assertEqual(skills.call_args.args, ("agent", ["codex"], ("basaltwater-desktop",)))

    @patch("desktop.session_steps.assert_desktop_idle")
    @patch("desktop.session_steps.is_dry_run", return_value=False)
    @patch("desktop.session_steps.run")
    def test_already_masked_console_is_safe_to_reconcile(self, run, dry, idle):
        with tempfile.TemporaryDirectory() as directory:
            alias = Path(directory) / "display-manager.service"
            alias.symlink_to("/dev/null")
            with patch("desktop.session_steps.DISPLAY_MANAGER_ALIAS", alias):
                prepare_shared_desktop(SetupConfig(host="vm", username="agent", system_type="agent_vm"))
            self.assertEqual(alias.readlink(), Path("/dev/null"))
            self.assertFalse(alias.with_suffix(".service.basaltwater-backup").exists())
            self.assertEqual(run.call_args.args[0][:3], ["systemctl", "mask", "--now"])

    @patch("desktop.session_steps.run")
    def test_hardened_user_fails_before_service_changes(self, run):
        config = SetupConfig(host="vm", username="agent", system_type="agent_workstation", harden_user=True)
        with self.assertRaisesRegex(ValueError, "harden-user"):
            assert_desktop_idle(config)
        run.assert_not_called()

    @patch("desktop.session_steps.is_dry_run", return_value=False)
    @patch("desktop.session_steps.run")
    def test_active_wayland_desktop_blocks_migration_without_stopping_it(self, run, dry):
        run.side_effect = [Mock(stdout="1 1000 agent seat0\n"), Mock(returncode=0, stdout="Type=wayland\nClass=user\n")]
        config = SetupConfig(host="vm", username="agent", system_type="agent_workstation")
        with self.assertRaisesRegex(RuntimeError, "log out"):
            assert_desktop_idle(config)
        self.assertEqual(run.call_count, 2)

    @patch("desktop.session_steps.is_dry_run", return_value=False)
    @patch("lib.remote_utils.is_dry_run", return_value=False)
    @patch("lib.remote_utils.subprocess.Popen")
    def test_disappearing_session_is_quiet_but_other_failures_block_setup(self, popen, dry, desktop_dry):
        missing = "Failed to get path for session '31': No session '31' known\n"
        for remaining, list_code, pgrep_code, error in (
            ("", 0, 1, None),
            ("31 1000 agent\n", 0, 1, "Could not inspect login session 31"),
            ("", 1, 1, "Command failed"),
            ("", 0, 0, "log out existing XRDP sessions"),
        ):
            with self.subTest(remaining=remaining, list_code=list_code, pgrep_code=pgrep_code):
                popen.reset_mock()
                popen.side_effect = [
                    Mock(returncode=code, communicate=Mock(return_value=(stdout, stderr)))
                    for code, stdout, stderr in (
                        (0, "31 1000 agent\n", ""),
                        (1, "", missing),
                        (list_code, remaining, "Failed to list sessions" if list_code else ""),
                        (pgrep_code, "", ""),
                    )
                ]
                report = SetupReport()
                output = io.StringIO()
                config = SetupConfig(host="vm", username="agent", system_type="agent_vm")
                with contextlib.redirect_stdout(output), report.capture():
                    if error:
                        with self.assertRaisesRegex(RuntimeError, error):
                            assert_desktop_idle(config)
                    else:
                        assert_desktop_idle(config)
                self.assertNotIn(missing.strip(), output.getvalue())
                if not list_code:
                    self.assertEqual(report.notes, ())
                self.assertEqual(popen.call_count, 3 if remaining or list_code else 4)

    @patch("desktop.session_steps.is_dry_run", return_value=False)
    @patch("desktop.session_steps.run")
    def test_unregistered_xrdp_session_also_blocks_migration(self, run, dry):
        run.side_effect = [Mock(stdout=""), Mock(returncode=0)]
        config = SetupConfig(host="vm", username="agent", system_type="agent_workstation")
        with self.assertRaisesRegex(RuntimeError, "XRDP sessions"):
            assert_desktop_idle(config)

    @patch("desktop.session_steps.run")
    def test_container_capability_failure_precedes_system_calls(self, run):
        self.capability.return_value = False
        config = SetupConfig(host="vm", username="agent", system_type="agent_workstation", machine_type="oci")
        with self.assertRaisesRegex(ValueError, "systemd"):
            assert_desktop_idle(config)
        run.assert_not_called()
        self.capability.assert_called_once_with("oci")


class DesktopSetupLogoutTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        for patcher in (patch.object(runtime, "configuration"), patch.object(runtime, "session_lock"),
                        patch.object(setup_logout.Path, "exists", return_value=True),
                        patch.object(setup_logout.time, "sleep")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_new_protocol_logs_out_once_without_changing_any_permission_mode(self):
        for mode in control_state.MODES:
            with self.subTest(mode=mode):
                current = control_state.change(mode, seconds=None, human_approved=True)
                with patch.object(runtime, "status", side_effect=[{"state": "running", "generation": "g", **current},
                                                                  {"state": "stopping", "generation": "g", **current},
                                                                  {"state": "stopped", **current}]), \
                        patch.object(runtime, "request", return_value={"logout_requested": True}) as request:
                    self.assertTrue(setup_logout.logout_for_setup())
                request.assert_called_once_with({"action": "maintenance-logout", "generation": "g"})
                self.assertEqual(control_state.status(), current)

    def test_new_protocol_lost_reply_waits_without_replaying_or_changing_permission(self):
        for error in (ConnectionResetError("reset"), BrokenPipeError("pipe"),
                      ValueError("Incomplete desktop request")):
            with self.subTest(error=type(error).__name__):
                current = control_state.change("disabled", human_approved=True)
                with patch.object(runtime, "status", side_effect=[{"state": "running", "generation": "g", **current},
                                                                  {"state": "stopped", **current}]), \
                        patch.object(runtime, "request", side_effect=error) as request:
                    self.assertTrue(setup_logout.logout_for_setup())
                request.assert_called_once_with({"action": "maintenance-logout", "generation": "g"})
                self.assertEqual(control_state.status(), current)

    def test_new_protocol_canceled_logout_fails_without_enabling_agents(self):
        current = control_state.change("human-override", seconds=None, human_approved=True)
        with patch.object(runtime, "status", return_value={"state": "running", "generation": "g", **current}), \
                patch.object(runtime, "request", return_value={"logout_requested": True}) as request, \
                patch.object(setup_logout.time, "monotonic", side_effect=[0, 61]):
            with self.assertRaisesRegex(RuntimeError, "did not finish"):
                setup_logout.logout_for_setup()
        request.assert_called_once_with({"action": "maintenance-logout", "generation": "g"})
        self.assertEqual(control_state.status(), current)

    @patch.object(runtime, "status", side_effect=[{"state": "running", "generation": "g"},
                                                 TimeoutError("timed out"),
                                                 ConnectionResetError(104, "Connection reset by peer"),
                                                 {"state": "stopped"}])
    @patch.object(runtime, "request", return_value={"generation": "g", "lease": "l"})
    def test_status_transport_errors_during_logout_wait_for_confirmed_stop(self, request, status):
        self.assertTrue(setup_logout.logout_for_setup())
        self.assertEqual(status.call_count, 4)
        deadline = status.call_args.kwargs["deadline"]
        self.assertTrue(all(call.kwargs == {"deadline": deadline} for call in status.call_args_list))
        self.assertEqual(sum(call.args[0]["action"] == "logout" for call in request.call_args_list), 1)

    def test_handoff_disconnects_do_not_replay_mutations(self):
        for action in ("pause", "resume", "acquire", "logout"):
            for error in (ConnectionResetError("reset"), BrokenPipeError("pipe"),
                          ConnectionRefusedError("gone"), FileNotFoundError("gone"),
                          ValueError("Incomplete desktop request")):
                with self.subTest(action=action, error=type(error).__name__):
                    disconnected = False

                    def respond(payload):
                        nonlocal disconnected
                        if payload["action"] == action and not disconnected:
                            disconnected = True
                            raise error
                        return {"generation": "g", "lease": "l"}

                    with patch.object(runtime, "request", side_effect=respond) as request, \
                            patch.object(runtime, "status", side_effect=[{"state": "running", "generation": "g"},
                                                                        {"state": "stopped"}]):
                        self.assertTrue(setup_logout.logout_for_setup())
                    actions = ["pause", "resume", "acquire", "logout"]
                    expected = actions[:actions.index(action) + 1]
                    if action == "logout":
                        expected.append("release")
                    expected.append("pause")
                    self.assertEqual([call.args[0]["action"] for call in request.call_args_list], expected)

    def test_real_status_client_confirms_stop_after_teardown_reset(self):
        observations = iter([{"state": "running", "generation": "g"},
                             ConnectionResetError(104, "Connection reset by peer"),
                             ConnectionRefusedError("supervisor exited")])

        def respond(payload):
            if payload["action"] == "status":
                result = next(observations)
                if isinstance(result, Exception):
                    raise result
                return result
            return {"generation": "g", "lease": "l"}

        with patch.object(runtime, "configuration", return_value={"desktop": "xfce", "username": "agent"}), \
                patch.object(runtime, "request", side_effect=respond) as request:
            self.assertTrue(setup_logout.logout_for_setup())
        self.assertEqual(sum(call.args[0]["action"] == "status" for call in request.call_args_list), 3)
        self.assertEqual(sum(call.args[0]["action"] == "logout" for call in request.call_args_list), 1)

    @patch.object(runtime, "status", side_effect=[ConnectionResetError("reset"),
                                                 BrokenPipeError("pipe"), ValueError("Incomplete desktop request"),
                                                 {"state": "stopped"}])
    @patch.object(runtime, "request")
    def test_disconnecting_initial_status_is_reobserved_without_logout(self, request, status):
        self.assertFalse(setup_logout.logout_for_setup())
        self.assertEqual(status.call_count, 4)
        request.assert_not_called()

    @patch.object(runtime, "request")
    def test_persistent_status_transport_errors_fail_within_deadline(self, request):
        for error, detail in ((ConnectionResetError("reset"), "remains disconnected"),
                              (TimeoutError("timed out"), "did not respond")):
            with self.subTest(error=type(error).__name__), \
                    patch.object(runtime, "status", side_effect=error) as status, \
                    patch.object(setup_logout.time, "monotonic", side_effect=[0, 1, 1.25, 60]):
                with self.assertRaisesRegex(RuntimeError, f"control channel {detail}"):
                    setup_logout.logout_for_setup()
                self.assertEqual(status.call_count, 2)
                self.assertTrue(all(call.kwargs == {"deadline": 60} for call in status.call_args_list))
        request.assert_not_called()

    @patch.object(setup_logout.time, "monotonic", side_effect=[0, 1, 61])
    @patch.object(runtime, "status", return_value={"state": "running", "generation": "g"})
    @patch.object(runtime, "request")
    def test_lost_logout_reply_with_running_session_is_not_success(self, request, status, clock):
        def respond(payload):
            if payload["action"] == "logout":
                raise ConnectionResetError("reset")
            return {"generation": "g", "lease": "l"}

        request.side_effect = respond
        with self.assertRaisesRegex(RuntimeError, "did not finish"):
            setup_logout.logout_for_setup()
        self.assertEqual(sum(call.args[0]["action"] == "logout" for call in request.call_args_list), 1)
        self.assertEqual(request.call_args.args[0]["action"], "pause")

    def test_nontransport_errors_are_not_retried(self):
        for error in (PermissionError("denied"), ValueError("bad protocol"), RuntimeError("bad lease")):
            with self.subTest(error=type(error).__name__):
                with patch.object(runtime, "status", side_effect=error) as status, \
                        patch.object(runtime, "request") as request:
                    with self.assertRaises(type(error)):
                        setup_logout.logout_for_setup()
                    status.assert_called_once()
                    request.assert_not_called()
                with patch.object(runtime, "status", return_value={"state": "running", "generation": "g"}) as status, \
                        patch.object(runtime, "request", side_effect=error):
                    with self.assertRaises(type(error)):
                        setup_logout.logout_for_setup()
                    status.assert_called_once()

    @patch.object(runtime, "status", side_effect=[{"state": "stopping", "generation": "g"},
                                                 ConnectionResetError("reset"),
                                                 {"state": "running", "generation": "new"}])
    @patch.object(runtime, "request")
    def test_disconnect_does_not_hide_replacement_generation(self, request, status):
        with self.assertRaisesRegex(RuntimeError, "restarted"):
            setup_logout.logout_for_setup()
        request.assert_not_called()

    @patch.object(runtime, "status", side_effect=[{"state": "running", "generation": "g", "paused": True},
                                                 {"state": "stopping", "generation": "g"}, {"state": "stopped"}])
    @patch.object(runtime, "request", return_value={"generation": "g", "lease": "l"})
    def test_paused_session_logs_out_once_and_waits(self, request, status):
        self.assertTrue(setup_logout.logout_for_setup())
        actions = [call.args[0]["action"] for call in request.call_args_list]
        self.assertEqual(actions, ["pause", "resume", "acquire", "logout", "release", "pause"])
        self.assertEqual(status.call_count, 3)

    @patch.object(runtime, "status", return_value={"state": "stopped"})
    @patch.object(runtime, "request")
    def test_stopped_desktop_is_not_started(self, request, status):
        self.assertFalse(setup_logout.logout_for_setup())
        request.assert_not_called()

    @patch.object(setup_logout.time, "monotonic", side_effect=[0, 61])
    @patch.object(runtime, "status", return_value={"state": "running", "generation": "g"})
    @patch.object(runtime, "request", return_value={"generation": "g", "lease": "l"})
    def test_canceled_logout_stops_setup_and_leaves_control_paused(self, request, status, clock):
        with self.assertRaisesRegex(RuntimeError, "did not finish"):
            setup_logout.logout_for_setup()
        self.assertEqual(request.call_args.args[0], {"action": "pause"})

    @patch.object(runtime, "status", side_effect=[{"state": "stopping", "generation": "g"},
                                                 {"state": "running", "generation": "new"}])
    @patch.object(runtime, "request")
    def test_reconnect_does_not_log_out_replacement_session(self, request, status):
        with self.assertRaisesRegex(RuntimeError, "restarted"):
            setup_logout.logout_for_setup()
        request.assert_not_called()


class DesktopServiceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.vendor = Path(directory.name) / "vendor.service"
        self.unit = Path(directory.name) / "xrdp-sesman.service"
        self.vendor.write_text(
            "[Unit]\nAfter=network.target\nBindsTo=xrdp.service other.service\n"
            "StopWhenUnneeded=true\n\n[Service]\nType=exec\n"
            "ExecStart=/usr/sbin/xrdp-sesman $SESMAN_OPTIONS --nodaemon\n"
            "[Install]\nWantedBy=multi-user.target\n")
        for name, value in (("SESMAN_VENDOR_UNIT", self.vendor), ("SESMAN_UNIT", self.unit)):
            patcher = patch(f"desktop.session_steps.{name}", value)
            patcher.start()
            self.addCleanup(patcher.stop)
        runner = patch("desktop.session_steps.run", return_value=Mock(stdout="other.service\n"))
        self.run = runner.start()
        self.addCleanup(runner.stop)

    def test_full_override_removes_frontend_dependency_and_refreshes_vendor_changes(self):
        legacy = self.unit.parent / "xrdp-sesman.service.d/shared-desktop.conf"
        legacy.parent.mkdir()
        legacy.write_text("[Unit]\nBindsTo=\nStopWhenUnneeded=false\n")
        configure_session_service()
        self.assertFalse(legacy.exists())
        content = self.unit.read_text()
        self.assertIn("BindsTo=other.service\n", content)
        self.assertNotIn("xrdp.service", content)
        self.assertIn("StopWhenUnneeded=false\n", content)
        self.assertNotIn("StopWhenUnneeded=true", content)
        self.assertIn("$SESMAN_OPTIONS --nodaemon", content)
        self.vendor.write_text(self.vendor.read_text() + "Alias=example.service\n")
        configure_session_service()
        self.assertIn("Alias=example.service", self.unit.read_text())
        self.run.reset_mock()
        configure_session_service()
        self.assertNotIn(["systemctl", "daemon-reload"], [c.args[0] for c in self.run.call_args_list])

    def test_custom_override_is_preserved(self):
        self.unit.write_text("[Unit]\nDescription=Administrator unit\n")
        with self.assertRaisesRegex(RuntimeError, "administrator migration"):
            configure_session_service()
        self.assertEqual(self.unit.read_text(), "[Unit]\nDescription=Administrator unit\n")
        self.run.assert_not_called()

    def test_remaining_dropin_dependency_fails_closed(self):
        self.run.return_value.stdout = "xrdp.service\n"
        with self.assertRaisesRegex(RuntimeError, "still ties desktop"):
            configure_session_service()


class DesktopSupervisorTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(Path, "home", return_value=self.home))

    def test_failed_desktop_launch_removes_control_socket(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(runtime, "configuration", return_value={"desktop": "xfce", "username": "agent"}), \
                patch.object(runtime, "session_lock"), patch.object(runtime.pwd, "getpwnam"), \
                patch.object(runtime.os, "chdir"), patch.object(runtime.os, "chmod"), \
                patch.object(runtime, "runtime_directory", return_value=Path(directory)), \
                patch.dict("os.environ", {"DISPLAY": ":10"}), \
                patch.object(runtime.socket, "socket") as socket, \
                patch.object(runtime.subprocess, "Popen", side_effect=FileNotFoundError("desktop executable missing")):
            path = Path(directory) / "control.sock"
            socket.return_value.__enter__.return_value.bind.side_effect = lambda _: path.touch()
            with self.assertRaisesRegex(FileNotFoundError, "desktop executable missing"):
                runtime.serve()
            self.assertFalse(path.exists())

    @patch.object(runtime, "configuration", return_value={"desktop": "xfce", "username": "agent"})
    @patch.object(runtime, "session_lock")
    @patch.object(runtime.pwd, "getpwnam")
    @patch.object(runtime.os, "chdir")
    @patch.object(runtime.os, "killpg")
    @patch.object(runtime.signal, "signal")
    @patch.object(runtime.subprocess, "Popen")
    @patch.object(runtime.socket, "socket")
    @patch.object(runtime, "receive", return_value={"action": "status"})
    @patch.object(runtime.DesktopSession, "handle", return_value={"state": "running"})
    def test_client_reset_does_not_end_desktop(self, handle, receive, socket, popen,
                                             signal, killpg, chdir, account, lock, config):
        process = popen.return_value
        process.poll.side_effect = [None, None, 0]
        server = socket.return_value.__enter__.return_value
        connection = Mock()
        connection.getsockopt.return_value = struct.pack("3i", 1, runtime.os.getuid(), 1)
        connection.sendall.side_effect = ConnectionResetError("client left")
        connection.__enter__ = Mock(return_value=connection)
        connection.__exit__ = Mock(return_value=False)
        server.accept.return_value = (connection, None)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(runtime, "runtime_directory", return_value=Path(directory)), \
                patch.dict("os.environ", {"DISPLAY": ":10"}), patch.object(runtime.os, "chmod"):
            self.assertEqual(runtime.serve(), 0)
        # A second request was accepted after the first client disconnected.
        self.assertEqual(server.accept.call_count, 2)


class DesktopCliTests(unittest.TestCase):
    @patch.object(runtime, "status", return_value={"state": "running", "generation": "g", "control_revision": "r"})
    @patch.object(runtime, "request", side_effect=RuntimeError("human-override"))
    def test_cli_paced_input_reports_failure_without_replaying(self, request, status):
        parser = argparse.ArgumentParser()
        add_desktop_subparser(parser.add_subparsers())
        args = parser.parse_args(["desktop", "input", "--generation", "g", "--geometry", "1280", "720",
                                 "text", "--text", "abc", "--delay-ms", "10"])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(run_desktop_command(args), 1)
        self.assertEqual(json.loads(output.getvalue())["submitted_characters"], 0)
        request.assert_called_once()
        self.assertEqual(request.call_args.args[0]["control_revision"], "r")

    @patch.object(runtime, "status", return_value={"state": "running", "generation": "g", "control_revision": "r"})
    @patch.object(runtime, "request", side_effect=[{"generation": "g", "windows": [], "truncated": False},
                                                 {"pid": 42, "launch": "token", "generation": "g"}])
    @patch.object(client, "wait_for_window", side_effect=RuntimeError("Timed out"))
    def test_launch_wait_failure_preserves_pid_without_relaunching(self, wait, request, status):
        parser = argparse.ArgumentParser()
        add_desktop_subparser(parser.add_subparsers())
        args = parser.parse_args(["desktop", "exec", "--wait-window", "Editor", "--", "editor"])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(run_desktop_command(args), 1)
        result = json.loads(output.getvalue())
        self.assertEqual(result["launch"], "token")
        self.assertEqual(result["pid"], 42)
        self.assertEqual(result["error"], "Timed out")
        self.assertEqual([call.args[0]["action"] for call in request.call_args_list], ["windows", "exec"])

    @patch.object(runtime, "status", return_value={"state": "running", "generation": "current", "control_revision": "r"})
    @patch.object(runtime, "request", return_value={"output": "/tmp/app.png"})
    def test_window_screenshot_routes_without_acquiring_control(self, request, status):
        parser = argparse.ArgumentParser()
        add_desktop_subparser(parser.add_subparsers())
        args = parser.parse_args(["desktop", "screenshot", "--window", "0x123", "--output", "/tmp/app.png"])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run_desktop_command(args), 0)
        request.assert_called_once_with({"action": "screenshot", "generation": "current", "control_revision": "r",
                                        "window": "0x123", "active_window": False, "output": "/tmp/app.png", "deadline": ANY})

    @patch.object(runtime, "status", return_value={"state": "starting"})
    @patch.object(runtime, "request")
    def test_starting_desktop_gets_accurate_guidance(self, request, status):
        args = argparse.Namespace(desktop_command="exec", argv=["editor"])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(run_desktop_command(args), 1)
        self.assertIn("starting", json.loads(output.getvalue())["error"])
        request.assert_not_called()

    @patch.object(runtime, "status", return_value={"state": "running", "generation": "current", "control_revision": "r"})
    @patch.object(runtime, "request", return_value={"pid": 42})
    def test_exec_sends_the_invoking_shell_directory(self, request, status):
        args = argparse.Namespace(desktop_command="exec", argv=["--", "editor", "relative.txt"])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run_desktop_command(args), 0)
        request.assert_called_once()
        self.assertEqual(request.call_args.args[0]["cwd"], str(Path.cwd()))
        self.assertEqual(request.call_args.args[0]["argv"], ["editor", "relative.txt"])

    def test_lite_server_reconciles_firewall_before_enabling_rdp(self):
        from plugins.server import build_server_steps
        from security.steps import configure_firewall
        from desktop.xrdp_steps import install_xrdp

        config = SetupConfig(host="vm", username="agent", system_type="server_lite",
                             include_desktop=True, enable_rdp=True)
        steps = [step for _, step in build_server_steps(config)]
        self.assertEqual(steps.count(configure_firewall), 1)
        self.assertLess(steps.index(configure_firewall), steps.index(install_xrdp))

    def test_remote_parser_does_not_turn_headless_forwarding_into_desktop(self):
        parser = create_setup_argument_parser("Remote", for_remote=True)
        args = parser.parse_args(["--system-type", "agent_vm", "--username", "agent"])
        args.host = "localhost"
        config = SetupConfig.from_args(args, "agent_vm")
        self.assertFalse(config.include_desktop)
        args = parser.parse_args(["--system-type", "agent_vm", "--username", "agent", "--desktop", "xfce"])
        args.host = "localhost"
        self.assertTrue(SetupConfig.from_args(args, "agent_vm").include_desktop)

    @patch.object(runtime, "status", return_value={"state": "stopped"})
    @patch.object(runtime, "start")
    def test_screenshot_does_not_implicitly_start_desktop(self, start, status):
        parser = argparse.ArgumentParser()
        add_desktop_subparser(parser.add_subparsers())
        args = parser.parse_args(["desktop", "screenshot", "--output", "/tmp/screen.png"])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run_desktop_command(args), 1)
        start.assert_not_called()


class DesktopPrivateRuntimeTests(unittest.TestCase):
    @patch.object(runtime, 'run_tool')
    def test_client_list_fallback_preserves_order_and_normalizes_ids(self, tool):
        for unavailable in (
            '_NET_CLIENT_LIST_STACKING:  not found.',
            '_NET_CLIENT_LIST_STACKING:  no such atom on any window.',
            '_NET_CLIENT_LIST_STACKING(STRING) = "0x123"',
            '_NET_CLIENT_LIST_STACKING(WINDOW): window id # 0x123, broken',
            '_NET_CLIENT_LIST_STACKING(WINDOW): window id # 0x0',
            RuntimeError('xprop failed'), OSError('missing xprop'),
            subprocess.TimeoutExpired('xprop', 3),
        ):
            with self.subTest(unavailable=unavailable):
                tool.reset_mock()
                tool.side_effect = [unavailable, '_NET_CLIENT_LIST(WINDOW): window id # 0x00AB, 0x123']
                self.assertEqual(runtime.window_ids(), ['0xab', '0x123'])
                self.assertEqual([call.args[0][-1] for call in tool.call_args_list],
                                 ['_NET_CLIENT_LIST_STACKING', '_NET_CLIENT_LIST'])

    @patch.object(runtime, 'run_tool')
    def test_valid_stacking_metadata_is_authoritative_without_fallback(self, tool):
        for value, expected in (('', []), (' 0x123, 0x456', ['0x123', '0x456'])):
            with self.subTest(value=value):
                tool.reset_mock()
                tool.return_value = '_NET_CLIENT_LIST_STACKING(WINDOW): window id #' + value
                self.assertEqual(runtime.window_ids(), expected)
                tool.assert_called_once()
        tool.reset_mock()
        tool.side_effect = ['_NET_CLIENT_LIST_STACKING:  not found.',
                            '_NET_CLIENT_LIST(WINDOW): window id #']
        self.assertEqual(runtime.window_ids(), [])
        self.assertEqual(tool.call_count, 2)

    @patch.object(runtime, 'run_tool')
    def test_unavailable_or_malformed_metadata_is_not_an_empty_list(self, tool):
        for value in ('', '_NET_CLIENT_LIST:  not found.',
                      '_NET_CLIENT_LIST(CARDINAL) = 291',
                      '_NET_CLIENT_LIST(WINDOW): window id # 0x123, invalid',
                      '_NET_CLIENT_LIST(WINDOW): window id # 0x0', RuntimeError('unreadable')):
            with self.subTest(value=value):
                tool.side_effect = ['_NET_CLIENT_LIST_STACKING:  not found.', value]
                with self.assertRaisesRegex(RuntimeError, 'window metadata unavailable'):
                    runtime.window_ids()

    @patch.object(runtime, 'run_tool')
    def test_active_window_query_never_falls_back_to_client_inventory(self, tool):
        for value, expected in (('0x00AB', ['0xab']), ('0x00AB, 0x0', ['0xab']), ('0x0', [])):
            with self.subTest(value=value):
                tool.reset_mock()
                tool.return_value = '_NET_ACTIVE_WINDOW(WINDOW): window id # ' + value
                self.assertEqual(runtime.window_ids('_NET_ACTIVE_WINDOW'), expected)
                tool.assert_called_once_with(['xprop', '-root', '_NET_ACTIVE_WINDOW'], timeout=3)
        for value in ('_NET_ACTIVE_WINDOW:  not found.',
                      '_NET_ACTIVE_WINDOW(WINDOW): window id #',
                      '_NET_ACTIVE_WINDOW(WINDOW): window id # 0x123, 0x456'):
            with self.subTest(value=value):
                tool.reset_mock()
                tool.return_value = value
                with self.assertRaisesRegex(RuntimeError, 'window metadata unavailable'):
                    runtime.window_ids('_NET_ACTIVE_WINDOW')
                tool.assert_called_once()

    def test_unconfigured_desktop_explains_how_to_enable_it(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(runtime, "CONFIG_PATH", Path(directory) / "desktop.json"):
            with self.assertRaisesRegex(RuntimeError, "not configured.*--desktop"):
                runtime.configuration()

    def test_runtime_directory_rejects_nonprivate_parent(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            parent.chmod(0o755)
            with patch.object(runtime, "Path", return_value=parent):
                with self.assertRaisesRegex(RuntimeError, "private logind"):
                    runtime.runtime_directory()
            self.assertFalse((parent / "basaltwater-desktop").exists())

    def test_runtime_directory_is_private_and_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            with patch.object(runtime, "Path", return_value=parent):
                first = runtime.runtime_directory()
                self.assertEqual(runtime.runtime_directory(), first)
            self.assertEqual(first.stat().st_mode & 0o777, 0o700)

    def test_runtime_directory_rejects_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            (parent / "basaltwater-desktop").symlink_to(parent, target_is_directory=True)
            with patch.object(runtime, "Path", return_value=parent):
                with self.assertRaisesRegex(RuntimeError, "Unsafe"):
                    runtime.runtime_directory()
