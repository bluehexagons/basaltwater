"""Portal session contracts with mocked system calls; no real desktop access."""

from __future__ import annotations

import argparse
import fcntl
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import struct
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from desktop import native_session as native
from desktop import control_state, native_grants, native_handoff
from desktop import client
from desktop.portal import Portal, PortalRequestError, REMOTE, SCREENCAST
from lib import desktop_cli


class PrivateHomeTestCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(Path, "home", return_value=self.home))


class NativeControlTests(PrivateHomeTestCase):
    def setUp(self):
        super().setUp()
        self.portal = Mock(fd=42)
        self.session = native.NativeSession(self.portal)
        self.session.state = "running"
        self.session.node = 17
        self.session.logical_size = [1280, 720]
        self.session.geometry = [2560, 1440]
        self.session.captured = time.monotonic()
        self.payload = {"generation": self.session.generation,
                        "control_revision": control_state.status()["control_revision"],
                        "geometry": self.session.geometry}

    def test_scaled_pointer_targets_the_consent_selected_stream(self):
        result = self.session.handle({**self.payload, "action": "input", "kind": "click", "x": 400, "y": 200})
        self.assertEqual(result["geometry"], [2560, 1440])
        self.portal.notify.assert_any_call("NotifyPointerMotionAbsolute", "udd", 17, 200.0, 100.0)
        self.portal.notify.assert_any_call("NotifyPointerButton", "iu", 272, 1)
        self.portal.notify.assert_any_call("NotifyPointerButton", "iu", 272, 0)

    def test_override_revokes_revision_and_references_without_stopping_desktop(self):
        self.session.elements["ref"] = {"pid":42, "observed_at":time.monotonic()}
        control_state.change("human-override", human_approved=True)
        self.assertEqual(self.session.handle({"action": "status"})["agent_control"], "human-override")
        self.assertFalse(self.session.elements)
        with self.assertRaisesRegex(RuntimeError, "human-override"):
            self.session.handle({**self.payload, "action":"input", "kind":"key", "key":"Return"})
        control_state.change("enabled", human_approved=True)
        with self.assertRaisesRegex(ValueError, "control changed"):
            self.session.handle({**self.payload, "action":"input", "kind":"key", "key":"Return"})
        self.portal.notify.assert_not_called()

    def test_socket_refuses_control_changes_even_with_claimed_approval(self):
        before = control_state.status()
        for mode in control_state.MODES:
            for approved in (False, True):
                with self.subTest(mode=mode, approved=approved), self.assertRaisesRegex(PermissionError, "KDE control window"):
                    self.session.handle({"action": "control", "mode": mode, "human_approved": approved})
                self.assertEqual(control_state.status(), before)
        for action in ("acquire", "release", "pause", "resume"):
            with self.subTest(action=action), self.assertRaises(ValueError):
                self.session.handle({**self.payload, "action": action})
        self.assertEqual(control_state.status(), before)
        self.portal.notify.assert_not_called()

    def test_blocked_modes_keep_observations_available_and_never_deliver_mutations(self):
        for mode in ("human-override", "disabled"):
            control_state.change(mode, human_approved=True)
            with patch.object(native.accessibility, "worker_request", return_value={"windows": []}) as worker:
                self.assertEqual(self.session.handle({**self.payload, "action": "windows"})["windows"], [])
                worker.assert_called_once()
            with patch.object(native.subprocess, "Popen") as launch:
                for action in ("input", "element", "exec", "renew"):
                    with self.subTest(mode=mode, action=action), self.assertRaisesRegex(RuntimeError, mode):
                        self.session.handle({**self.payload, "action": action})
                launch.assert_not_called()
            self.assertEqual(self.session.handle({"action": "status"})["agent_control"], mode)
        self.portal.notify.assert_not_called()

    def test_stale_generation_revision_capture_and_out_of_bounds_reject_input(self):
        cases = [
            {"generation":"old"}, {"control_revision":"old"}, {"geometry":[1280,720]},
            {"x":-1}, {"x":2560}, {"button":10},
        ]
        for fields in cases:
            with self.subTest(fields=fields), self.assertRaises((ValueError,RuntimeError)):
                self.session.handle({**self.payload,"action":"input","kind":"click","x":1,"y":1,**fields})
        self.session.captured = time.monotonic() - 61
        with self.assertRaisesRegex(ValueError, "recent screenshot"):
            self.session.handle({**self.payload,"action":"input","kind":"click","x":1,"y":1})
        self.portal.notify.assert_not_called()

    def test_external_handback_invalidates_accessibility_and_pointer_observations(self):
        for mode in ("human-override", "disabled", "enabled"):
            self.session.elements["old"] = {"pid": 42, "observed_at": time.monotonic()}
            self.session.captured = time.monotonic()
            current = control_state.change(mode, seconds=None, human_approved=True)
            self.assertEqual(self.session.snapshot_status()["control_revision"], current["control_revision"])
            self.assertFalse(self.session.elements)
            self.assertEqual(self.session.captured, 0)
        payload = {**self.payload, "control_revision": current["control_revision"]}
        with self.assertRaisesRegex(ValueError, "recent screenshot"):
            self.session.handle({**payload, "action": "input", "kind": "click", "x": 1, "y": 1})
        with patch.object(native.accessibility, "worker_request") as worker, self.assertRaisesRegex(ValueError, "stale"):
            self.session.handle({**payload, "action": "element", "ref": "old", "operation": "focus"})
        worker.assert_not_called()
        self.portal.notify.assert_not_called()

    def test_expiration_and_portal_revocation_block_further_actions(self):
        self.session.until = time.monotonic() - 1
        with self.assertRaisesRegex(RuntimeError, "not ready"):
            self.session.handle({**self.payload,"action":"exec","argv":["editor"],"cwd":"/"})
        self.session.close()
        self.assertTrue(self.session.stopping.is_set())
        self.assertEqual(self.session.state,"stopped")
        self.assertEqual(control_state.status()["agent_control"], "enabled")
        self.portal.notify.assert_not_called()

    def test_text_releases_pressed_keys_on_failed_delivery(self):
        self.portal.notify.side_effect = [RuntimeError("revoked"), None]
        with self.assertRaisesRegex(RuntimeError,"revoked"):
            self.session.handle({**self.payload,"action":"input","kind":"text","text":"a"})
        self.assertEqual(self.portal.notify.call_args.args, ("NotifyKeyboardKeysym","iu",ord("a"),0))

    def test_hold_keeps_press_before_release_for_requested_duration(self):
        clock = [time.monotonic()]
        delivered = []
        self.portal.notify.side_effect = lambda *args: delivered.append((clock[0], args))
        with patch.object(native, "keysyms", return_value=[0xff0d]), \
                patch.object(native.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(self.session.stopping, "wait", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)):
            self.session.handle({**self.payload, "action": "input", "kind": "key", "key": "Return", "hold_ms": 120})
        self.assertGreaterEqual(delivered[-1][0] - delivered[0][0], .119)
        self.assertEqual(delivered[-1][1][-1], 0)

    def test_override_interrupts_held_pointer_and_releases_before_new_control(self):
        pressed = threading.Event()
        errors = []
        self.portal.notify.side_effect = lambda *args: pressed.set() if args == ("NotifyPointerButton", "iu", 272, 1) else None
        def work():
            try:
                self.session.handle({**self.payload, "action": "input", "kind": "click", "x": 1, "y": 1, "hold_ms": 5000})
            except RuntimeError as exc:
                errors.append(str(exc))
        worker = threading.Thread(target=work)
        worker.start()
        try:
            self.assertTrue(pressed.wait(1))
            control_state.change("human-override", human_approved=True)
            worker.join(1)
            self.assertFalse(worker.is_alive())
            self.assertIn("human-override", errors[0])
            self.assertEqual(self.portal.notify.call_args.args, ("NotifyPointerButton", "iu", 272, 0))
            self.assertFalse(self.session.input_active)
        finally:
            self.session.close()
            worker.join(1)

    def test_cancelled_hold_releases_all_keys_and_invalid_holds_deliver_nothing(self):
        cancelled = threading.Event()
        self.portal.notify.side_effect = lambda *args: cancelled.set() if args == ("NotifyKeyboardKeysym", "iu", 101, 1) else None
        with patch.object(native, "keysyms", return_value=[100, 101]), self.assertRaisesRegex(RuntimeError, "disconnected"):
            self.session.handle({**self.payload, "action": "input", "kind": "key", "key": "ctrl+s", "hold_ms": 100, "_cancelled": cancelled.is_set})
        self.assertEqual(self.portal.notify.call_args_list[-2:], [call("NotifyKeyboardKeysym", "iu", 101, 0), call("NotifyKeyboardKeysym", "iu", 100, 0)])
        self.portal.reset_mock()
        for hold in (-1, 5001, True, "120"):
            with self.subTest(hold=hold), self.assertRaises(ValueError):
                self.session.handle({**self.payload, "action": "input", "kind": "click", "x": 1, "y": 1, "hold_ms": hold})
        self.portal.notify.assert_not_called()

    def test_failed_release_still_releases_modifiers_and_stops_control(self):
        self.portal.notify.side_effect = [None, None, RuntimeError("release failed"), None]
        with patch.object(native, "keysyms", return_value=[100, 101]), self.assertRaisesRegex(RuntimeError, "control stopped"):
            self.session.handle({**self.payload, "action":"input", "kind":"key", "key":"ctrl+s"})
        self.assertEqual(self.portal.notify.call_args.args, ("NotifyKeyboardKeysym", "iu", 100, 0))
        self.assertTrue(self.session.stopping.is_set())

    def test_launch_enables_only_task_accessibility_and_preserves_cwd(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"NO_AT_BRIDGE":"1", "GTK_MODULES":"existing", "AT_SPI_BUS_ADDRESS":"foreign"}), patch.object(native.subprocess, "Popen", return_value=Mock(pid=42)) as launch:
            result = self.session.handle({**self.payload, "action":"exec", "argv":["editor", "task.svg"], "cwd":directory})
            env = launch.call_args.kwargs["env"]
            self.assertEqual(env["NO_AT_BRIDGE"], "0")
            self.assertEqual(env["GTK_MODULES"], "existing:atk-bridge")
            self.assertNotIn("AT_SPI_BUS_ADDRESS", env)
            self.assertEqual(os.environ["NO_AT_BRIDGE"], "1")
            self.assertEqual(launch.call_args.kwargs["cwd"], directory)
            self.assertEqual(result["pid"], 42)

    def test_observed_reference_is_pid_scoped_and_expires_after_mutations(self):
        self.session.elements["observed"]={"pid":42,"observed_at":time.monotonic()}
        with patch.object(native.accessibility,"worker_request",return_value={"requested":"invoke"}) as worker:
            self.session.handle({**self.payload,"action":"element","ref":"observed","operation":"invoke","action_name":"click","pid":99})
        self.assertEqual(worker.call_args.args[0]["pid"],42)
        self.assertFalse(self.session.elements)
        with self.assertRaisesRegex(ValueError,"stale"):
            self.session.handle({**self.payload,"action":"element","ref":"observed","operation":"invoke"})

    def test_old_accessibility_reference_is_rejected_before_worker(self):
        self.session.elements["old"]={"pid":42,"observed_at":time.monotonic()-61}
        with patch.object(native.accessibility,"worker_request") as worker, self.assertRaisesRegex(ValueError,"stale"):
            self.session.handle({**self.payload,"action":"element","ref":"old","operation":"focus"})
        worker.assert_not_called()

    def test_capture_preserves_existing_artifacts_and_removes_failed_partial(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory,"screen.png")
            path.write_bytes(b"keep")
            with patch.object(native.subprocess,"run") as run, self.assertRaises(FileExistsError):
                self.session.handle({**self.payload,"action":"screenshot","output":str(path)})
            self.assertEqual(path.read_bytes(),b"keep")
            run.assert_not_called()
            path.unlink()
            with patch.object(native.subprocess,"run",side_effect=subprocess.TimeoutExpired("capture",12)), self.assertRaises(subprocess.TimeoutExpired):
                self.session.handle({**self.payload,"action":"screenshot","output":str(path)})
            self.assertFalse(path.exists())

    def test_capture_is_private_and_passes_only_portal_and_output_descriptors(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory,"screen.png")
            def capture(argv,**kwargs):
                fd=int(argv[-1])
                self.assertEqual(kwargs["pass_fds"],(42,fd))
                self.assertEqual(os.fstat(fd).st_mode & 0o777,0o600)
                os.write(fd,b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + struct.pack(">II",1280,720))
                return subprocess.CompletedProcess(argv,0,json.dumps({"geometry":[1280,720]}),"")
            with patch.object(native.subprocess,"run",side_effect=capture):
                result=self.session.handle({**self.payload,"action":"screenshot","output":str(path)})
            self.assertEqual(result["geometry"],[1280,720])
            self.assertTrue(path.read_bytes().startswith(b"\x89PNG"))

    def test_invalid_capture_artifact_is_removed_without_updating_observation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "screen.png")
            with patch.object(native.subprocess, "run", return_value=subprocess.CompletedProcess([],0,json.dumps({"geometry":[1280,720]}),"")), self.assertRaisesRegex(RuntimeError,"PNG geometry"):
                self.session.handle({**self.payload,"action":"screenshot","output":str(path)})
            self.assertFalse(path.exists())
            self.assertEqual(self.session.geometry,[2560,1440])

    def test_window_capture_never_falls_back_to_whole_monitor(self):
        with self.assertRaisesRegex(ValueError,"window capture is unavailable"):
            self.session.handle({**self.payload,"action":"screenshot","window":"other","output":"/tmp/no.png"})
        self.portal.notify.assert_not_called()

    def test_pending_consent_does_not_allow_launch_or_input(self):
        self.session.state="awaiting-consent"
        with self.assertRaisesRegex(RuntimeError,"permission dialog"):
            self.session.handle({**self.payload,"action":"input","kind":"text","text":"hello"})
        self.portal.notify.assert_not_called()

    def test_timed_out_queued_request_cannot_deliver_late_input(self):
        with self.assertRaisesRegex(RuntimeError,"request expired"):
            self.session.handle({**self.payload,"deadline":time.monotonic()-1,"action":"input","kind":"text","text":"late"})
        self.portal.notify.assert_not_called()

    def test_default_lifetime_is_unlimited_and_renewal_requires_current_permission(self):
        self.assertEqual(self.session.session_seconds, 0)
        self.assertIsNone(self.session.snapshot_status()["expires_in"])
        result = self.session.handle({**self.payload, "action": "renew", "seconds": 28800})
        self.assertGreater(result["expires_in"], 28790)
        result = self.session.handle({**self.payload, "action": "renew"})
        self.assertIsNone(result["expires_in"])
        for seconds in (-1, 59, 28801, True, "900"):
            with self.subTest(seconds=seconds), self.assertRaises(ValueError):
                self.session.handle({**self.payload, "action": "renew", "seconds": seconds})
        with self.assertRaisesRegex(ValueError, "changed"):
            self.session.handle({**self.payload, "action": "renew", "generation": "old", "seconds": 900})
        control_state.change("human-override", human_approved=True)
        deadline = self.session.until
        with self.assertRaisesRegex(RuntimeError, "human-override"):
            self.session.handle({**self.payload, "action": "renew", "seconds": 900})
        self.assertEqual(self.session.until, deadline)
        self.session.until = time.monotonic() - 1
        with self.assertRaisesRegex(RuntimeError, "not ready"):
            self.session.handle({"action": "renew", "generation": self.session.generation, "seconds": 900})

    def test_override_expiry_enables_fresh_input_without_another_control_request(self):
        clock = Mock(time=Mock(return_value=1000))
        with patch.object(control_state, "time", clock):
            override = control_state.change("human-override", human_approved=True)
            self.assertEqual(override["override_until"], 1900)
            clock.time.return_value = 1900
            current = self.session.handle({"action": "status"})
            self.assertEqual(current["agent_control"], "enabled")
            self.assertFalse(current["paused"])
            self.assertIsNone(current["override_remaining"])
            with self.assertRaisesRegex(ValueError, "control changed"):
                self.session.handle({**self.payload, "action": "input", "kind": "text", "text": "a"})
            # Model a fresh screenshot after expiry invalidates earlier captures.
            self.session.captured = time.monotonic()
            self.session.handle({**self.payload, "action": "input", "kind": "text", "text": "a",
                                 "control_revision": current["control_revision"]})
            self.assertEqual(control_state.status()["control_revision"], current["control_revision"])
        self.assertEqual(self.portal.notify.call_args_list,
                         [call("NotifyKeyboardKeysym", "iu", ord("a"), 1),
                          call("NotifyKeyboardKeysym", "iu", ord("a"), 0)])


