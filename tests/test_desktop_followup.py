"""Keep a follow-up capture associated with the input that requested it."""

from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import stat
import struct
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from desktop import client, native_session, observations, png_regions, qa_artifacts, session_runtime
from desktop.receipts import DesktopRequestError
from lib import atomic_io, desktop_cli


class DesktopFollowupTests(unittest.TestCase):
    def test_refused_recheck_reports_its_duration_without_a_capture(self):
        context = {"generation": "session", "control_revision": "revision"}
        backend = SimpleNamespace(status=lambda: {**context, "control_revision": "changed"}, request=None)
        with patch.object(backend, "request") as request:
            report = client.observe_after_input({"input_delivery": "completed"}, context,
                                                "/unused/after.png", settle_ms=0, backend=backend)
        request.assert_not_called()
        self.assertEqual(report["input_delivery"], "completed")
        self.assertGreaterEqual(report["timing"]["control_recheck_ms"], 0)
        self.assertNotIn("capture_round_trip_ms", report["timing"])

    def test_input_round_trip_and_submission_have_independent_clocks(self):
        response = {"input_dispatch_monotonic_ns": 20_000_000, "input_completed_monotonic_ns": 25_000_000}
        with (
            patch.object(client, "_send_action", return_value=response),
            patch.object(client.time, "monotonic_ns", side_effect=[10_000_000, 30_000_000]),
        ):
            result = client.send_action({"action": "input"})
        self.assertEqual(result["timing"], {"worker_mode": "resident", "input_round_trip_ms": 20,
                                            "input_submission_ms": 5})

    def test_explicit_input_supersession_on_both_linux_backends(self):
        context = {"generation": "session", "control_revision": "revision"}
        completed = {"input_id": "requested-input", "input_delivery": "completed",
                     "timing": {"input_round_trip_ms": 12}}
        for backend in (session_runtime, SimpleNamespace(status=None, request=None)):
            for latest in ("requested-input", "other-input", None):
                with self.subTest(native=backend is not session_runtime, latest=latest):
                    capture = {**context, "initial_frame_skipped": True, "observation_id": "new-capture"}
                    if latest is not None:
                        capture["last_input"] = {"input_id": latest}
                    with (
                        patch.object(backend, "status", return_value=context),
                        patch.object(backend, "request", return_value=capture) as request,
                    ):
                        report = client.observe_after_input(completed, context, "/unused/after.png",
                                                            settle_ms=0, backend=backend)
                    request.assert_called_once()
                    self.assertEqual(request.call_args.args[0]["action"], "screenshot")
                    self.assertEqual(report["input_id"], "requested-input")
                    self.assertEqual(report["input_delivery"], "completed")
                    self.assertEqual(report["timing"]["input_round_trip_ms"], 12)
                    self.assertGreaterEqual(report["timing"]["settle_wait_ms"], 0)
                    self.assertGreaterEqual(report["timing"]["capture_round_trip_ms"], 0)
                    if latest == "other-input":
                        self.assertNotIn("observation", report)
                        self.assertEqual(report["dispatch_stage"], "post-input-observation")
                        self.assertEqual(report["observation_failure"]["reason"], "input-superseded")
                    else:
                        self.assertEqual(report["observation"]["observation_id"], "new-capture")

    def test_capture_response_failure_preserves_completed_input(self):
        context = {"generation": "session", "control_revision": "revision"}
        completed = {"input_id": "requested-input", "input_delivery": "completed"}
        capture = {**context, "initial_frame_skipped": True, "observation_id": "next-capture"}
        backend = SimpleNamespace(status=None, request=None)
        for flags, message in (({"error": "Capture write failed", "reason": "capture-failed"}, "Capture write failed"),
                               ({"ok": False, "error": None}, "Follow-up capture failed"),
                               ({"ok": True, "error": None}, None)):
            with (
                self.subTest(flags=flags),
                patch.object(backend, "status", return_value=context),
                patch.object(backend, "request", return_value={**capture, **flags}),
            ):
                report = client.observe_after_input(completed, context, "/unused/after.png",
                                                    settle_ms=0, backend=backend)
                self.assertEqual(report["input_id"], "requested-input")
                self.assertEqual(report["input_delivery"], "completed")
                if message is None:
                    self.assertEqual(report["observation"]["observation_id"], "next-capture")
                else:
                    self.assertNotIn("observation", report)
                    self.assertEqual(report["dispatch_stage"], "post-input-observation")
                    self.assertEqual(report["observation_failure"]["error"], message)
                    self.assertEqual(report["observation_failure"].get("reason"), flags.get("reason"))


class DesktopHandoffCLITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parser = argparse.ArgumentParser()
        desktop_cli.add_desktop_subparser(cls.parser.add_subparsers())

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.current = {"state": "running", "generation": "g", "control_revision": "r",
                        "agent_control": "enabled"}

    def run_cli(self, *argv):
        with redirect_stdout(out := StringIO()):
            status = desktop_cli.run_desktop_command(self.parser.parse_args(["desktop", *argv]))
        return status, json.loads(out.getvalue())

    def test_preflight_reports_power_independently_of_helper_state(self):
        stopped = {"state": "stopped", "helper_running": False, "agent_control": "enabled"}
        with patch("lib.agent_environment.inspect_environment", return_value={}), \
                patch("lib.agent_environment.scoped_environment", return_value={}), \
                patch.object(native_session, "status", return_value=stopped), \
                patch.object(native_session, "request") as request, \
                patch.object(session_runtime, "status", return_value=stopped), \
                patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"}), \
                patch("desktop.display_power.run_captured") as probe:
            read_argv = ["/usr/bin/kscreen-doctor", "--dpms", "show"]
            probe.return_value = subprocess.CompletedProcess(read_argv, 0, "dpms mode for screen DP-1: off\n", "")
            code, result = self.run_cli("--native", "preflight", "--repository", str(self.home),
                                        "--output", str(self.home / "asleep"))
            self.assertEqual(code, 0)
            checks = result["checks"]
            self.assertEqual(checks["helper"]["value"], "stopped")
            self.assertEqual(checks["display_power"]["state"], "observed")
            self.assertEqual(checks["display_power"]["value"], "off")
            saved = json.loads(Path(result["artifact"]).read_text())
            self.assertEqual(saved["display_power"]["observed_at"], checks["display_power"]["observed_at"])
            self.assertEqual(saved["display_power"]["outputs"], [{"name": "DP-1", "power": "off"}])
            self.assertEqual(probe.call_args.args[0], read_argv)

            probe.side_effect = subprocess.TimeoutExpired(read_argv, 3)
            code, result = self.run_cli("--native", "preflight", "--repository", str(self.home),
                                        "--output", str(self.home / "unavailable"))
            self.assertEqual(code, 0)
            self.assertEqual(result["checks"]["display_power"]["state"], "unavailable")
            self.assertEqual(result["checks"]["display_power"]["value"], "unknown")
            self.assertEqual(result["checks"]["helper"]["value"], "stopped")

            probe.reset_mock()
            code, result = self.run_cli("preflight", "--repository", str(self.home),
                                        "--output", str(self.home / "debian"))
            self.assertEqual(code, 0)
            self.assertNotIn("display_power", result["checks"])
            probe.assert_not_called()
            request.assert_not_called()

    def test_preflight_compares_each_source_to_the_evaluation_revision(self):
        expected = "a" * 40
        older = {"commit": "b" * 40, "dirty": False}
        clean = {"commit": expected, "dirty": False}
        dirty = {**clean, "dirty": True}
        with patch("lib.agent_environment.inspect_environment") as inspect, \
                patch("lib.agent_environment.scoped_environment", return_value={}), \
                patch("desktop.display_power.display_power", return_value={"state": "on", "observed_at": "now"}), \
                patch.object(native_session, "status") as status, \
                patch.object(native_session, "request") as request, \
                patch.object(session_runtime, "status", return_value=self.current):
            for name, invoked, managed, worker, running, wanted in (
                ("all-older", older, older, older, True, ("mismatched", "mismatched", "mismatched")),
                ("clean", clean, clean, clean, True, ("observed", "observed", "observed")),
                ("stopped", clean, dirty, clean, False, ("observed", "unavailable", "unavailable")),
                ("debian", clean, dirty, None, False, ("observed", "unavailable")),
            ):
                with self.subTest(case=name):
                    inspect.return_value = {"installation_context": {"invoked": invoked, "managed": managed,
                                                                     "drift": {"invoked_managed": False}}}
                    startup = {"schema_version": 1, "evidence_source": "running-git", "source": worker}
                    status.return_value = {**self.current, "helper_running": running, "worker_provenance": startup,
                                           "state": "running" if running else "stopped"}
                    selector = () if name == "debian" else ("--native",)
                    code, result = self.run_cli(*selector, "preflight", "--repository", str(self.home),
                                                "--expect-revision", expected, "--output", str(self.home / name))
                    self.assertEqual((code, result["expected_revision"], result["aggregate_readiness"]),
                                     (0, expected, "not-asserted"))
                    checks = result["checks"]
                    if name == "all-older":
                        for pair in ("invoked_managed", "managed_native_worker", "invoked_native_worker"):
                            self.assertEqual(checks[pair]["state"], "observed")
                    saved = json.loads(Path(result["artifact"]).read_text())
                    self.assertEqual((saved["expected_revision"], saved["checks"]), (expected, checks))
                    revision_checks = {"expected_invoked_revision": invoked["commit"],
                                       "expected_managed_revision": managed["commit"]}
                    if selector:
                        revision_checks["expected_native_worker_revision"] = worker["commit"] if running else None
                    self.assertEqual({key: row for key, row in checks.items() if key.startswith("expected_")},
                                     {key: {"state": state, "commit": commit}
                                      for (key, commit), state in zip(revision_checks.items(), wanted, strict=True)})
            inspect.reset_mock()
            code, result = self.run_cli("--native", "preflight", "--expect-revision", "a" * 41)
            self.assertEqual((code, result["issue"]), (2, "invalid_input"))
            inspect.assert_not_called()
            request.assert_not_called()

    def test_instruction_continuation_preserves_page_size(self):
        source = self.home / "instructions.md"
        source.write_text("abcédefg", encoding="utf-8")
        code, first = self.run_cli("instructions", str(source), "--characters", "3")
        self.assertEqual((code, first["range"], first["text"]), (0, [0, 3], "abc"))
        code, second = self.run_cli(*first["next_argv"][2:])
        self.assertEqual((code, second["range"], second["text"]), (0, [3, 6], "éde"))
        self.assertEqual(second["sha256"], first["sha256"])
        code, last = self.run_cli(*second["next_argv"][2:])
        self.assertEqual((code, last["range"], last["next_argv"]), (0, [6, 8], None))

        code, metadata = self.run_cli("instructions", str(source), "--characters", "0")
        self.assertEqual((code, metadata["range"]), (0, [0, 0]))
        code, page = self.run_cli(*metadata["next_argv"][2:])
        self.assertEqual((code, page["range"], page["next_argv"]), (0, [0, 8], None))

    def test_retained_capture_maps_with_null_error_and_refuses_failed_receipts(self):
        image = self.home / "frame.png"
        capture = {"generation": "g", "control_revision": "r", "observation_id": "a" * 32,
                   "geometry": [20, 30], "image_origin": [5, 6], "image_geometry": [10, 10],
                   "output": str(image), "ok": True, "error": None}

        def save_capture(_payload):
            image.write_bytes(png_regions.encode(10, 10, bytes(300)))
            return capture

        current = {**self.current, **capture, "capture_freshness": {"fresh": True}}
        with patch.object(native_session, "status", return_value=current) as status, \
                patch.object(native_session, "request", side_effect=save_capture) as request:
            code, result = self.run_cli("--native", "screenshot", "--output", str(image), "--compact")
            self.assertEqual(code, 0)
            path = next(item["path"] for item in result["artifacts"] if item["kind"] == "capture_receipt")
            self.assertEqual(Path(path).parents[1], self.home / ".local/state/basaltwater/desktop-artifacts")
            argv = ("--native", "map-point", "--capture", path, "--x", "1", "--y", "2", "--image-coordinates")
            code, result = self.run_cli(*argv)
            self.assertEqual(code, 0)
            self.assertEqual(result["input_coordinates"], {"x": 6, "y": 8})
            expired = {"fresh": False, "age_seconds": 61, "remaining_seconds": 0, "max_age_seconds": 60}
            for report, reason, detail in (
                ({"state": "stopped"}, "helper-stopped", {"helper_state": "stopped"}),
                ({"state": "awaiting-consent"}, "helper-unavailable", {"helper_state": "awaiting-consent"}),
                ({**current, "observation_id": "b" * 32}, "observation-mismatch", {"mismatched_field": "observation_id"}),
                ({**current, "capture_freshness": None}, "freshness-unavailable", {}),
                ({**current, "capture_freshness": {"fresh": False, "age_seconds": None}}, "freshness-unavailable", {}),
                ({**current, "capture_freshness": expired}, "observation-expired", {"capture_freshness": expired}),
            ):
                with self.subTest(reason=reason, report=report):
                    status.return_value = report
                    code, result = self.run_cli(*argv)
                    self.assertEqual((code, result["issue"], result["reason"]), (1, "stale_observation", reason))
                    self.assertEqual((result["stage"], result["effect"]), ("map_observation", "none"))
                    self.assertNotIn("input_argv", result)
                    for field, value in detail.items():
                        self.assertEqual(result[field], value)
            status.return_value = current
            failed = {**capture, "ok": False}
            for receipt in (failed, {"input_delivery": "completed", "observation": failed}):
                Path(path).write_text(json.dumps(receipt), encoding="utf-8")
                code, result = self.run_cli(*argv)
                self.assertEqual((code, result["issue"]), (2, "invalid_input"))
                self.assertNotIn("input_argv", result)
            request.assert_called_once()

    def test_keyboard_binds_the_inspected_receipt_using_full_geometry(self):
        capture = {"generation": "g", "control_revision": "r", "observation_id": "a" * 32,
                   "geometry": [800, 600], "image_origin": [20, 30], "image_geometry": [200, 100]}
        current = {**self.current, **capture, "capture_freshness": {"fresh": True},
                   "input_capabilities": ["observation-input"]}
        path = self.home / "frame.json"
        path.write_text(json.dumps({"observation": capture}), encoding="utf-8")
        argv = ("--native", "input", "key", "--key", "Return", "--capture", str(path))
        with patch.object(native_session, "status", return_value=current) as status, \
                patch.object(native_session, "request", return_value={"input_delivery": "completed"}) as request:
            code, result = self.run_cli(*argv)
            self.assertEqual((code, result["input_delivery"]), (0, "completed"))
            request.assert_called_once()
            (payload,) = request.call_args.args
            self.assertEqual(payload["action"], "input")
            self.assertEqual({key: payload[key] for key in ("generation", "geometry", "observation_id", "key")},
                             {"generation": "g", "geometry": [800, 600],
                              "observation_id": "a" * 32, "key": "Return"})
            request.reset_mock()
            for changes, reason in (
                ({"observation_id": "b" * 32}, "observation-mismatch"),
                ({"capture_freshness": {"fresh": False, "age_seconds": 61}}, "observation-expired"),
            ):
                with self.subTest(reason=reason):
                    status.return_value = {**current, **changes}
                    code, result = self.run_cli(*argv)
                    self.assertEqual((code, result["issue"], result["reason"]), (1, "stale_observation", reason))
                    self.assertEqual((result["stage"], result["effect"], result["input_delivery"], result["next_step"]),
                                     ("bind_observation", "none", "not-sent", "capture_and_inspect"))
            request.assert_not_called()

    def test_keyboard_context_option_errors_preserve_a_structured_refusal(self):
        argv = ("--native", "input", "key", "--key", "a")
        broken = self.home / "broken.json"
        broken.write_text("invalid JSON", encoding="utf-8")
        with patch.object(native_session, "status") as status, patch.object(native_session, "request") as request:
            for command, message in (
                (argv, "Input requires --generation"),
                ((*argv, "--capture", "frame.json", "--geometry", "20", "30"), "Choose the capture receipt"),
                ((*argv, "--capture", str(broken)), "Use the saved JSON receipt"),
                ((*argv, "--capture", str(self.home / "missing.json")), "Path does not exist"),
                (("--native", "input", "click", "--capture", "frame.json"), "use map-point"),
            ):
                with self.subTest(command=command):
                    code, result = self.run_cli(*command)
                    self.assertEqual((code, result["issue"], result["input_delivery"]), (2, "invalid_input", "not-sent"))
                    self.assertIn(message, result["error"])
            status.assert_not_called()
            request.assert_not_called()

    def test_empty_mapping_receipt_cannot_fall_back_to_offline_geometry(self):
        with patch.object(native_session, "status") as status:
            code, result = self.run_cli("--native", "map-point", "--capture", "",
                                        "--geometry", "20", "30", "--image-coordinates", "--x", "2", "--y", "3")
            self.assertEqual((code, result["issue"]), (2, "invalid_input"))
            self.assertNotIn("input_argv", result)
            status.assert_not_called()

    def test_invalid_observer_options_return_bounded_json_before_accessing_helper(self):
        argv = ("input", "key", "--key", "a", "--generation", "g", "--geometry", "20", "30")
        cases = (
            (("--observe", "--observe-process", "missing.json"), "Choose only one"),
            (("--observe", "--observe-task", "task"), "Choose only one"),
            (("--observe-task", "task", "--observe-process", "missing.json"), "Choose only one"),
            (("--observe", "--settle-ms", "6000"), "0–5000 ms"),
            (("--settle-ms", "120"), "require --observe"),
        )
        for backend, route in ((session_runtime, ()), (native_session, ("--native",))):
            with patch.object(backend, "status") as status, patch.object(backend, "request") as request:
                for options, message in cases:
                    with self.subTest(route=route, options=options), redirect_stderr(err := StringIO()):
                        code, result = self.run_cli(*route, *argv, *options, "--json")
                        self.assertEqual((code, result["issue"]), (2, "invalid_input"))
                        self.assertEqual((result["stage"], result["effect"], result["input_delivery"]),
                                         ("validation", "none", "not-sent"))
                        self.assertIn(message, result["error"])
                        self.assertLess(len(result["error"]), 100)
                        self.assertEqual(err.getvalue(), "")
                status.assert_not_called()
                request.assert_not_called()

    def test_observe_uses_inclusive_settle_limits_and_default(self):
        argv = ("input", "key", "--key", "a", "--generation", "g", "--geometry", "20", "30",
                "--observe", "--output", str(self.home / "after.png"))
        delivered = {"input_delivery": "completed"}
        with patch.object(native_session, "status", return_value=self.current), \
                patch.object(native_session, "request", return_value=delivered), \
                patch.object(client, "observe_after_input", return_value=delivered) as observe:
            for options, expected in (((), 120), (("--settle-ms", "0"), 0), (("--settle-ms", "5000"), 5000)):
                with self.subTest(options=options):
                    code, _ = self.run_cli("--native", *argv, *options)
                    self.assertEqual(code, 0)
                    self.assertEqual(observe.call_args.kwargs["settle_ms"], expected)

    def test_followup_output_failure_preserves_completed_input_and_available_images(self):
        completed = {"dispatch_stage": "input-completed", "input_delivery": "completed", "input_id": "one"}
        for preview_fails, receipt_fails in ((False, True), (True, False), (True, True)):
            with self.subTest(preview_fails=preview_fails, receipt_fails=receipt_fails):
                output = self.home / f"capture-{preview_fails}-{receipt_fails}"
                output.mkdir()
                image = output / "frame.png"
                preview = output / "preview.png"

                def capture(payload):
                    if payload["action"] == "input":
                        return completed
                    self.assertEqual(payload["output"], str(image))
                    image.write_bytes(png_regions.encode(20, 30, bytes(20 * 30 * 3)))
                    return {"generation": "g", "control_revision": "r", "initial_frame_skipped": True,
                            "last_input": {"input_id": "one"}, "observation_id": "a" * 32,
                            "output": str(image), "geometry": [20, 30],
                            "frame_received_monotonic_ns": time.monotonic_ns(),
                            "artifact_sha256": qa_artifacts.file_digest(image)}

                def render_preview(_capture, _width):
                    if preview_fails:
                        raise OSError("Preview disk full")
                    preview.write_bytes(png_regions.encode(10, 15, bytes(10 * 15 * 3)))
                    return {"output": str(preview), "geometry": [10, 15],
                            "artifact_sha256": qa_artifacts.file_digest(preview)}

                write_failure = OSError("Receipt disk full") if receipt_fails else None
                with (
                    patch.object(native_session, "status", return_value=self.current),
                    patch.object(native_session, "request", side_effect=capture) as request,
                    patch("desktop.capture_preview.make_preview", side_effect=render_preview),
                    patch.object(atomic_io, "write_json_atomic", wraps=atomic_io.write_json_atomic,
                                 side_effect=write_failure) as write_receipt,
                ):
                    code, result = self.run_cli(
                        "--native", "input", "key", "--key", "a", "--generation", "g", "--geometry", "20", "30",
                        "--observe", "--settle-ms", "0", "--output", str(image), "--preview-width", "10",
                    )
                stage = "capture_preview" if preview_fails else "retain_capture"
                self.assertEqual((code, result["stage"], result["effect"]), (1, stage, "applied"))
                timing = result["timing"]
                for field in ("input_round_trip_ms", "capture_round_trip_ms", "preview_render_ms", "capture_artifacts_ms"):
                    self.assertGreaterEqual(timing[field], 0)
                self.assertGreaterEqual(timing["capture_result_ready_monotonic_ns"],
                                        result["observation"]["frame_received_monotonic_ns"])
                for key, value in completed.items():
                    self.assertEqual(result[key], value)
                self.assertEqual([call.args[0]["action"] for call in request.call_args_list], ["input", "screenshot"])
                write_receipt.assert_called_once()
                artifacts = {artifact["kind"]: artifact for artifact in result["artifacts"]}
                self.assertEqual(artifacts["screenshot"]["path"], str(image))
                self.assertEqual(artifacts["screenshot"]["sha256"], qa_artifacts.file_digest(image))
                receipt_path = Path(write_receipt.call_args.args[0])
                if preview_fails:
                    self.assertEqual(result["observation"]["preview_error"], "Preview disk full")
                    self.assertEqual(result["error"], "Preview disk full")
                else:
                    self.assertEqual(result["issue"], "artifact_save_failed")
                    self.assertEqual(artifacts["screenshot_preview"]["path"], str(preview))
                    self.assertEqual(artifacts["screenshot_preview"]["sha256"], qa_artifacts.file_digest(preview))
                if receipt_fails:
                    self.assertEqual(result["receipt_save_error"], "Receipt disk full")
                    self.assertNotIn("capture_receipt", artifacts)
                    self.assertFalse(receipt_path.parent.exists())
                else:
                    self.assertEqual(artifacts["capture_receipt"]["path"], str(receipt_path))
                    self.assertTrue(receipt_path.is_file())

    def test_native_input_classifies_socket_failure_at_the_send_boundary(self):
        current = {**self.current, "input_capabilities": ["observation-input"]}
        observation_id = "a" * 32
        refusal = {"error": "Capture expired", "reason": "observation-expired", "input_id": "refused",
                   "dispatch_stage": "before-input", "input_delivery": "not-sent"}
        completed = {"error": None, "ok": True, "input_delivery": "completed", "input_id": "delivered"}
        argv = ("--native", "input", "key", "--key", "a", "--generation", "g",
                "--geometry", "20", "30", "--observation", observation_id)
        for case, code, delivery, stage, effect, reason in (
            ("connect", 1, "not-sent", "before-input", "none", "request-refused"),
            ("send", 1, "unknown", "transport", "unknown", "transport-failed"),
            ("read", 1, "unknown", "transport", "unknown", "transport-failed"),
            ("refused", 1, "not-sent", "before-input", "none", "observation-expired"),
            ("completed", 0, "completed", None, None, None),
        ):
            with self.subTest(case=case), \
                    patch.object(native_session, "status", return_value=current), \
                    patch.object(native_session, "runtime_directory", return_value=self.home), \
                    patch.object(Path, "lstat", return_value=SimpleNamespace(st_mode=stat.S_IFSOCK | 0o600,
                                                                            st_uid=os.getuid())), \
                    patch.object(native_session.socket, "socket") as socket, \
                    patch.object(client, "remaining_seconds", wraps=client.remaining_seconds) as remaining:
                connection = socket.return_value.__enter__.return_value
                connection.getsockopt.return_value = struct.pack("3i", 1, os.getuid(), 1)
                if case == "connect":
                    connection.connect.side_effect = ConnectionRefusedError("Helper stopped before connect")
                elif case == "send":
                    connection.sendall.side_effect = BrokenPipeError("Connection lost while sending")
                elif case == "read":
                    connection.recv.return_value = b""
                else:
                    worker_result = refusal if case == "refused" else completed

                    def receive(_size):
                        remaining.side_effect = TimeoutError("Deadline elapsed after receipt arrived")
                        return json.dumps(worker_result).encode() + b"\n"

                    connection.recv.side_effect = receive
                actual, result = self.run_cli(*argv)
                self.assertEqual((actual, result["input_delivery"], result.get("dispatch_stage"),
                                  result.get("effect"), result.get("reason")), (code, delivery, stage, effect, reason))
                self.assertEqual(connection.sendall.call_count, 0 if case == "connect" else 1)
                if case in ("connect", "send", "read"):
                    self.assertEqual(result["observation_id"], observation_id)
                    self.assertNotIn("input_id", result)
                else:
                    self.assertEqual(result["input_id"], worker_result["input_id"])

    def test_workers_distinguish_invalidated_and_superseded_captures_before_dispatch(self):
        with patch.object(session_runtime.control_state, "status", return_value={"control_revision": "r"}), \
                patch.object(session_runtime.control_state, "require_enabled"):
            debian = session_runtime.DesktopSession({}, SimpleNamespace(poll=lambda: None))
            native = native_session.NativeSession(None)
            native.state = "running"
            with patch.object(observations.secrets, "token_hex", return_value="a" * 32):
                current = observations.CaptureObservation(0, 60, [20, 30])
            for session in (debian, native):
                for selected, token, size, reason in (
                    (None, current.id, [20, 30], "observation-unavailable"),
                    (current, "0" * 32, [20, 30], "observation-mismatch"),
                    (current, current.id, [21, 30], "capture-geometry-changed"),
                ):
                    session.observation = selected
                    with self.subTest(worker=type(session).__name__, reason=reason), \
                            patch.object(session, "input") as inject, \
                            self.assertRaises(DesktopRequestError) as failure:
                        session.handle({"action": "input", "kind": "key", "key": "a",
                                        "generation": session.generation, "observation_id": token, "geometry": size})
                    receipt = failure.exception.receipt
                    self.assertEqual((receipt["reason"], receipt["dispatch_stage"], receipt["input_delivery"]),
                                     (reason, "before-input", "not-sent"))
                    self.assertIs(session.observation, selected)
                    inject.assert_not_called()

    def test_debian_wire_completion_with_null_error(self):
        worker_reply = {"ok": True, "error": None, "input_delivery": "completed", "input_id": "delivered"}
        with patch.object(session_runtime, "status", return_value=self.current), \
                patch.object(session_runtime, "configuration"), \
                patch.object(session_runtime, "runtime_directory", return_value=self.home), \
                patch.object(session_runtime.socket, "socket") as socket:
            connection = socket.return_value.__enter__.return_value
            connection.recv.return_value = json.dumps(worker_reply).encode() + b"\n"
            code, result = self.run_cli("input", "key", "--key", "a", "--generation", "g", "--geometry", "20", "30")
            self.assertEqual((code, result["input_delivery"], result["input_id"]), (0, "completed", "delivered"))
            connection.sendall.assert_called_once()

    def test_followup_and_sequence_stop_on_unconfirmed_delivery(self):
        plan = self.home / "steps.json"
        plan.write_text(json.dumps([{"action": "input", "kind": "key", "key": "a", "geometry": [20, 30]},
                                    {"action": "screenshot", "output": str(self.home / "after.png")}]), encoding="utf-8")
        commands = [
            ("input", "key", "--key", "a", "--generation", "g", "--geometry", "20", "30"),
            ("input", "key", "--key", "a", "--generation", "g", "--geometry", "20", "30",
             "--observe", "--output", str(self.home / "after.png"), "--settle-ms", "0"),
            ("sequence", str(plan), "--generation", "g"),
        ]
        for argv in commands:
            for delivered, effect in (("unknown", "unknown"), ("partial", "partial"), ("not-sent", "none")):
                with self.subTest(command=argv[0], delivered=delivered), \
                        patch.object(native_session, "status", return_value=self.current), \
                        patch.object(native_session, "request", return_value={
                            "input_id": "one", "input_delivery": delivered, "error": None}) as request:
                    code, result = self.run_cli("--native", *argv)
                    self.assertEqual(code, 1)
                    self.assertEqual((result["stage"], result["effect"]), ("input_confirmation", effect))
                    receipt = result.get("failed_action", result)
                    self.assertEqual((receipt["input_id"], receipt["input_delivery"]), ("one", delivered))
                    self.assertNotIn("observation", result)
                    request.assert_called_once()
                    self.assertEqual(request.call_args.args[0]["action"], "input")

    def test_plain_input_requires_a_delivery_acknowledgement(self):
        argv = ("input", "key", "--key", "a", "--generation", "g", "--geometry", "20", "30")
        for backend, route in ((session_runtime, ()), (native_session, ("--native",))):
            with patch.object(backend, "status", return_value=self.current), \
                    patch.object(backend, "request", side_effect=[{}, {"input_completed_at": "timestamp"}]) as request:
                code, result = self.run_cli(*route, *argv)
                self.assertEqual((code, result["reason"], result["input_delivery"], result["effect"]),
                                 (1, "input-completion-unverified", "unknown", "unknown"))
                request.assert_called_once()
                code, result = self.run_cli(*route, *argv)
                self.assertEqual((code, result["input_delivery"], result["input_completed_at"]),
                                 (0, "completed", "timestamp"))
                self.assertEqual(request.call_count, 2)

    def test_save_output_failure_retains_the_full_result_with_nonzero_exit(self):
        plan = self.home / "steps.json"
        plan.write_text('[{"action":"input","kind":"key","key":"a","geometry":[20,30]}]', encoding="utf-8")
        with patch.object(native_session, "status", return_value=self.current), \
                patch.object(native_session, "request", return_value={"input_delivery": "completed", "input_id": "one"}), \
                patch.object(observations, "save_observation", side_effect=OSError("disk full")):
            code, result = self.run_cli("--native", "sequence", str(plan), "--generation", "g", "--save-output")
        self.assertEqual((code, result["issue"]), (1, "artifact_save_failed"))
        self.assertEqual((result["stage"], result["effect"]), ("save_output", "applied"))
        self.assertEqual(result["output_save_error"], "disk full")
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["results"][0]["input_id"], "one")

        with patch.object(native_session, "status", return_value=self.current), \
                patch.object(native_session, "request", return_value={"ok": True, "error": None, "windows": []}), \
                patch.object(observations, "save_observation", side_effect=OSError("disk full")):
            code, result = self.run_cli("--native", "windows", "--save-output")
        self.assertEqual((code, result["issue"]), (1, "artifact_save_failed"))
        self.assertEqual(result["windows"], [])

    def test_saved_sequence_distinguishes_failed_action_from_overall_effect(self):
        plan = self.home / "steps.json"
        step = {"action": "input", "kind": "key", "key": "a", "geometry": [20, 30]}
        plan.write_text(json.dumps([step, {**step, "observation_id": "a" * 32}, step]), encoding="utf-8")
        current = {**self.current, "input_capabilities": ["observation-input"]}
        completed = {"input_delivery": "completed", "input_id": "first"}
        refusal = {"error": "Capture expired. " + "details " * 100, "reason": "observation-expired",
                   "issue": "stale_observation", "stage": "observation_guard", "effect": "none",
                   "dispatch_stage": "before-input", "input_delivery": "not-sent", "input_id": "second",
                   "observation_id": "a" * 32}
        with patch.object(native_session, "status", return_value=current), \
                patch.object(native_session, "request", side_effect=[completed, DesktopRequestError(refusal)]) as request, \
                patch.object(tempfile, "tempdir", str(self.home)):
            code, result = self.run_cli("--native", "sequence", str(plan), "--generation", "g", "--save-output")
        self.assertEqual(request.call_count, 2)
        self.assertEqual((code, result["effect"], result["completed"]), (1, "partial", 1))
        self.assertEqual(result["failed_action_index"], 1)
        self.assertEqual(result["failed_action"], {**refusal, "error": refusal["error"][:512]})
        self.assertEqual(result["error"], refusal["error"][:512])
        saved = json.loads(Path(result["artifacts"][0]["path"]).read_text())
        self.assertEqual(saved["results"][0]["input_id"], "first")
        self.assertEqual(saved["failed_action"]["error"], refusal["error"])
        self.assertEqual(Path(result["artifact"]).parents[1], self.home / ".local/state/basaltwater/desktop-artifacts")

    def test_default_qa_bundle_refuses_unsafe_storage_without_falling_back(self):
        root = self.home / ".local/state/basaltwater/desktop-artifacts"
        first = qa_artifacts.new_bundle()
        self.assertEqual(first.parent, root)
        self.assertEqual(first.stat().st_mode & 0o777, 0o700)
        root.chmod(0o755)
        with self.assertRaisesRegex(RuntimeError, "Unsafe desktop evidence directory"):
            qa_artifacts.new_bundle()
        self.assertEqual(list(root.iterdir()), [first])

    def test_invalid_later_actions_are_rejected_before_the_first_input(self):
        plan = self.home / "steps.json"
        first = {"action": "input", "kind": "key", "key": "a", "geometry": [20, 30]}
        for backend, route, additional in (
            (session_runtime, (), {"action": "window", "operation": "resize", "window": "0x2a",
                                  "identity": "observed", "width": 3, "height": 0}),
            (native_session, ("--native",), {"action": "screenshot", "window": "0x2a"}),
        ):
            malformed = [
                {**first, "geometry": [20, False]},
                {"action": "input", "kind": "click", "geometry": [20, 30], "x": True, "y": 2},
                {"action": "screenshot", "active_window": "false"},
                additional,
            ]
            for later in malformed:
                with self.subTest(backend=backend.__name__, later=later), patch.object(backend, "status") as status, \
                        patch.object(backend, "request") as request:
                    plan.write_text(json.dumps([first, later]), encoding="utf-8")
                    code, result = self.run_cli(*route, "sequence", str(plan), "--generation", "g")
                    self.assertEqual((code, result["issue"]), (2, "invalid_input"))
                    self.assertEqual((result["stage"], result["effect"]), ("validation", "none"))
                    status.assert_not_called()
                    request.assert_not_called()
