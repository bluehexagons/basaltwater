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

    def check(self, steps, code=0):
        plan = {"version": 1, "cases": [{"name": "start", "ready": "button", "steps": steps}]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "check.json"
            path.write_text(json.dumps(plan))
            result = subprocess.run([sys.executable, "basaltwater.py", "agent", "browser", "check-page",
                                     self.http.url, "--plan", str(path), "--wait", "2"],
                                    capture_output=True, timeout=45, text=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertNotIn(self.http.url, result.stdout)
        self.assertNotIn("private", result.stdout)
        return json.loads(result.stdout)

    def test_page_check_keyboard_and_click(self):
        self.http.serve("/", '<!doctype html><html lang="en"><title>Example</title>'
                        '<button id="private" onclick="document.querySelector(\'p\').hidden = false">Show</button>'
                        '<p hidden>Done</p>')
        for steps in ([{"press": "Tab", "focused": "#private"}, {"press": "Enter", "visible": "p"}],
                      [{"click": "#private", "visible": "p"}]):
            report = self.check(steps)
            self.assertEqual([row["width"] for row in report["runs"]], [320, 1280])
            self.assertTrue(all(row["checks"] == len(steps) + 1 for row in report["runs"]))

    def test_page_findings_show_width_and_first_failing_step(self):
        self.http.serve("/", '<!doctype html><button onclick="document.querySelector(\'div\').hidden=false"></button>'
                        '<div hidden style="width:500px"><img width="8" height="8"><i id="private"></i>'
                        '<i id="private"></i></div>')
        report = self.check([{"click": "button", "visible": "div"},
                             {"click": "button", "visible": "div"}], code=1)
        self.assertEqual(report["errors"], {"missing_title": 2, "missing_language": 2, "unnamed_control": 2,
                                             "horizontal_overflow": 1, "duplicate_id": 2, "missing_image_text": 2,
                                             "outcome_already_met": 2})
        first = report["runs"][0]
        self.assertIn({"step": 1, "count": 1, "issue": "horizontal_overflow"}, first["findings"])
        self.assertGreater(first["overflow_px"], 0)
        self.assertEqual(first["steps_completed"], 1)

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