class NativeHandoffTests(PrivateHomeTestCase):
    def test_permission_and_backend_availability_are_described_separately(self):
        cases = [
            ({"state": "awaiting-consent", "detail": "Approve KDE"}, "Waiting for KDE response: Approve KDE"),
            ({"state": "awaiting-consent", "detail": "Approve KDE", "consent_expires_in": 45}, "Waiting for KDE response (45 seconds remaining): Approve KDE"),
            ({"state": "initializing", "portal_stage": "CreateSession.request"}, "Initializing native control: CreateSession.request"),
            ({"state": "failed", "detail": "Permission denied"}, "Native desktop control failed: Permission denied"),
            ({"state": "stopped"}, "Automation stopped; KDE and applications are preserved"),
            ({"state": "stopped", "last_failure": {"detail": "Portal Start response timed out"}},
             "Automation stopped after a failure\nPortal Start response timed out"),
            ({"stopped": True}, "Automation stopped; KDE and applications are preserved"),
            ({"state": "running", "expires_in": 0}, "Automation expired; start and inspect KDE permission status"),
            ({"state": "running", "expires_in": None}, "Native desktop backend running"),
            ({"state": "running", "expires_in": 30}, "Native desktop backend running"),
            ({}, "Native desktop control unavailable: Inspect desktop status"),
        ]
        for status, expected in cases:
            with self.subTest(status=status):
                self.assertEqual(native_handoff.describe({**status, "agent_control": "enabled"}),
                                 "Agents enabled\n" + expected)
        for permission, label in (({"agent_control": "enabled", "paused": True}, "Agents enabled"),
                                  ({"agent_control": "disabled", "paused": False}, "Agents disabled"),
                                  ({"agent_control": "human-override", "override_remaining": 900}, "Human override — 15 min remaining"),
                                  ({"agent_control": "human-override", "override_remaining": None}, "Human override — until you enable agents")):
            with self.subTest(permission=permission):
                self.assertEqual(native_handoff.describe({"state": "running", "expires_in": None, **permission}),
                                 label + "\nNative desktop backend running")
        error = native_handoff.describe({"error": "Socket closed"})
        self.assertIn("Native desktop control unavailable: Socket closed", error)
        self.assertNotIn("Agents enabled", error)

    def test_human_requests_wait_for_poll_instead_of_being_discarded(self):
        for selection, seconds in (("900", 900), ("indefinite", None)):
            with self.subTest(selection=selection):
                gtk, glib = Mock(), Mock()
                labels, buttons, workers, responses = {}, {}, [], []
                gtk.Label.side_effect = lambda **kwargs: labels.setdefault(kwargs.get("label", ""), Mock())
                gtk.Button.side_effect = lambda **kwargs: buttons.setdefault(kwargs["label"], Mock())
                glib.idle_add.side_effect = lambda callback, result: responses.append((callback, result))

                def thread(*, target, daemon):
                    return Mock(start=lambda: workers.append(target))

                def query():
                    permission = control_state.status()
                    if seconds is None and permission["agent_control"] == "human-override":
                        raise ConnectionResetError("Backend status unavailable")
                    return {"state": "stopped" if seconds is None else "running", **permission}

                def interact():
                    duration = gtk.ComboBoxText.return_value
                    duration.set_active_id.assert_called_once_with("900")
                    duration.get_active_id.return_value = selection
                    # The initial poll stays in flight while all human actions queue.
                    for title in ("Take control", "Enable agents", "Disable agents", "Stop backend"):
                        button = buttons[title]
                        button.connect.call_args.args[1](button)
                    self.assertEqual(len(workers), 1)
                    glib.timeout_add_seconds.call_args.args[1]()
                    for index in range(5):
                        workers.pop(0)()
                        callback, result = responses.pop(0)
                        if index == 1:
                            self.assertEqual(result["agent_control"], "human-override")
                            self.assertEqual("error" in result, seconds is None)
                        callback(result)
                    self.assertFalse(workers)
                    self.assertFalse(responses)
                    self.assertEqual(labels["Checking agent permission…"].set_text.call_args.args, ("Agents disabled",))
                    self.assertEqual(labels["Checking backend…"].set_text.call_args.args,
                                     ("Automation stopped; KDE and applications are preserved",))

                gtk.main.side_effect = interact
                with patch.dict(sys.modules, {"gi": Mock(), "gi.repository": SimpleNamespace(Gtk=gtk, GLib=glib)}), \
                        patch.object(native_handoff.threading, "Thread", side_effect=thread), \
                        patch.object(native, "status", side_effect=query) as status, \
                        patch.object(control_state, "change", wraps=control_state.change) as change, \
                        patch.object(native, "request", return_value={"stopped": True}) as request:
                    self.assertEqual(native_handoff.main(), 0)
                self.assertEqual(status.call_count, 4)
                self.assertEqual(change.call_args_list, [
                    call("human-override", seconds=seconds, human_approved=True),
                    call("enabled", seconds=seconds, human_approved=True),
                    call("disabled", seconds=seconds, human_approved=True)])
                request.assert_called_once_with({"action": "stop"})


