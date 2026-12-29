"""The game profiler is opt-in and never echoes private links or browser output."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from io import StringIO
import json
import subprocess
import unittest
from unittest.mock import patch

from lib.agent.browser import add_browser_parser, run_browser_command


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.parser = argparse.ArgumentParser()
        add_browser_parser(self.parser.add_subparsers())
        self.run = self.enterContext(patch("lib.agent.game_profile.run_captured"))
        self.runtime = self.enterContext(patch("lib.agent.browser._runtime", return_value={
            "module": "/project/node_modules/playwright", "version": "1.2.3", "root": "/project"}))
        self.enterContext(patch("lib.agent.browser.browser_node", return_value="/usr/bin/node"))

    def profile(self, *options, code=0):
        args = self.parser.parse_args(["browser", "profile-game", *options, "--json"])
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(run_browser_command(args), code)
        return json.loads(output.getvalue())

    def test_reject_invalid_options_before_runtime_lookup(self):
        for url in ("file:///game", "http://example.test/", "https://user:password@example.test", "https://example.test:0"):
            self.assertEqual(self.profile(url, code=2)["issue"], "invalid_input")
        for options in (("--seconds", "61"), ("--seconds", "0"), ("--play-ready", "canvas"),
                        ("--play-key", ""), ("--play-key", "Enter\n"),
                        ("--setup-click", "button") * 6):
            self.profile("https://example.test", *options, code=2)
        self.runtime.assert_not_called()
        self.run.assert_not_called()

    def test_private_link_and_ordered_controls(self):
        url = "https://vm.example.test:8448/private-link/"
        samples = {"idle": {"cpu_percent": 2, "raf_fps": 60.0}, "play": {"cpu_percent": 52, "raf_fps": 59.5}}
        self.run.return_value = subprocess.CompletedProcess([], 0, json.dumps({"samples": samples, "errors": {}}))
        with patch("sys.stdin", StringIO(url + "\n")), patch.dict("os.environ", {"NODE_OPTIONS": "untrusted"}):
            report = self.profile("-", "--context", "project", "--project", "/project", "--seconds", "3",
                                  "--launch-click", "button", "--frame", "iframe", "--ready", "canvas",
                                  "--setup-click", "#start", "--setup-click", "#pause", "--play-click", "#resume",
                                  "--play-key", "Enter", "--play-ready", "#active", "--hold-key", "ArrowRight")
        self.assertTrue(report["ok"])
        self.assertEqual(report["samples"], samples)
        self.assertNotIn(url, str(report))
        self.assertNotIn(url, str(self.run.call_args.args))
        self.assertNotIn("NODE_OPTIONS", self.run.call_args.kwargs["env"])
        options = json.loads(self.run.call_args.kwargs["input_data"])
        self.assertEqual(options["url"], url)
        self.assertEqual(options["setup"], ["#start", "#pause"])
        self.assertEqual(options["playKey"], "Enter")
        self.assertEqual(options["playReady"], "#active")
        self.assertEqual(options["key"], "ArrowRight")

    def test_play_key_alone_satisfies_play_ready(self):
        self.run.return_value = subprocess.CompletedProcess([], 0, json.dumps({"samples": {}, "errors": {}}))
        report = self.profile("http://127.0.0.1:5173/", "--context", "project", "--project", "/project",
                              "--play-key", "Space", "--play-ready", "#playing")
        self.assertTrue(report["ok"])
        options = json.loads(self.run.call_args.kwargs["input_data"])
        self.assertIsNone(options["play"])
        self.assertEqual(options["playKey"], "Space")
        self.assertEqual(options["playReady"], "#playing")

    def test_startup_failures_keep_measurements_and_suppress_raw_errors(self):
        args = ("http://127.0.0.1:5173/", "--context", "project", "--project", "/project")
        report = {"load_ms": 12, "errors": {"startup.TypeError": 1}, "samples": {}}
        self.run.return_value = subprocess.CompletedProcess([], 0, json.dumps(report))
        result = self.profile(*args, code=1)
        self.assertEqual(result["load_ms"], 12)
        self.assertEqual(result["errors"], report["errors"])
        self.run.side_effect = subprocess.TimeoutExpired(["private"], 1)
        self.assertNotIn("private", str(self.profile(*args, code=1)))
