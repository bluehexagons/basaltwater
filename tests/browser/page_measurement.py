"""Opt-in Chromium checks of the actual page profiler, using only loopback pages."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tests import test_manifest_site_check as delivery


class MeasurementTests(unittest.TestCase):
    def setUp(self):
        self.http = delivery.SiteCheckTests()
        self.addCleanup(self.http.doCleanups)
        self.http.setUp()
        self.http.serve("/", '<!doctype html><link rel="icon" href="data:,"><h1>Loading</h1>'
                        '<button hidden>Start</button><p hidden>Done</p><script type="module" src="app.js"></script>')
        self.module = """const button = document.querySelector('button');
            button.hidden = false;
            button.onclick = () => document.querySelector('p').hidden = false;"""

    def measure(self, *flags, code=0):
        result = subprocess.run([sys.executable, "basaltwater.py", "agent", "browser", "measure-page",
                                 self.http.url, "--screen", "desktop", "--runs", "1", "--wait", "2",
                                 "--ready", "button", *flags], capture_output=True, timeout=75, text=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_painting_a_page_does_not_prove_that_the_module_ran(self):
        for mime, code in (("text/plain", self.module), ("text/javascript", 'import "./missing.js";' + self.module)):
            with self.subTest(mime=mime):
                self.http.serve("/app.js", code, mime)
                report = self.measure(code=1)
                self.assertIn("desktop.first.ready_timeout", report["errors"])
                self.assertIsNone(report["visits"]["desktop"]["first"]["ready_ms"])
                self.assertGreater(report["visits"]["desktop"]["first"]["transfer_bytes"], 0)
                if mime == "text/javascript":
                    self.assertIn("desktop.first.script.404", report["errors"])

    def test_action_and_transfer_budget(self):
        self.http.serve("/app.js", self.module, "text/javascript")
        action = ("--click", "button", "--outcome", "p")
        baseline = self.measure(*action)
        for visit in baseline["visits"]["desktop"].values():
            self.assertGreaterEqual(visit["interaction_ms"], 0)
            self.assertEqual(visit["ranges"]["ready_ms"]["count"], 1)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "before.json"
            path.write_text(json.dumps(baseline))
            comparison = (*action, "--baseline", str(path), "--max-extra-bytes", "256", "--enforce")
            self.assertTrue(self.measure(*comparison)["budget"]["complete"])
            self.http.serve("/app.js", self.module + " " * 4096, "text/javascript", X_Plain="1")
            report = self.measure(*comparison, code=1)
            self.assertEqual(report["issue"], "budget_exceeded")
            self.assertGreater(report["changes"]["desktop"]["first"]["bytes_by_type"]["script"]["change"], 4000)