class NativeCliTests(PrivateHomeTestCase):
    def test_control_cli_routes_approved_states_and_override_durations_to_debian(self):
        parser = argparse.ArgumentParser()
        desktop_cli.add_desktop_subparser(parser.add_subparsers())
        for mode, duration, seconds in (("enabled", [], 900), ("disabled", [], 900),
                                        ("human-override", [], 900),
                                        ("human-override", ["--seconds", "60"], 60),
                                        ("human-override", ["--indefinite"], None)):
            with self.subTest(mode=mode, seconds=seconds), \
                    patch.object(desktop_cli.runtime, "set_control", return_value={"state": "stopped", "agent_control": mode}) as change, \
                    patch.object(desktop_cli.runtime, "start") as start, redirect_stdout(StringIO()):
                args = parser.parse_args(["desktop", "control", mode, "--human-approved", *duration])
                self.assertEqual(desktop_cli.run_desktop_command(args), 0)
                change.assert_called_once_with(mode, seconds=seconds, human_approved=True)
                start.assert_not_called()

    def test_native_control_cli_cannot_change_permission_even_with_claimed_approval(self):
        parser = argparse.ArgumentParser()
        desktop_cli.add_desktop_subparser(parser.add_subparsers())
        before = control_state.change("disabled", human_approved=True)
        for mode in control_state.MODES:
            for approval in ([], ["--human-approved"]):
                with self.subTest(mode=mode, approval=approval), patch.object(native, "request") as request, \
                        patch.object(native, "start") as start, redirect_stdout(output := StringIO()):
                    duration = ["--indefinite"] if mode == "human-override" else []
                    args = parser.parse_args(["desktop", "--native", "control", mode, *approval, *duration])
                    self.assertEqual(desktop_cli.run_desktop_command(args), 1)
                    self.assertIn("--native handoff", json.loads(output.getvalue())["error"])
                    self.assertEqual(control_state.status(), before)
                    request.assert_not_called()
                    start.assert_not_called()

    def test_debian_control_cli_requires_approval(self):
        parser = argparse.ArgumentParser()
        desktop_cli.add_desktop_subparser(parser.add_subparsers())
        before = control_state.change("disabled", human_approved=True)
        with patch.object(desktop_cli.runtime, "configuration"), redirect_stdout(output := StringIO()):
            args = parser.parse_args(["desktop", "control", "enabled"])
            self.assertEqual(desktop_cli.run_desktop_command(args), 1)
            self.assertIn("explicit human approval", json.loads(output.getvalue())["error"])
            self.assertEqual(control_state.status(), before)

    def test_control_cli_rejects_legacy_states_and_invalid_duration_combinations(self):
        parser = argparse.ArgumentParser()
        desktop_cli.add_desktop_subparser(parser.add_subparsers())
        for mode in ("pause", "resume", "acquire", "release"):
            with self.subTest(mode=mode), patch("sys.stderr", new_callable=StringIO), self.assertRaises(SystemExit):
                parser.parse_args(["desktop", "control", mode])
        for mode, duration in (("enabled", ["--indefinite"]), ("disabled", ["--seconds", "60"])):
            with self.subTest(mode=mode), patch.object(desktop_cli.runtime, "set_control") as change, redirect_stdout(StringIO()):
                args = parser.parse_args(["desktop", "control", mode, "--human-approved", *duration])
                self.assertEqual(desktop_cli.run_desktop_command(args), 2)
                change.assert_not_called()

    def test_default_start_and_renewal_use_unlimited_native_lifetime(self):
        parser = argparse.ArgumentParser()
        desktop_cli.add_desktop_subparser(parser.add_subparsers())
        with patch.object(native, "start", return_value={"state": "running"}) as start, redirect_stdout(StringIO()):
            self.assertEqual(desktop_cli.run_desktop_command(parser.parse_args(["desktop", "--native", "start"])), 0)
        start.assert_called_once_with(remember=False, session_seconds=0)
        with patch.object(native, "status", return_value={"control_revision": "r"}), \
                patch.object(native, "request", return_value={"state": "running"}) as request, redirect_stdout(StringIO()):
            args = parser.parse_args(["desktop", "--native", "renew", "--generation", "g"])
            self.assertEqual(desktop_cli.run_desktop_command(args), 0)
        request.assert_called_once_with({"action": "renew", "generation": "g", "control_revision": "r", "seconds": 0})

    def test_persistent_start_and_renewal_arguments_reach_only_native_backend(self):
        parser = argparse.ArgumentParser()
        desktop_cli.add_desktop_subparser(parser.add_subparsers())
        args = parser.parse_args(["desktop", "--native", "start", "--remember", "--session-seconds", "28800"])
        with patch.object(native, "start", return_value={"state": "initializing"}) as start, redirect_stdout(StringIO()):
            self.assertEqual(desktop_cli.run_desktop_command(args), 0)
        start.assert_called_once_with(remember=True, session_seconds=28800)
        args = parser.parse_args(["desktop", "--native", "renew", "--generation", "current", "--seconds", "3600"])
        with patch.object(native, "status", return_value={"control_revision": "r"}), patch.object(native, "request", return_value={"state": "running"}) as request, redirect_stdout(StringIO()):
            self.assertEqual(desktop_cli.run_desktop_command(args), 0)
        request.assert_called_once_with({"action": "renew", "generation": "current", "seconds": 3600, "control_revision": "r"})
        args = parser.parse_args(["desktop", "start", "--remember"])
        with patch.object(desktop_cli.runtime, "start") as xrdp, redirect_stdout(StringIO()):
            self.assertEqual(desktop_cli.run_desktop_command(args), 2)
        xrdp.assert_not_called()

    def test_native_start_and_status_report_failed_consent_without_claiming_success(self):
        parser = argparse.ArgumentParser()
        desktop_cli.add_desktop_subparser(parser.add_subparsers())
        for command in ("start", "status"):
            args = parser.parse_args(["desktop", "--native", command])
            for state, expected in (("awaiting-consent", 0), ("running", 0), ("failed", 1)):
                with self.subTest(command=command, state=state), \
                        patch.object(native, command, return_value={"state": state, "detail": "portal result"}), \
                        patch.object(desktop_cli.runtime, command) as xrdp, redirect_stdout(StringIO()) as output:
                    self.assertEqual(desktop_cli.run_desktop_command(args), expected)
                    self.assertEqual(json.loads(output.getvalue())["detail"], "portal result")
                    xrdp.assert_not_called()

    def test_default_start_keeps_debian_backend_when_cachyos_is_detected(self):
        parser = argparse.ArgumentParser()
        desktop_cli.add_desktop_subparser(parser.add_subparsers())
        args = parser.parse_args(["desktop", "start"])
        with patch("lib.cachyos.is_cachyos", return_value=True), \
                patch.object(native, "start") as portal, \
                patch.object(desktop_cli.runtime, "start", return_value={"state": "running"}) as xrdp, \
                redirect_stdout(StringIO()):
            self.assertEqual(desktop_cli.run_desktop_command(args), 0)
        xrdp.assert_called_once_with()
        portal.assert_not_called()

    def test_stopped_helper_with_retained_failure_is_reported_as_error(self):
        parser = argparse.ArgumentParser()
        desktop_cli.add_desktop_subparser(parser.add_subparsers())
        args = parser.parse_args(["desktop", "--native", "status"])
        with patch.object(native, "status", return_value={"state": "stopped", "last_failure": {"detail": "Bus unavailable"}}), redirect_stdout(StringIO()):
            self.assertEqual(desktop_cli.run_desktop_command(args), 1)

    def test_session_check_rejects_foreign_socket_ssh_and_non_kde(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(native,"runtime_directory",return_value=Path(directory,"native")), patch.object(native.os,"getuid",return_value=1000), patch.object(native.os,"geteuid",return_value=1000), patch("lib.cachyos.is_cachyos",return_value=True), patch("lib.cachyos_doctor._owned_socket",return_value=True) as owned, patch.dict(os.environ,{"XDG_SESSION_TYPE":"wayland","XDG_CURRENT_DESKTOP":"KDE","WAYLAND_DISPLAY":"wayland-0"},clear=True):
            self.assertEqual(native.check_session(),"wayland-0")
            owned.return_value=False
            with self.assertRaisesRegex(RuntimeError,"session bus"):
                native.check_session()
            owned.return_value=True
            with patch.dict(os.environ,{"SSH_CONNECTION":"remote"}), self.assertRaisesRegex(RuntimeError,"locally"):
                native.check_session()
            with patch.dict(os.environ,{"XDG_CURRENT_DESKTOP":"GNOME"}), self.assertRaisesRegex(RuntimeError,"KDE"):
                native.check_session()

    def test_native_status_does_not_touch_the_xrdp_backend_or_start_portal(self):
        parser=argparse.ArgumentParser()
        desktop_cli.add_desktop_subparser(parser.add_subparsers())
        args=parser.parse_args(["desktop","--native","status"])
        with patch.object(native,"status",return_value={"state":"stopped"}), patch.object(native,"start") as start, patch.object(desktop_cli.runtime,"status") as xrdp, redirect_stdout(StringIO()):
            self.assertEqual(desktop_cli.run_desktop_command(args),0)
        start.assert_not_called()
        xrdp.assert_not_called()

    def test_native_status_on_managed_debian_host_names_debian_route_and_exits_nonzero(self):
        parser = argparse.ArgumentParser()
        desktop_cli.add_desktop_subparser(parser.add_subparsers())
        args = parser.parse_args(["desktop", "--native", "status"])
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(native, "runtime_directory", return_value=Path(directory)), \
                patch.object(native, "request", side_effect=FileNotFoundError), \
                patch.object(native, "_is_managed_debian_host", return_value=True), \
                redirect_stdout(out := StringIO()):
            code = desktop_cli.run_desktop_command(args)
        result = json.loads(out.getvalue())
        self.assertEqual(code, 1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["issue"], "wrong_desktop_backend")
        self.assertEqual(result["state"], "unavailable")
        self.assertEqual(result["recommended_command"], "basaltw desktop status")
        self.assertIn("basaltw desktop status", result["detail"])
        self.assertNotIn("Run desktop start", result["detail"])

    def test_paced_input_uses_the_selected_backend_and_is_revocable(self):
        backend=Mock()
        backend.request.side_effect=[{},RuntimeError("human-override")]
        with patch.object(client.time,"sleep"):
            result=client.send_action({"action":"input","generation":"g","control_revision":"r","geometry":[1280,720],"kind":"text","text":"abc","delay_ms":10},backend=backend)
        self.assertEqual(result["submitted_characters"],1)
        self.assertIn("human-override",result["error"])
        self.assertEqual(backend.request.call_count,2)


class BackendControlTests(PrivateHomeTestCase):
    def test_stopped_debian_backend_changes_persistent_permission_without_starting(self):
        backend = desktop_cli.runtime
        for error in (FileNotFoundError, ConnectionRefusedError):
            with self.subTest(error=error.__name__), patch.object(backend, "configuration"), \
                    patch.object(backend, "request", side_effect=error) as request, \
                    patch.object(backend, "start") as start:
                result = backend.set_control("human-override", seconds=None, human_approved=True)
                self.assertEqual(result["state"], "stopped")
                self.assertEqual(result["agent_control"], "human-override")
                self.assertIsNone(result["override_until"])
                self.assertEqual(result["control_revision"], control_state.status()["control_revision"])
                request.assert_called_once_with({"action": "status"})
                start.assert_not_called()

    def test_lost_control_reply_does_not_replay_or_replace_persistent_choice(self):
        backend = desktop_cli.runtime
        with patch.object(backend, "configuration"), \
                patch.object(backend, "request", side_effect=ConnectionResetError("reply lost")) as request:
            result = backend.set_control("disabled", human_approved=True)
            self.assertEqual(result["state"], "unknown")
            self.assertEqual(result["agent_control"], "disabled")
            self.assertEqual(result["control_revision"], control_state.status()["control_revision"])
            request.assert_called_once()


class PortalContractTests(unittest.TestCase):
    def setUp(self):
        self.portal = Portal.__new__(Portal)
        self.portal.bus = Mock()
        self.portal.bus.get_unique_name.return_value = ":1.42"
        self.portal.Gio = Mock()
        self.portal.GLib = Mock()
        self.portal.pending = set()
        self.portal.waiters = set()
        self.portal.cancelled = threading.Event()
        self.portal.close_lock = threading.RLock()
        self.portal.restore_token = None
        self.portal.progress = Mock()
        self.portal.closed = Mock()
        self.portal.session = None
        self.portal.fd = None

    def test_response_subscribes_before_call_and_rejects_denial(self):
        def call(*args, **kwargs):
            subscription = self.portal.bus.signal_subscribe.call_args
            path = subscription.args[3]
            callback = subscription.args[-1]
            callback(None,None,None,None,None,Mock(unpack=lambda:(2,{})))
            return Mock(unpack=lambda:(path,))
        with patch.object(self.portal,"call",side_effect=call), self.assertRaisesRegex(PortalRequestError,"denied") as error:
            self.portal.response(REMOTE,"Start","(osa{sv})",("session",""),{})
        self.assertEqual((error.exception.outcome, error.exception.response_code), ("portal-rejected", 2))
        self.portal.bus.signal_unsubscribe.assert_called_once()
        self.assertFalse(self.portal.pending)

    def test_explicit_cancellation_survives_a_concurrent_session_close(self):
        def call(*args, **kwargs):
            subscription = self.portal.bus.signal_subscribe.call_args
            path = subscription.args[3]
            receive = subscription.args[-1]
            receive(None, None, None, None, None, Mock(unpack=lambda: (1, {})))
            self.portal.disconnected()
            return Mock(unpack=lambda: (path,))

        with patch.object(self.portal, "call", side_effect=call), self.assertRaisesRegex(PortalRequestError, "cancelled") as error:
            self.portal.response(REMOTE, "Start", "(osa{sv})", ("session", ""), {})
        self.assertEqual((error.exception.outcome, error.exception.response_code), ("cancelled", 1))

    def test_missing_response_is_closed_on_timeout(self):
        event = Mock()
        event.wait.return_value = False
        def call(*args, **kwargs):
            path = self.portal.bus.signal_subscribe.call_args.args[3]
            return Mock(unpack=lambda:(path,))
        with patch.object(self.portal,"call",side_effect=call) as calls, patch("desktop.portal.threading.Event",return_value=event), self.assertRaisesRegex(PortalRequestError,"timed out") as error:
            self.portal.response(REMOTE,"Start","(osa{sv})",("session",""),{})
        self.assertEqual((error.exception.outcome, error.exception.response_code), ("timed-out", None))
        self.assertEqual(calls.call_count, 2)  # One Start and its cleanup, without another request for consent.
        self.assertEqual(calls.call_args.args[:2],("org.freedesktop.portal.Request","Close"))
        self.assertFalse(self.portal.pending)

    def test_initialization_error_never_claims_pending_consent(self):
        with patch.object(self.portal, "call", side_effect=RuntimeError("Bus unavailable")), self.assertRaisesRegex(RuntimeError, "Bus unavailable"):
            self.portal.response(REMOTE, "Start", "(osa{sv})", ("session", ""), {})
        self.portal.progress.assert_called_once_with("Start.request", False)

    def test_bus_loss_wakes_pending_portal_response(self):
        def call(*args, **kwargs):
            path = self.portal.bus.signal_subscribe.call_args.args[3]
            self.portal.disconnected()
            return Mock(unpack=lambda: (path,))
        with patch.object(self.portal, "call", side_effect=call), self.assertRaisesRegex(RuntimeError, "closed while waiting"):
            self.portal.response(REMOTE, "Start", "(osa{sv})", ("session", ""), {})
        self.assertFalse(self.portal.waiters)

    def test_incomplete_device_consent_never_opens_pipewire(self):
        with patch.object(self.portal,"response",side_effect=[{"session_handle":"session"},{},{},{"devices":1,"streams":[(17,{"size":[1280,720]})]}]) as response, self.assertRaisesRegex(RuntimeError,"keyboard and pointer"):
            self.portal.start()
        self.portal.bus.call_with_unix_fd_list_sync.assert_not_called()
        self.assertEqual(response.call_args_list[2].args[:2],(SCREENCAST,"SelectSources"))

    def test_portal_owner_loss_revokes_control(self):
        self.portal.owner_changed(None,None,None,None,None,Mock(unpack=lambda:("portal",":1.42","")))
        self.portal.closed.assert_called_once()

    def test_restore_options_are_remote_desktop_only_and_returned_token_is_saved(self):
        self.portal.GLib.Variant.side_effect = lambda signature, values: (signature, values)
        self.portal.bus.call_with_unix_fd_list_sync.return_value = (Mock(unpack=lambda: (0,)), Mock(get=lambda _: 42))
        save = Mock()
        with patch.object(self.portal, "call", return_value=Mock(unpack=lambda: (2,))), \
                patch.object(self.portal, "response", side_effect=[{"session_handle": "session"}, {}, {},
                    {"devices": 3, "streams": [(17, {"size": [1280, 720]})], "restore_token": "new-token"}]) as response:
            self.assertEqual(self.portal.start(remember=True, restore_token="old-token", save_token=save), (17, [1280, 720]))
        devices = response.call_args_list[1].args[-1]
        self.assertEqual(devices["persist_mode"], ("u", 2))
        self.assertEqual(devices["restore_token"], ("s", "old-token"))
        sources = response.call_args_list[2].args[-1]
        self.assertNotIn("persist_mode", sources)
        self.assertNotIn("restore_token", sources)
        save.assert_called_once_with("new-token")

    def test_unsupported_persistence_fails_before_requesting_consent(self):
        with patch.object(self.portal, "call", return_value=Mock(unpack=lambda: (1,))), \
                patch.object(self.portal, "response") as response, self.assertRaisesRegex(RuntimeError, "does not support"):
            self.portal.start(remember=True)
        response.assert_not_called()

    def test_rejected_grant_keeps_replacement_token_for_offline_revocation_retry(self):
        cases = [
            {"devices": 1, "streams": [(17, {"size": [1280, 720]})]},
            {"devices": 3, "streams": [(17, {"size": [0, 720]})]},
        ]
        for fields in cases:
            with self.subTest(fields=fields), tempfile.TemporaryDirectory() as directory, \
                    patch.object(native_grants.Path, "home", return_value=Path(directory)):
                native_grants.enable()
                native_grants.save_token("old-token")
                native_grants.consume()
                runtime = Path(directory, "runtime")
                runtime.mkdir(mode=0o700)
                with patch.object(self.portal, "call", return_value=Mock(unpack=lambda: (2,))), \
                        patch.object(self.portal, "response", side_effect=[{"session_handle": "session"}, {}, {},
                            {**fields, "restore_token": "replacement-token"}]), \
                        patch.object(self.portal, "revoke_token", side_effect=RuntimeError("Store unavailable")), \
                        self.assertRaisesRegex(RuntimeError, "Store unavailable"):
                    self.portal.start(remember=True, restore_token="old-token", save_token=native_grants.save_token,
                                      discard_token=native_grants.discard_token)
                self.assertEqual(native_grants.load()["token"], "replacement-token")
                self.portal.bus.call_with_unix_fd_list_sync.assert_not_called()
                retry = Mock()
                with patch.object(native, "runtime_directory", return_value=runtime), \
                        patch.object(native, "request", side_effect=FileNotFoundError), \
                        patch("desktop.portal.Portal", return_value=retry):
                    native.revoke()
                retry.revoke_token.assert_called_once_with("replacement-token")
                self.assertIsNone(native_grants.load())

    def test_incomplete_grant_discards_the_replacement_after_portal_revocation(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(native_grants.Path, "home", return_value=Path(directory)):
            native_grants.enable()
            session = native.NativeSession(self.portal, remember=True)
            session.restore_attempted = True
            with patch.object(self.portal, "call", return_value=Mock(unpack=lambda: (2,))), \
                    patch.object(self.portal, "response", side_effect=[{"session_handle": "session"}, {}, {},
                        {"devices": 1, "streams": [], "restore_token": "replacement-token"}]), \
                    patch.object(self.portal, "revoke_token") as revoke, \
                    self.assertRaises(PortalRequestError) as error:
                self.portal.start(remember=True, restore_token="old-token", save_token=session.save_restore_token,
                                  discard_token=session.discard_restore_token)
            self.assertEqual(error.exception.outcome, "incomplete-grant")
            revoke.assert_called_once_with("replacement-token")
            result = session.snapshot_status()
            self.assertFalse(result["grant_saved"])
            self.assertEqual(result["consent"]["token_disposition"], "revoked")
            self.assertEqual(native_grants.metadata(), {"remember_requested": True, "grant_saved": False, "paused": False})

    def test_revocation_targets_only_its_grant_and_retains_state_on_store_errors(self):
        class StoreError(Exception):
            pass
        self.portal.GLib.Error = StoreError
        self.portal.GLib.Variant.side_effect = lambda signature, values: (signature, values)
        self.portal.revoke_token("private-token")
        self.assertEqual(self.portal.bus.call_sync.call_args.args[3:5], ("Delete", ("(ss)", ("remote-desktop", "private-token"))))
        self.portal.bus.call_sync.side_effect = StoreError("private-token")
        self.portal.Gio.DBusError.get_remote_error.return_value = "org.freedesktop.portal.Error.NotFound"
        self.portal.revoke_token("private-token")
        self.portal.Gio.DBusError.get_remote_error.return_value = "org.freedesktop.DBus.Error.ServiceUnknown"
        with self.assertRaisesRegex(RuntimeError, "saved state retained") as error:
            self.portal.revoke_token("private-token")
        self.assertNotIn("private-token", str(error.exception))

    def test_close_releases_pipewire_descriptor_only_once(self):
        self.portal.fd = 42
        self.portal.session = "session"
        with patch("desktop.portal.os.close") as close, patch.object(self.portal, "call") as calls:
            self.portal.close()
            self.portal.close()
        close.assert_called_once_with(42)
        calls.assert_called_once_with("org.freedesktop.portal.Session", "Close", "()", (), path="session")


class NativeGrantTests(PrivateHomeTestCase):
    def test_tokens_are_private_consumed_once_rotated_and_omitted_from_metadata(self):
        native_grants.enable()
        native_grants.save_token("first-token")
        folder = native_grants.directory()
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual((folder / "grant.json").stat().st_mode & 0o777, 0o600)
        self.assertNotIn("first-token", json.dumps(native_grants.metadata()))
        self.assertEqual(native_grants.consume(), "first-token")
        self.assertFalse(native_grants.metadata()["grant_saved"])
        self.assertEqual(native_grants.load()["consumed"], "first-token")
        native_grants.save_token("next-token")
        self.assertEqual(native_grants.consume(), "next-token")
        self.assertIsNone(native_grants.consume())

    def test_indefinite_override_survives_restart_and_cannot_be_changed_by_renewal(self):
        native_grants.enable()
        native_grants.save_token("token")
        session = native.NativeSession(Mock(), remember=True)
        control_state.change("human-override", seconds=None, human_approved=True)
        current = control_state.status()
        session.close()
        restored = native.NativeSession(Mock(), remember=True)
        restored.state = "running"
        self.assertEqual(restored.snapshot_status()["agent_control"], "human-override")
        self.assertIsNone(restored.snapshot_status()["override_until"])
        with self.assertRaisesRegex(RuntimeError, "human-override"):
            restored.handle({"action": "renew", "generation": restored.generation,
                             "control_revision": current["control_revision"]})
        self.assertEqual(control_state.status(), current)
        control_state.change("enabled", human_approved=True)
        self.assertFalse(control_state.status()["paused"])

    def test_stop_retains_grant_but_revoke_deletes_portal_permission_and_saved_token(self):
        native_grants.enable()
        native_grants.save_token("saved-token")
        portal = Mock(restore_token="saved-token")
        session = native.NativeSession(portal, remember=True)
        session.close()
        self.assertTrue(native_grants.metadata()["grant_saved"])
        result = session.handle({"action": "revoke"})
        self.assertTrue(result["stopped"])
        self.assertFalse(result["grant_saved"])
        portal.revoke_token.assert_called_once_with("saved-token")
        self.assertIsNone(native_grants.load())
        with self.assertRaisesRegex(RuntimeError, "revoked"):
            native_grants.save_token("late-token")

    def test_failed_revocation_keeps_token_for_offline_retry(self):
        native_grants.enable()
        native_grants.save_token("saved-token")
        portal = Mock(restore_token="saved-token")
        portal.revoke_token.side_effect = RuntimeError("Portal store unavailable")
        session = native.NativeSession(portal, remember=True)
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            session.handle({"action": "revoke"})
        self.assertTrue(session.stopping.is_set())
        self.assertTrue(native_grants.metadata()["grant_saved"])
        portal.revoke_token.side_effect = None
        runtime = self.home / "runtime"
        runtime.mkdir(mode=0o700)
        with patch.object(native, "runtime_directory", return_value=runtime), \
                patch.object(native, "request", side_effect=FileNotFoundError), \
                patch("desktop.portal.Portal", return_value=portal):
            self.assertFalse(native.revoke()["grant_saved"])
        self.assertIsNone(native_grants.load())

    def test_consumed_token_remains_revocable_after_interrupted_restore(self):
        native_grants.enable()
        native_grants.save_token("consumed-token")
        native_grants.consume()
        portal = Mock(restore_token=None)
        session = native.NativeSession(portal, remember=True)
        session.handle({"action": "revoke"})
        portal.revoke_token.assert_any_call("consumed-token")
        self.assertIsNone(native_grants.load())

    def test_revocation_reloads_replacement_saved_while_initialization_stops(self):
        native_grants.enable()
        native_grants.save_token("old-token")
        native_grants.consume()
        portal = Mock(restore_token="old-token")
        session = native.NativeSession(portal, remember=True)
        session.initialization_done.clear()
        def finish():
            portal.restore_token = "replacement-token"
            session.save_restore_token("replacement-token")
            session.initialization_done.set()
        initializer = threading.Thread(target=finish)
        portal.close.side_effect = initializer.start
        portal.revoke_token.side_effect = RuntimeError("Store unavailable")
        try:
            with self.assertRaisesRegex(RuntimeError, "Store unavailable"):
                session.handle({"action": "revoke"})
        finally:
            initializer.join(1)
        self.assertFalse(initializer.is_alive())
        self.assertEqual(native_grants.load()["token"], "replacement-token")
        portal.revoke_token.assert_called_once_with("replacement-token")
        portal.close.side_effect = None
        portal.revoke_token.side_effect = None
        session.handle({"action": "revoke"})
        self.assertIsNone(native_grants.load())

    def test_unfinished_initialization_retains_grant_and_requires_revocation_retry(self):
        native_grants.enable()
        native_grants.save_token("saved-token")
        portal = Mock(restore_token="saved-token")
        session = native.NativeSession(portal, remember=True)
        with patch.object(session.initialization_done, "wait", return_value=False) as wait, \
                self.assertRaisesRegex(RuntimeError, "still stopping"):
            session.handle({"action": "revoke"})
        wait.assert_called_once_with(4)
        portal.revoke_token.assert_not_called()
        self.assertEqual(native_grants.load()["token"], "saved-token")

    def test_offline_revocation_waits_for_stopping_helper_before_forgetting_grant(self):
        native_grants.enable()
        native_grants.save_token("saved-token")
        runtime = self.home / "runtime"
        runtime.mkdir(mode=0o700)
        with (runtime / "session.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(native, "runtime_directory", return_value=runtime), \
                    patch.object(native, "request", side_effect=ConnectionRefusedError), \
                    patch("desktop.portal.Portal") as portal, \
                    self.assertRaisesRegex(RuntimeError, "still stopping"):
                native.revoke()
            portal.assert_not_called()
        self.assertEqual(native_grants.load()["token"], "saved-token")

    def test_plain_start_keeps_remembered_pause_after_interrupted_restoration(self):
        native_grants.enable()
        native_grants.save_token("consumed-token")
        path = native_grants.directory() / "grant.json"
        path.write_text(json.dumps({**native_grants.load(), "paused": True}))
        native_grants.consume()
        runtime = self.home / "runtime"
        runtime.mkdir(mode=0o700)
        stopped = {"state": "stopped", **native_grants.metadata()}
        with patch.object(native, "runtime_directory", return_value=runtime), \
                patch.object(native, "check_session"), \
                patch.object(native, "status", side_effect=[stopped, stopped, {"state": "initializing"}]), \
                patch.object(native.subprocess, "Popen", return_value=Mock()) as launch:
            native.start()
        self.assertIn("--remember", launch.call_args.args[0])
        self.assertTrue(native_grants.metadata()["paused"])

    def test_unsafe_grants_and_invalid_tokens_are_rejected(self):
        native_grants.enable()
        folder = native_grants.directory()
        path = folder / "grant.json"
        for token in ("", "bad\ntoken", "x" * 4097, True):
            with self.subTest(token_type=type(token).__name__), self.assertRaises(ValueError):
                native_grants.save_token(token)
        path.chmod(0o644)
        with self.assertRaisesRegex(RuntimeError, "Unsafe"):
            native_grants.load()
        path.unlink()
        path.symlink_to(self.home / "other")
        with self.assertRaisesRegex(RuntimeError, "Unsafe"):
            native_grants.load()
        path.unlink()
        folder.chmod(0o755)
        with self.assertRaisesRegex(RuntimeError, "0700"):
            native_grants.enable()

    def test_failure_receipts_redact_the_private_restore_token(self):
        session = native.NativeSession(Mock(restore_token="private-token"))
        with redirect_stdout(output := StringIO()):
            session.fail(RuntimeError("Failed restoring private-token"))
        self.assertNotIn("private-token", output.getvalue())
        self.assertNotIn("private-token", json.dumps(session.snapshot_status()))


class NativeReceiptTests(PrivateHomeTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(native_grants, "metadata", return_value={"remember_requested": False, "grant_saved": False, "paused": False}))

    def test_status_reobserves_shutdown_disconnect_before_using_private_receipt(self):
        session = native.NativeSession(None, receipt=self.home / "status.json")
        session.close()
        for disconnected in (ConnectionResetError, BrokenPipeError):
            with self.subTest(disconnected=disconnected.__name__), \
                    patch.object(native, "runtime_directory", return_value=self.home), \
                    patch.object(native, "request", side_effect=[disconnected, FileNotFoundError]) as request, \
                    patch.object(native.time, "sleep"):
                result = native.status()
                self.assertEqual(result["state"], "stopped")
                self.assertEqual(result["generation"], session.generation)
                self.assertFalse(result["helper_running"])
                self.assertEqual(request.call_args_list, [call({"action": "status"})] * 2)

    def test_status_reobserves_live_generation_after_disconnect(self):
        current = {"state": "running", "generation": "replacement"}
        with patch.object(native, "request", side_effect=[ConnectionResetError, current]) as request, \
                patch.object(native.time, "sleep"), patch.object(native, "read_json_file") as receipt:
            self.assertEqual(native.status(), current)
        self.assertEqual(request.call_args_list, [call({"action": "status"})] * 2)
        receipt.assert_not_called()

    def test_persistent_status_disconnect_is_bounded_and_does_not_claim_stopped(self):
        with patch.object(native, "request", side_effect=ConnectionResetError) as request, \
                patch.object(native.time, "sleep") as sleep, \
                patch.object(native, "read_json_file") as receipt, \
                self.assertRaisesRegex(RuntimeError, "status connection closed"):
            native.status()
        self.assertEqual(request.call_args_list, [call({"action": "status"})] * 3)
        self.assertEqual(sleep.call_count, 2)
        receipt.assert_not_called()

    def test_status_does_not_retry_invalid_unsafe_or_timed_out_responses(self):
        for error in (ValueError("Invalid reply"), RuntimeError("Unsafe socket"), PermissionError(), TimeoutError()):
            with self.subTest(error=type(error).__name__), \
                    patch.object(native, "request", side_effect=error) as request, \
                    patch.object(native.time, "sleep") as sleep, self.assertRaises(type(error)):
                native.status()
            request.assert_called_once_with({"action": "status"})
            sleep.assert_not_called()

    def test_reobserved_shutdown_keeps_start_lock_guard_before_launch(self):
        with patch.object(native, "runtime_directory", return_value=self.home), \
                patch.object(native, "request", side_effect=[ConnectionResetError, FileNotFoundError, FileNotFoundError]), \
                patch.object(native.time, "sleep"), patch.object(native, "check_session"), \
                patch.object(control_state, "status", return_value={"agent_control": "enabled"}), \
                patch.object(native.fcntl, "flock", side_effect=[None, BlockingIOError]), \
                patch.object(native.subprocess, "Popen") as launch, \
                self.assertRaisesRegex(RuntimeError, "helper is still stopping"):
            native.start()
        launch.assert_not_called()

    def test_initializing_and_last_failure_remain_available_after_helper_exit(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(output := StringIO()):
            receipt = Path(directory, "status.json")
            session = native.NativeSession(None, receipt=receipt)
            self.assertEqual(session.state, "initializing")
            session.progress("CreateSession.request")
            session.fail(RuntimeError("Bus unavailable"))
            session.close()
            with patch.object(native, "runtime_directory", return_value=Path(directory)), \
                    patch.object(native, "request", side_effect=FileNotFoundError):
                result = native.status()
            self.assertEqual(result["state"], "stopped")
            self.assertFalse(result["helper_running"])
            self.assertIsNone(result["portal_stage"])
            self.assertEqual(result["last_portal_stage"], "CreateSession.request")
            self.assertEqual(result["last_failure"]["stage"], "CreateSession.request")
            self.assertEqual(result["last_failure"]["detail"], "Bus unavailable")
            self.assertIn("Bus unavailable", output.getvalue())
            self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)

    def test_exposed_or_linked_receipt_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "status.json")
            path.write_text("{}")
            path.chmod(0o644)
            with patch.object(native, "runtime_directory", return_value=Path(directory)), \
                    patch.object(native, "request", side_effect=FileNotFoundError):
                with self.assertRaisesRegex(RuntimeError, "Unsafe"):
                    native.status()
                path.unlink()
                path.symlink_to(Path(directory, "other"))
                with self.assertRaisesRegex(RuntimeError, "Unsafe"):
                    native.status()

    def test_pending_consent_reports_its_own_deadline_separately_from_session_expiry(self):
        with redirect_stdout(StringIO()), patch.object(native.time, "monotonic", return_value=100.0) as clock:
            session = native.NativeSession(None, session_seconds=60)
            self.assertIsNone(session.snapshot_status()["consent_expires_in"])
            session.progress("Start.response", True)
            self.assertEqual(session.snapshot_status()["consent_expires_in"], 120)
            self.assertEqual(session.snapshot_status()["expires_in"], 0)
            clock.return_value = 161.0
            self.assertEqual(session.snapshot_status()["consent_expires_in"], 59)
            clock.return_value = 221.0
            self.assertEqual(session.snapshot_status()["consent_expires_in"], 0)
            session.close()
            self.assertIsNone(session.snapshot_status()["consent_expires_in"])

    def test_stopped_helper_does_not_replay_an_old_consent_countdown(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(StringIO()):
            session = native.NativeSession(None, receipt=Path(directory, "status.json"))
            session.progress("Start.response", True)
            with patch.object(native, "runtime_directory", return_value=Path(directory)), \
                    patch.object(native, "request", side_effect=FileNotFoundError):
                result = native.status()
            self.assertEqual(result["state"], "stopped")
            self.assertEqual(result["last_state"], "awaiting-consent")
            self.assertIsNone(result["portal_stage"])
            self.assertEqual(result["last_portal_stage"], "Start.response")
            self.assertIsNone(result["consent_expires_in"])

    def test_legacy_ready_stage_is_historical_when_helper_is_stopped(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "status.json")
            path.write_text(json.dumps({"state": "stopped", "portal_stage": "ready"}))
            path.chmod(0o600)
            with patch.object(native, "runtime_directory", return_value=Path(directory)), \
                    patch.object(native, "request", side_effect=FileNotFoundError):
                result = native.status()
            self.assertIsNone(result["portal_stage"])
            self.assertEqual(result["last_portal_stage"], "ready")
            self.assertFalse(result["helper_running"])

    def test_start_reuses_active_helper_and_returns_a_new_failure_receipt(self):
        active = {"state": "running", "generation": "active"}
        with patch.object(native, "status", return_value=active), patch.object(native.subprocess, "Popen") as launch:
            self.assertEqual(native.start(), active)
        launch.assert_not_called()

        stopped = {"state": "stopped", "generation": "old"}
        failure = {"state": "stopped", "generation": "new", "last_failure": {"detail": "Bus unavailable"}}
        with tempfile.TemporaryDirectory() as directory, patch.object(native, "check_session"), \
                patch.object(native, "runtime_directory", return_value=Path(directory)), \
                patch.object(native, "status", side_effect=[stopped, stopped, stopped, failure]), \
                patch.object(native.subprocess, "Popen") as launch:
            launch.return_value.poll.return_value = 1
            self.assertEqual(native.start(), failure)
        launch.assert_called_once()

    def test_helper_constructor_failure_is_logged_and_retained_before_any_consent(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(output := StringIO()):
            folder = Path(directory)
            glib = Mock()
            workers = []
            def thread(*, target, **kwargs):
                return Mock(start=lambda: workers.append(target))
            def loop():
                workers[1]()  # Initializer; the accepting worker never touches real sockets.
                self.assertFalse(glib.timeout_add.call_args.args[1]())
            glib.MainLoop.return_value.run.side_effect = loop
            with patch.object(native, "check_session"), patch.object(native, "runtime_directory", return_value=folder), \
                    patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"}, clear=True), \
                    patch("lib.cachyos_doctor._owned_socket", return_value=True), \
                    patch.dict(sys.modules, {"gi.repository": SimpleNamespace(GLib=glib)}), \
                    patch("desktop.display_power.display_power", return_value={"state": "off", "observed_at": "sample"}), \
                    patch("desktop.portal.Portal", side_effect=RuntimeError("Portal bus initialization failed")), \
                    patch.object(native.socket, "socket"), patch.object(native.signal, "signal"), \
                    patch.object(native.os, "chmod"), patch.object(native.threading, "Thread", side_effect=thread):
                self.assertEqual(native.serve(), 0)
            receipt = json.loads((folder / "status.json").read_text())
            self.assertEqual(receipt["state"], "stopped")
            self.assertEqual(receipt["last_failure"]["stage"], "connecting")
            self.assertEqual(receipt["consent"]["display_power"], {"state": "off", "observed_at": "sample"})
            self.assertIn("Portal bus initialization failed", output.getvalue())

    def test_close_signal_during_startup_preserves_the_start_result(self):
        cases = (
            ("timeout", "Start.response", "Portal Start response timed out", "timed-out"),
            ("pipewire", "OpenPipeWireRemote", "Portal session closed before native control was ready", "portal-closed"),
            ("running", "ready", "Portal session closed or permission revoked", "ready"),
        )
        for scenario, stage, detail, outcome in cases:
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory, redirect_stdout(StringIO()):
                folder = Path(directory)
                glib = Mock()
                portal = Mock(restore_token=None, cancelled=threading.Event())
                workers = []
                restore = scenario == "timeout"
                if restore:
                    native_grants.enable()
                    native_grants.save_token("private-token")

                def close_portal():
                    portal.cancelled.set()
                    constructor.call_args.args[0]()

                def start(**kwargs):
                    progress = constructor.call_args.kwargs["progress"]
                    progress("SelectSources.complete")
                    progress("Start.response", True)
                    if scenario == "timeout":
                        close_portal()  # Closing the timed-out request can emit Session.Closed.
                        self.assertEqual(kwargs["restore_token"], "private-token")
                        raise PortalRequestError("timed-out", detail)
                    progress("Start.complete")
                    progress("OpenPipeWireRemote")
                    if scenario == "pipewire":
                        close_portal()
                    return 17, [1280, 720]

                def loop():
                    workers[1]()
                    if scenario == "running":
                        self.assertEqual(json.loads((folder / "status.json").read_text())["state"], "running")
                        close_portal()
                    self.assertFalse(glib.timeout_add.call_args.args[1]())

                def thread(*, target, **kwargs):
                    return Mock(start=lambda: workers.append(target))

                portal.start.side_effect = start
                glib.MainLoop.return_value.run.side_effect = loop
                with patch.object(native, "check_session"), patch.object(native, "runtime_directory", return_value=folder), \
                        patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"}), \
                        patch.dict(sys.modules, {"gi.repository": SimpleNamespace(GLib=glib)}), \
                        patch("desktop.display_power.display_power", return_value={"state": "on", "observed_at": "sample"}), \
                        patch("desktop.portal.Portal", return_value=portal) as constructor, \
                        patch("lib.cachyos_doctor._owned_socket", return_value=True), \
                        patch.object(native.socket, "socket"), patch.object(native.signal, "signal"), \
                        patch.object(native.os, "chmod"), patch.object(native.threading, "Thread", side_effect=thread):
                    self.assertEqual(native.serve(remember=restore), 0)
                receipt = json.loads((folder / "status.json").read_text())
                self.assertEqual(receipt["state"], "stopped")
                self.assertEqual(receipt["last_failure"]["stage"], stage)
                self.assertEqual(receipt["last_failure"]["detail"], detail)
                self.assertIsNone(receipt["consent_expires_in"])
                self.assertEqual(receipt["consent"], {
                    "attempt": "restore" if restore else "fresh", "outcome": outcome,
                    "prompt_visibility": "unknown", "display_power": {"state": "on", "observed_at": "sample"},
                    "last_completed_stage": "SelectSources.complete" if restore else "Start.complete",
                    "response_code": None, "token_disposition": "consumed" if restore else "not-requested",
                })
                self.assertNotIn("private-token", json.dumps(receipt))
                portal.start.assert_called_once()

    def test_session_lifetime_starts_after_slow_consent_and_still_expires(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(StringIO()):
            folder = Path(directory)
            clock = [100.0]
            glib, portal = Mock(), Mock(restore_token=None, cancelled=threading.Event())
            workers = []
            def thread(*, target, **kwargs):
                return Mock(start=lambda: workers.append(target))
            def approve(**kwargs):
                constructor.call_args.kwargs["progress"]("Start.response", True)
                clock[0] += 61
                self.assertTrue(glib.timeout_add.call_args.args[1]())
                receipt = json.loads((folder / "status.json").read_text())
                self.assertEqual(receipt["state"], "awaiting-consent")
                self.assertEqual(receipt["expires_in"], 0)
                return 17, [1280, 720]
            def loop():
                workers[1]()
                receipt = json.loads((folder / "status.json").read_text())
                self.assertEqual(receipt["state"], "running")
                self.assertEqual(receipt["expires_in"], 60)
                clock[0] += 61
                self.assertFalse(glib.timeout_add.call_args.args[1]())
            portal.start.side_effect = approve
            glib.MainLoop.return_value.run.side_effect = loop
            with patch.object(native, "check_session"), patch.object(native, "runtime_directory", return_value=folder), \
                    patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"}), \
                    patch.dict(sys.modules, {"gi.repository": SimpleNamespace(GLib=glib)}), \
                    patch("desktop.display_power.display_power", return_value={"state": "unknown", "observed_at": "sample"}), \
                    patch("desktop.portal.Portal", return_value=portal) as constructor, \
                    patch("lib.cachyos_doctor._owned_socket", return_value=True), \
                    patch.object(native.time, "monotonic", side_effect=lambda: clock[0]), \
                    patch.object(native.socket, "socket"), patch.object(native.signal, "signal"), \
                    patch.object(native.os, "chmod"), patch.object(native.threading, "Thread", side_effect=thread):
                self.assertEqual(native.serve(session_seconds=60), 0)


class NativePackageTests(unittest.TestCase):
    def test_app_selection_installs_dependencies_without_starting_control(self):
        from common import cachyos_steps as steps
        from lib.config import SetupConfig
        with tempfile.TemporaryDirectory() as directory, patch.object(steps,"_home",return_value=Path(directory)), patch.object(steps.shutil,"which",return_value=None):
            base = SetupConfig(host="localhost",username="human",system_type="agent_cachyos")
            self.assertFalse(set(steps.CACHYOS_AUTOMATION_PACKAGES) & set(steps.cachyos_packages(base)))
            base.install_inkscape = True
            self.assertTrue(set(steps.CACHYOS_AUTOMATION_PACKAGES) <= set(steps.cachyos_packages(base)))

    def test_individual_graphical_selections_include_automation_dependencies(self):
        from common import cachyos_steps as steps
        from lib.config import SetupConfig

        for field in ("install_godot", "install_material_maker", "install_moonlight", "install_sysadmin_tools"):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as directory, \
                    patch.object(steps, "_home", return_value=Path(directory)), \
                    patch.object(steps.shutil, "which", return_value="/usr/bin/tool"):
                config = SetupConfig(host="localhost", username="human", system_type="agent_cachyos",
                                     **{field: True})
                self.assertTrue(set(steps.CACHYOS_AUTOMATION_PACKAGES) <= set(steps.cachyos_packages(config)))

    def test_publishing_cli_selections_do_not_require_desktop_automation(self):
        from common import cachyos_steps as steps
        from lib.config import SetupConfig

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(steps, "_home", return_value=Path(directory)), \
                patch.object(steps.shutil, "which", return_value=None):
            config = SetupConfig(host="localhost", username="human", system_type="agent_cachyos",
                                 install_butler=True, install_steamcmd=True)
            self.assertFalse(set(steps.CACHYOS_AUTOMATION_PACKAGES) & set(steps.cachyos_packages(config)))


if __name__ == "__main__":
    unittest.main()
