"""Window identity and focus checks for observation-bound Debian typing."""

from __future__ import annotations

import time
import unittest
from unittest.mock import Mock, patch

from desktop import session_runtime as runtime
from desktop.observations import CaptureObservation


class PacedWindowInputTests(unittest.TestCase):
    def setUp(self):
        self.window = {"id": "0x42", "title": "Document", "identity": "saved",
                       "origin": [0, 0], "geometry": [300, 200], "visible": True,
                       "system_window": False, "pid": 123, "class": "Editor"}
        self.edited = self.window | {"title": "*Document", "identity": "unsaved"}
        self.enterContext(patch.object(runtime.control_state, "status", return_value={"control_revision": "revision"}))
        process = Mock()
        process.poll.return_value = None
        self.session = runtime.DesktopSession({}, process)
        self.observation = CaptureObservation(time.monotonic(), 60, [800, 600], window=self.window)
        self.payload = {"action": "input", "kind": "text", "text": "Aé", "delay_ms": 10,
                        "geometry": [800, 600], "observation_id": self.observation.id,
                        "generation": self.session.generation, "control_revision": "revision"}
        self.enterContext(patch.object(runtime, "geometry", return_value=[800, 600]))
        self.enterContext(patch.object(runtime.control_state, "require_enabled"))
        self.enterContext(patch.object(runtime.time, "sleep"))
        self.enterContext(patch.object(runtime, "window_ids", return_value=[self.window["id"]]))
        self.details = self.enterContext(patch.object(runtime, "window_details"))
        self.typed = []
        self.focus = iter(["321", "321"])

        def run(argv, *, timeout):
            if argv == ["xdotool", "getwindowfocus", "-f"]:
                return next(self.focus)
            self.assertEqual(argv[:5], ["xdotool", "type", "--delay", "1", "--"])
            self.typed.append(argv[5])
            return ""

        self.enterContext(patch.object(runtime, "run_tool", side_effect=run))

    def type_text(self):
        self.session.observation = self.observation
        return self.session.handle(self.payload)

    def test_edit_title_change_retains_window_target(self):
        self.details.side_effect = [self.window, self.edited]
        result = self.type_text()
        self.assertEqual(self.typed, ["A", "é"])
        self.assertEqual(result["submitted_characters"], 2)
        self.assertEqual(result["input_delivery"], "completed")

    def test_stale_title_before_first_character_refuses_input(self):
        self.details.return_value = self.edited
        with self.assertRaisesRegex(ValueError, "Observed window changed") as failure:
            self.type_text()
        self.assertEqual(self.typed, [])
        self.assertEqual(failure.exception.receipt["input_delivery"], "not-sent")

    def test_focus_change_stops_the_burst_even_with_same_active_window(self):
        self.details.side_effect = [self.window, self.edited]
        self.focus = iter(["321", "322"])
        with self.assertRaisesRegex(ValueError, "X keyboard focus changed") as failure:
            self.type_text()
        self.assertEqual(self.typed, ["A"])
        self.assertEqual(failure.exception.receipt["input_delivery"], "partial")
        self.assertEqual(failure.exception.receipt["submitted_characters"], 1)

    def test_moved_or_replaced_window_stops_the_burst(self):
        for change in ({"origin": [10, 0]}, {"pid": 456}):
            with self.subTest(change=change):
                self.details.side_effect = [self.window, self.edited | change]
                self.focus = iter(["321", "321"])
                self.typed.clear()
                with self.assertRaisesRegex(ValueError, "Observed window changed"):
                    self.type_text()
                self.assertEqual(self.typed, ["A"])
