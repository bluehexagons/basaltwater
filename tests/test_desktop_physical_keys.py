"""Physical key input on Debian, without an X server."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from desktop import client, control_state, physical_keys, session_runtime as runtime

HUMAN, INJECTED = 7, 5


class FakeKeyboards(physical_keys.Keyboards):
    """Model the server rule that the keyboard used last sets the session map."""

    def __init__(self, human="xfree86", injected="xfree86", session="xfree86"):
        self.human, self.injected, self.display = HUMAN, INJECTED, 1
        self.maps = {HUMAN: human, INJECTED: injected, physical_keys.CORE_KEYBOARD: session}
        self.keys = []
        self.x11 = Mock()
        self.xtst = Mock()
        self.xtst.XTestFakeKeyEvent.side_effect = self.key
        self.xtst.XTestFakeDeviceKeyEvent.side_effect = lambda display, device, code, down, *rest: self.used(HUMAN)
        self.xi = Mock()

    def used(self, device):
        self.maps[physical_keys.CORE_KEYBOARD] = self.maps[device]

    def key(self, display, code, down, delay):
        self.used(INJECTED)
        if code != physical_keys.UNUSED_KEYCODE:
            self.keys.append((code, down, delay))

    def uses_evdev(self, device):
        return self.maps[device] == "evdev"

    def _load_evdev(self):
        self.maps[INJECTED] = "evdev"

    def _copy_human(self):
        self.maps[INJECTED] = self.maps[HUMAN]


class KeyboardTests(unittest.TestCase):
    def setUp(self):
        self.sleep = self.enterContext(patch.object(physical_keys.time, "sleep"))

    def test_physical_and_session_layouts_never_change_the_human_keyboard(self):
        keyboards = FakeKeyboards()
        self.assertTrue(keyboards.select(physical=True))
        self.assertEqual(keyboards.maps, {HUMAN: "xfree86", INJECTED: "evdev", physical_keys.CORE_KEYBOARD: "evdev"})
        self.sleep.assert_called_once_with(physical_keys.CLIENT_SETTLE_SECONDS)
        self.assertFalse(keyboards.select(physical=True))
        self.sleep.assert_called_once()
        self.assertTrue(keyboards.select(physical=False))
        self.assertEqual(set(keyboards.maps.values()), {"xfree86"})
        self.assertEqual(keyboards.keys, [])

    def test_a_session_that_already_uses_evdev_is_left_alone(self):
        keyboards = FakeKeyboards(*["evdev"] * 3)
        with patch.object(keyboards, "_load_evdev") as load, patch.object(keyboards, "_copy_human") as copy:
            for physical in (True, False):
                self.assertFalse(keyboards.select(physical=physical))
        load.assert_not_called()
        copy.assert_not_called()

    def test_reconnect_that_resets_the_injected_map_loads_it_again(self):
        keyboards = FakeKeyboards()
        keyboards.select(physical=True)
        keyboards.maps.update({INJECTED: "xfree86", physical_keys.CORE_KEYBOARD: "xfree86"})
        with self.assertRaisesRegex(RuntimeError, "no key was sent"):
            keyboards.tap([103])
        self.assertEqual(keyboards.keys, [])
        keyboards.select(physical=True)
        keyboards.tap([103])
        self.assertEqual([code for code, *_ in keyboards.keys], [111, 111])

    def test_layout_that_does_not_load_or_reach_applications_fails(self):
        keyboards = FakeKeyboards()
        with patch.object(keyboards, "_load_evdev"), self.assertRaisesRegex(RuntimeError, "requested layout"):
            keyboards.select(physical=True)
        with patch.object(keyboards, "_publish"), \
                patch.object(physical_keys.time, "monotonic", side_effect=[0, 2]), \
                self.assertRaisesRegex(RuntimeError, "Applications did not receive"):
            keyboards.select(physical=True)

    def test_chord_queues_every_release_in_reverse_before_waiting(self):
        keyboards = FakeKeyboards(injected="evdev", session="evdev")
        keyboards.x11.XSync.side_effect = lambda *args: self.assertEqual(len(keyboards.keys), 4)
        keyboards.tap([29, 30])
        self.assertEqual(keyboards.keys, [(37, 1, 0), (38, 1, 0), (38, 0, physical_keys.PRESS_MS), (37, 0, 0)])
        keyboards.x11.XSync.assert_called_once()

    @patch.object(physical_keys, "Keyboards")
    def test_command_line_refuses_bad_requests_before_opening_the_display(self, keyboards):
        for arguments in ([], ["tap"], ["tap", "0"], ["tap", "248"], ["tap", "x"], ["session", "1"], ["other"]):
            with self.subTest(arguments), contextlib.redirect_stderr(io.StringIO()) as error:
                self.assertEqual(physical_keys.main(arguments), 1)
                self.assertTrue(error.getvalue().strip())
        keyboards.assert_not_called()
        self.assertEqual(physical_keys.main(["tap", "29", "30"]), 0)
        keyboards.return_value.tap.assert_called_once_with([29, 30])
        keyboards.side_effect = OSError("libXi.so.6")
        with contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(physical_keys.main(["physical"]), 1)
        self.assertIn(f"{physical_keys.UNAVAILABLE}: libXi.so.6", error.getvalue())


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(Path, "home", return_value=home))
        self.enterContext(patch.object(runtime, "geometry", return_value=[1280, 720]))
        self.enterContext(patch.object(runtime, "window_manager_ready", return_value=True))
        self.enterContext(patch.dict("os.environ", {"DISPLAY": ":10"}))
        self.tool = self.enterContext(patch.object(runtime, "run_tool", return_value=""))
        self.popen = self.enterContext(patch.object(runtime.subprocess, "Popen", return_value=Mock(pid=42)))
        process = Mock(pid=54321)
        process.poll.return_value = None
        self.session = runtime.DesktopSession({"desktop": "xfce", "username": "agent"}, process)

    def act(self, action="input", **fields):
        return self.session.handle({"action": action, "generation": self.session.generation, "geometry": [1280, 720],
                                    "control_revision": control_state.status()["control_revision"], **fields})

    def calls(self):
        """Name each key operation and forget it."""
        found = [call.args[0][2:] if call.args[0][0] == "/usr/bin/python3" else call.args[0][:2]
                 for call in self.tool.call_args_list]
        self.tool.reset_mock()
        return found

    def test_ordinary_keys_and_text_never_touch_the_keymap(self):
        self.act(kind="key", key="Right")
        self.act(kind="text", text="a")
        self.assertEqual(self.calls(), [["xdotool", "key"], ["xdotool", "type"]])

    def test_physical_keys_switch_once_and_other_actions_restore_first(self):
        self.assertEqual(self.act(kind="keycode", codes=[103])["input_delivery"], "completed")
        self.assertEqual(self.calls(), [["physical"], ["tap", "103"]])
        self.act(kind="key", key="w")
        self.assertEqual(self.calls(), [["session"], ["xdotool", "key"]])
        self.act(kind="key", key="w")
        self.assertEqual(self.calls(), [["xdotool", "key"]])
        self.act(kind="keycode", codes=[103])
        self.act("exec", argv=["game"])
        self.assertEqual(self.calls(), [["physical"], ["tap", "103"], ["session"]])
        self.popen.assert_called_once()

    def test_idle_time_and_human_control_restore_the_session_layout(self):
        self.act(kind="keycode", codes=[103])
        self.calls()
        self.session.expire_physical_keys()
        self.assertEqual(self.calls(), [])
        control_state.change("human-override", human_approved=True)
        self.session.expire_physical_keys()
        self.assertEqual(self.calls(), [["session"]])
        control_state.change("enabled", human_approved=True)
        self.act(kind="keycode", codes=[103])
        self.calls()
        with patch.object(runtime.time, "monotonic", return_value=self.session.physical_keys_until):
            self.session.expire_physical_keys()
        self.assertEqual(self.calls(), [["session"]])
        self.session.expire_physical_keys()
        self.assertEqual(self.calls(), [])

    def test_failed_switch_sends_no_key_and_is_still_undone(self):
        self.tool.side_effect = RuntimeError("layout unavailable")
        with self.assertRaisesRegex(RuntimeError, "layout unavailable") as raised:
            self.act(kind="keycode", codes=[103])
        self.assertEqual(raised.exception.receipt["input_delivery"], "not-sent")
        self.assertEqual(self.calls(), [["physical"]])
        with patch.object(runtime.time, "monotonic", return_value=self.session.physical_keys_until), \
                contextlib.redirect_stderr(io.StringIO()):
            self.session.expire_physical_keys()  # Keep trying after another failure.
        self.assertIsNotNone(self.session.physical_keys_until)
        self.assertEqual(self.calls(), [["session"]])

    def test_unavailable_worker_does_not_block_ordinary_keys(self):
        self.tool.side_effect = RuntimeError(f"python3 failed: {physical_keys.UNAVAILABLE}: libXi.so.6")
        with self.assertRaisesRegex(RuntimeError, "libXi"):
            self.act(kind="keycode", codes=[103])
        self.tool.side_effect = None
        self.assertEqual(self.act(kind="key", key="w")["input_delivery"], "completed")
        self.assertEqual(self.calls(), [["physical"], ["xdotool", "key"]])

    def test_unreadable_control_state_does_not_stop_the_desktop(self):
        self.act(kind="keycode", codes=[103])
        with patch.object(control_state, "status", side_effect=ValueError("damaged")), \
                contextlib.redirect_stderr(io.StringIO()) as error:
            self.session.expire_physical_keys()
        self.assertIn("damaged", error.getvalue())
        self.assertIsNotNone(self.session.physical_keys_until)

    def test_failed_restore_blocks_ordinary_keys(self):
        self.act(kind="keycode", codes=[103])
        self.tool.side_effect = RuntimeError("restore failed")
        with self.assertRaisesRegex(RuntimeError, "restore failed") as raised:
            self.act(kind="key", key="w")
        self.assertEqual(raised.exception.receipt["input_delivery"], "not-sent")

    def test_invalid_codes_are_refused_before_the_keymap_changes(self):
        for codes in ([], [0], [248], [30, 30], ["30"], None):
            with self.subTest(codes=codes), self.assertRaises(ValueError):
                self.act(kind="keycode", codes=codes)
        self.assertEqual(self.calls(), [])


class ClientTests(unittest.TestCase):
    def test_older_running_desktop_is_reported_before_any_request(self):
        step = {"action": "input", "kind": "keycode", "codes": [103], "geometry": [1280, 720]}
        current = {"state": "running", "generation": "g", "control_revision": "r", "agent_control": "enabled",
                   "input_capabilities": ["observation-input"]}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(runtime, "status", return_value=current), \
                patch.object(runtime, "request", return_value={"input_delivery": "completed"}) as request:
            plan = Path(directory) / "plan.json"
            plan.write_text(json.dumps([step]))
            for send in (lambda: client.send_action({**step, "generation": "g"}), lambda: client.run_sequence(str(plan), "g")):
                with self.assertRaisesRegex(ValueError, "does not support physical keycodes"):
                    send()
            request.assert_not_called()
            current["input_capabilities"].append("keycode")
            self.assertEqual(client.send_action({**step, "generation": "g"})["input_delivery"], "completed")
            self.assertEqual(client.run_sequence(str(plan), "g")["completed"], 1)


if __name__ == "__main__":
    unittest.main()
