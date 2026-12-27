"""Page measurement compares saved reports without trusting their contents."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from io import StringIO
import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from lib.agent.browser import add_browser_parser, run_browser_command
from lib.agent.page_profile import _MEASUREMENT_VERSION


def _visits(requests, largest):
    metrics = {"requests": requests, "transfer_bytes": requests * 1000, "first_paint_ms": 100,
               "largest_paint_ms": largest, "layout_shift": 0.0125, "bytes_by_type": {}}
    return {"phone": {"first": metrics, "repeat": metrics}}


class PageMeasurementTests(unittest.TestCase):
    def setUp(self):
        self.parser = argparse.ArgumentParser()
        add_browser_parser(self.parser.add_subparsers())
        self.run = self.enterContext(patch("lib.agent.game_profile.run_captured"))
        self.runtime = self.enterContext(patch("lib.agent.browser._runtime", return_value={
            "module": "/project/node_modules/playwright", "version": "1.2.3", "root": "/project"}))
        self.enterContext(patch("lib.agent.browser.browser_node", return_value="/usr/bin/node"))
        self.directory = self.enterContext(tempfile.TemporaryDirectory())

    def measure(self, *options, code=0, visits=None, errors=None):
        report = {"visits": visits or _visits(2, None), "errors": errors or {}, "latency_ms": 0, "browser_version": "1"}
        self.run.return_value = subprocess.CompletedProcess([], 0, json.dumps(report))
        args = self.parser.parse_args(["browser", "measure-page", "https://example.test/", "--context", "project",
                                       "--project", "/project", *options])
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(run_browser_command(args), code)
        return json.loads(output.getvalue())

    def save(self, report):
        path = os.path.join(self.directory, f"{len(os.listdir(self.directory))}.json")
        with open(path, "w", encoding="utf-8") as stream:
            json.dump(report, stream)
        return path

    def test_options_reach_the_browser_through_stdin(self):
        report = self.measure("--screen", "phone", "--runs", "5", "--latency", "75")
        self.assertTrue(report["ok"])
        self.assertEqual(report["playwright_version"], "1.2.3")
        self.assertEqual(json.loads(self.run.call_args.kwargs["input_data"]),
                         {"url": "https://example.test/", "runs": 5, "latency": 75, "screens": ["phone"]})
        self.assertNotIn("https://example.test/", str(self.run.call_args.args))

    def test_reject_invalid_options_before_starting_a_browser(self):
        for options in (("--runs", "0"), ("--runs", "10"), ("--latency", "-1"), ("--latency", "2001"),
                        ("--baseline", os.path.join(self.directory, "missing.json"))):
            self.assertEqual(self.measure(*options, code=2)["issue"], "invalid_input", options)
        for baseline, reason in (([], "not a saved"), ({"visits": {}}, "not a saved"),
                                 ({"schema_version": 1, "visits": []}, "not a saved"),
                                 ({"schema_version": 1, "visits": {"phone": 1}, "latency_ms": 0}, "not a saved"),
                                 ({"schema_version": 1, "visits": {"phone": {"first": 1}}, "latency_ms": 0}, "not a saved"),
                                 ({"schema_version": 1, "visits": {}, "latency_ms": 0}, "Repeat the baseline"),
                                 ({"schema_version": 1, "measurement_version": _MEASUREMENT_VERSION,
                                   "visits": {}, "latency_ms": 50}, "same --latency")):
            self.assertIn(reason, self.measure("--baseline", self.save(baseline), code=2)["error"], baseline)
        self.run.assert_not_called()

    def test_reject_invalid_baseline_metrics_before_starting_a_browser(self):
        for value in (True, -1, "4", float("nan"), float("inf"), 10**500):
            baseline = {"schema_version": 1, "measurement_version": _MEASUREMENT_VERSION, "latency_ms": 0,
                        "visits": {"phone": {"first": {"requests": value}}}}
            report = self.measure("--baseline", self.save(baseline), code=2)
            self.assertEqual(report["issue"], "invalid_input")
            self.assertRegex(report["error"], "invalid metric|non-finite number")
        self.run.assert_not_called()

    def test_changes_cover_only_metrics_measured_both_times(self):
        before = self.measure(visits=_visits(18, 300))
        report = self.measure("--baseline", self.save(before))
        changes = report["changes"]["phone"]["repeat"]
        self.assertEqual(changes["requests"], {"before": 18, "after": 2, "change": -16})
        self.assertEqual(changes["layout_shift"]["change"], 0)
        self.assertNotIn("largest_paint_ms", changes)
        self.assertTrue(report["same_browser"])
        # A screen missing from the baseline has nothing to compare.
        del before["visits"]["phone"]
        self.assertEqual(self.measure("--baseline", self.save(before))["changes"]["phone"]["first"], {})

    def test_page_errors_keep_the_measurements(self):
        report = self.measure(code=1, errors={"phone.first.script.404": 1})
        self.assertEqual(report["issue"], "page_check_failed")
        self.assertIn("phone", report["visits"])
