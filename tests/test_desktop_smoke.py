"""Smoke workflow contract tests; never launch a real desktop application."""

from __future__ import annotations

import argparse
import contextlib
import io
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from desktop import smoke
from lib.desktop_cli import add_desktop_subparser, run_desktop_command


class DesktopLauncherTests(unittest.TestCase):
    def test_completion_marker_keeps_direct_input_on_completion_route(self):
        import basaltwater

        completion = Mock()
        completion.autocomplete.side_effect = SystemExit(0)
        argv = [basaltwater.__file__, "desktop", "--native", "input", "move", "--x", "10", "--y", "20"]
        with (
            patch.dict(os.environ, {"_ARGCOMPLETE": ""}),
            patch.dict(sys.modules, {"argcomplete": completion}),
            patch.object(sys, "argv", argv),
            patch.object(sys, "path", sys.path.copy()),
            patch("lib.desktop_cli.run_desktop_command") as dispatch,
            self.assertRaises(SystemExit),
        ):
            runpy.run_path(basaltwater.__file__, run_name="__main__")
        completion.autocomplete.assert_called_once()
        dispatch.assert_not_called()

    def test_invalid_direct_input_never_reaches_batch_or_dispatch(self):
        import basaltwater

        for option in ("--unknown-option", "--settle-ms=invalid"):
            argv = [basaltwater.__file__, "desktop", "--native", "input", "move",
                    "--x", "10", "--y", "20", "--observe", option]
            with (
                patch.dict(os.environ),
                patch.object(sys, "argv", argv),
                patch.object(sys, "path", sys.path.copy()),
                patch("lib.batch.track_command") as track,
                patch("lib.desktop_cli.run_desktop_command") as dispatch,
                contextlib.redirect_stderr(io.StringIO()) as errors,
                self.assertRaises(SystemExit) as stopped,
            ):
                os.environ.pop("_ARGCOMPLETE", None)
                runpy.run_path(basaltwater.__file__, run_name="__main__")
            self.assertEqual(stopped.exception.code, 2)
            self.assertIn(option.split("=")[0], errors.getvalue())
            track.assert_not_called()
            dispatch.assert_not_called()

    def test_direct_desktop_commands_keep_full_parser_arguments_and_batch_boundary(self):
        import basaltwater
        from desktop.qa_cli import add_qa_parser

        parser, _, _ = basaltwater.create_basaltwater_parser()
        for words in (
            ["--native", "status"],
            ["status"],
            ["--native", "windows", "--save-output"],
            ["windows", "--save-output"],
            ["--native", "screenshot", "--compact", "--next-frame", "--preview-width", "1050"],
            ["screenshot", "--compact", "--window", "0x123", "--preview-width", "800"],
            ["--native", "map-point", "--capture", "frame.json", "--preview-coordinates", "--x", "10", "--y", "20"],
            ["map-point", "--capture", "frame.json", "--preview-coordinates", "--x", "10", "--y", "20"],
            ["--native", "input", "move", "--x", "10", "--y", "20", "--observe", "--settle-ms", "500"],
            ["input", "key", "--capture", "frame.json", "--key", "Return", "--observe", "--observe-window", "0x123"],
            ["window", "focus", "--window", "0x123", "--identity", "app", "--generation", "g"],
            ["wait", "--title", "App", "--condition", "visible", "--timeout", "5"],
            ["sequence", "plan.json", "--generation", "g", "--save-output"],
            ["inspect", "--pid", "42", "--role", "push button"],
            ["element", "invoke", "--ref", "r1", "--generation", "g"],
            ["wait-element", "--pid", "42", "--name", "Save", "--generation", "g"],
            ["--native", "gamepad", "press", "--observation", "frame.json", "--hold-ms", "200", "--button", "south"],
            ["--native", "evidence", "records", "view", "action.json"],
            ["evidence", "records", "view", "action.json", "--presentation", "refused", "--preview-width", "800"],
        ):
            argv = ["desktop", *words, "--json"]
            expected = parser.parse_args(argv)
            with self.subTest(command=words):
                with (
                    patch.dict(os.environ),
                    patch.object(sys, "argv", [basaltwater.__file__, *argv]),
                    patch.object(sys, "path", sys.path.copy()),
                    patch("lib.batch.track_command", side_effect=lambda args, action: action()) as track,
                    patch("lib.desktop_cli.run_desktop_command", return_value=7) as dispatch,
                    patch("lib.agent.cli.add_agent_subparser", side_effect=AssertionError("unrelated parser built")),
                    patch("desktop.development.add_development_parser", side_effect=AssertionError("development parser built")),
                    patch("desktop.qa_cli.add_qa_parser", wraps=add_qa_parser) as qa,
                    self.assertRaises(SystemExit) as stopped,
                ):
                    os.environ.pop("_ARGCOMPLETE", None)
                    runpy.run_path(basaltwater.__file__, run_name="__main__")
                self.assertEqual(stopped.exception.code, 7)
                self.assertEqual(qa.call_count, int("evidence" in words))
                track.assert_called_once()
                self.assertEqual(track.call_args.args[0], expected)
                dispatch.assert_called_once_with(expected)


class SmokeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name) / "smoke"
        self.directory.mkdir()
        self.enterContext(patch.object(smoke.runtime, "status", return_value={"control_revision": "r"}))
        self.calls = []
        self.save = True
        self.window = {"id": "0x42", "pid": 42, "identity": "fresh"}
        for target, kwargs in (
            ("new_bundle", {"return_value": self.directory}),
            ("runtime.request", {"side_effect": self.handle_request}),
            ("client.wait_for_window", {"return_value": {"windows": [self.window]}}),
            ("client.wait_for_element", {"side_effect": self.observe}),
        ):
            patcher = patch("desktop.smoke." + target, **kwargs)
            setattr(self, target.rsplit(".", 1)[-1], patcher.start())
            self.addCleanup(patcher.stop)

    def handle_request(self, payload):
        self.calls.append(payload)
        if payload["action"] == "exec":
            return {"pid": 42, "launch": "launch"}
        if payload.get("ref") == "Save" and self.save:
            (self.directory / "check.txt").write_bytes((self.directory / "expected.txt").read_bytes())
        return {}

    def observe(self, generation, **selectors):
        return {"elements": [{"ref": selectors.get("name", "text"), "actions": ["click"]}]}

    def test_success_verifies_bytes_scopes_dialog_and_closes_only_launched_window(self):
        result = smoke.run_smoke_check("g")
        self.assertTrue(result["passed"])
        self.assertEqual(result["completed"], ["launch", "edit", "save", "dialog", "close"])
        self.assertFalse(self.directory.exists())
        launch = next(p for p in self.calls if p["action"] == "exec")
        self.assertIn("/usr/bin/python3", launch["argv"])
        self.assertEqual(Path(launch["argv"][-2]).name, "smoke_window.py")
        self.assertEqual(launch["argv"][-1], str(self.directory / "check.txt"))
        scoped = [c.kwargs for c in self.wait_for_element.call_args_list if "root" in c.kwargs]
        self.assertEqual(len(scoped), 3)
        self.assertTrue(all(c["root"] == "Find" for c in scoped))
        close = next(p for p in self.calls if p["action"] == "window")
        self.assertEqual((close["window"], close["identity"]), ("0x42", "fresh"))
        self.wait_for_window.assert_called_with("g", pid=42, condition="absent")
        self.assertTrue(all(p["generation"] == "g" for p in self.calls))
        self.assertTrue(all(p["control_revision"] == "r" for p in self.calls))
        self.assertFalse(any(p["action"] in ("control", "acquire", "release", "pause", "resume") for p in self.calls))

    def test_failed_save_preserves_files_and_never_claims_success_or_closes(self):
        self.save = False
        with patch.object(smoke.time, "monotonic", side_effect=[0, 16]):
            result = smoke.run_smoke_check("g")
        self.assertFalse(result["passed"])
        self.assertEqual(result["stage"], "save")
        self.assertTrue((self.directory / "expected.txt").exists())
        self.assertFalse(any(p["action"] == "window" for p in self.calls))

    def test_ambiguous_launch_is_not_used(self):
        self.wait_for_window.return_value = {"windows": [self.window, self.window]}
        result = smoke.run_smoke_check("g")
        self.assertEqual(result["stage"], "launch")
        self.wait_for_element.assert_not_called()

    def test_wait_timeout_does_not_use_partial_element(self):
        self.wait_for_element.side_effect = None
        self.wait_for_element.return_value = {"error": "timeout", "elements": [{"ref": "wrong"}]}
        result = smoke.run_smoke_check("g")
        self.assertEqual(result["stage"], "edit")
        self.assertFalse(any(p["action"] == "element" for p in self.calls))

    def test_mutation_failure_is_not_retried_or_followed_by_more_mutations(self):
        def fail(payload):
            if payload["action"] == "element":
                raise RuntimeError("human paused")
            return self.handle_request(payload)
        self.request_mock = smoke.runtime.request
        self.request_mock.side_effect = fail
        result = smoke.run_smoke_check("g")
        self.assertEqual(result["error"], "human paused")
        actions = [c.args[0]["action"] for c in self.request_mock.call_args_list]
        self.assertEqual(actions.count("element"), 1)
        self.assertEqual(actions, ["exec", "element"])

    @patch("lib.desktop_cli.runtime.status", return_value={"state": "stopped"})
    @patch.object(smoke, "run_smoke_check")
    def test_cli_requires_running_desktop(self, run, status):
        parser = argparse.ArgumentParser()
        add_desktop_subparser(parser.add_subparsers())
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run_desktop_command(parser.parse_args(["desktop", "smoke"])), 1)
        run.assert_not_called()
