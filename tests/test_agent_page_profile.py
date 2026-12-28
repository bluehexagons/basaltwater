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
               "largest_paint_ms": largest, "layout_shift": 0.0125, "samples": 3, "bytes_by_type": {"script": requests * 1000}}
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

    def check_page(self, *options, code=2):
        args = self.parser.parse_args(["browser", "check-page", "https://example.test/", "--context", "project",
                                       "--project", "/project", *options])
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(run_browser_command(args), code)
        return json.loads(output.getvalue())

    def test_page_checks_use_validated_case_selection_and_stdin(self):
        chosen = {"name": "choose", "ready": "#private", "steps": [{"press": "Tab", "focused": "#item"}]}
        plan = {"version": 1, "cases": [chosen, {"name": "cancel", "ready": "body"}]}
        self.run.return_value = subprocess.CompletedProcess([], 0, '{"runs":[],"errors":{}}')
        report = self.check_page("--build", "abc", "--plan", self.save(plan), "--case", "choose", code=0)
        self.assertEqual(report["kind"], "page_check")
        self.assertEqual(report["build"], "abc")
        sent = json.loads(self.run.call_args.kwargs["input_data"])
        self.assertEqual(sent["cases"], [chosen])
        self.assertEqual(sent["widths"], [320, 1280])
        self.assertNotIn("#private", str(self.run.call_args.args) + str(report))
        self.check_page("--ready", "main", code=0)
        self.assertEqual(json.loads(self.run.call_args.kwargs["input_data"])["cases"][0]["ready"], "main")

    def test_bad_plans_never_launch_a_browser(self):
        case = {"name": "page", "ready": "body"}
        valid = {"version": 1, "cases": [case]}
        for plan in ([], {}, valid | {"version": True}, valid | {"script": "evil"},
                     valid | {"widths": [320, 320]}, valid | {"widths": [True]},
                     valid | {"cases": [case, case]}, valid | {"cases": [case | {"ready": ""}]},
                     valid | {"cases": [case | {"steps": [{"click": "a"}]}]},
                     valid | {"cases": [case | {"steps": [{"press": "KeyA", "visible": "a"}]}]},
                     valid | {"cases": [case | {"name": str(i)} for i in range(7)]}):
            self.assertEqual(self.check_page("--plan", self.save(plan))["issue"], "invalid_input")
        for flags in (("--ready", " "), ("--case", "x"), ("--wait", "16"), ("--build", "/path"),
                      ("--plan", self.save(valid), "--case", "absent")):
            self.assertEqual(self.check_page(*flags)["issue"], "invalid_input")
        self.runtime.assert_not_called()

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

    def test_unhealthy_or_mismatched_baseline_never_runs(self):
        failed = self.measure(code=1, errors={"phone.first.exception": 1})
        healthy = self.measure("--ready", "#loaded")
        self.run.reset_mock()
        for previous in (failed, healthy):
            result = self.measure("--baseline", self.save(previous), code=2)
            self.assertEqual(result["issue"], "invalid_input")
        self.run.assert_not_called()

    def test_limits_are_advisory_until_enforced_and_require_matching_visits(self):
        baseline = self.measure("--build", "old", visits=_visits(2, 300))
        flags = ("--baseline", self.save(baseline), "--screen", "phone", "--max-extra-bytes", "999")
        result = self.measure(*flags, visits=_visits(3, 300))
        self.assertEqual(result["baseline_build"], "old")
        self.assertEqual(result["changes"]["phone"]["first"]["bytes_by_type"]["script"]["change"], 1000)
        self.assertEqual(len(result["budget"]["exceeded"]), 2)
        self.assertTrue(self.measure(*flags, "--enforce")["ok"])
        self.assertEqual(self.measure(*flags, "--enforce", visits=_visits(3, 300), code=1)["issue"], "budget_exceeded")
        for extra in (("--screen", "desktop"), ("--runs", "1")):
            result = self.measure(*flags, "--enforce", *extra, code=1)
            self.assertEqual(result["issue"], "incomplete_comparison")
        baseline["browser_version"] = "other"
        result = self.measure(*flags, "--enforce", "--baseline", self.save(baseline), code=1)
        self.assertFalse(result["comparable"])
        self.assertFalse(result["changes"]["phone"]["first"])

    def test_a_partial_readiness_sample_cannot_pass_a_transfer_limit(self):
        visits = _visits(2, 300)
        for sample in visits["phone"].values():
            sample.update(ready_ms=150, ranges={"requests": {"count": 3}, "ready_ms": {"count": 3}})
        options = ("--ready", "#loaded", "--screen", "phone")
        baseline = self.measure(*options, visits=visits)
        baseline["visits"]["phone"]["first"]["ranges"]["ready_ms"]["count"] = 2
        report = self.measure(*options, "--baseline", self.save(baseline), "--max-extra-requests", "0",
                              "--enforce", visits=visits, code=1)
        self.assertEqual(report["issue"], "incomplete_comparison")
        self.assertIn("phone.first.ready_ms", report["unmeasured"])
        self.assertIn("ready_ms", report["changes"]["phone"]["repeat"])

    def test_actions_and_limits_are_explicit_and_bounded(self):
        for invalid in (("--wait", "31"), ("--click", "button"), ("--outcome", "#result"),
                        ("--scenario", "https://example.test"), ("--max-extra-requests", "0"), ("--enforce",)):
            self.measure(*invalid, code=2)
        self.run.assert_not_called()
        result = self.measure("--ready", "#loaded", "--click", "#open", "--outcome", "#result", "--wait", "2")
        self.assertNotIn("#result", json.dumps(result))
        self.assertEqual(json.loads(self.run.call_args.kwargs["input_data"])["timeout"], 2000)

    def test_page_errors_keep_the_measurements(self):
        report = self.measure(code=1, errors={"phone.first.script.404": 1})
        self.assertEqual(report["issue"], "page_check_failed")
        self.assertIn("phone", report["visits"])
