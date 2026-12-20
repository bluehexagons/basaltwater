"""Standalone PR observation with disposable state and simulated GitHub responses."""

from __future__ import annotations

from contextlib import redirect_stdout
import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "common/agent_skills/basaltwater-pull-requests/scripts/pr_watch.py"
spec = importlib.util.spec_from_file_location("pr_watch", SCRIPT)
watcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watcher)


class WatchTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.home / "state"
        self.head = "a" * 40
        self.base = "b" * 40
        self.branch = "main"
        self.pr = dict(state="open", merged=False, draft=False, user=dict(login="writer"), mergeable_state="clean")
        self.checks = [dict(id=1, name="tests", status="completed", conclusion="success", app=dict(id=8))]
        self.statuses = [dict(id=2, context="deploy", state="success")]
        self.rules = [dict(type="required_status_checks",
                           parameters=dict(required_status_checks=[dict(context="tests", integration_id=8)]))]
        self.comments, self.reviews, self.threads = [], [], []
        self.behind = 0
        self.remaining = 500
        self.graph = dict(reviewDecision="APPROVED", mergeStateStatus="CLEAN",
                          isInMergeQueue=False, autoMergeRequest=None,
                          baseRef=dict(branchProtectionRule=dict(requiresStatusChecks=True,
                                       requiredStatusChecks=[dict(context="deploy", app=None)])))
        self.api = self.enterContext(patch.object(watcher, "gh", side_effect=self.response))
        self.sleep = self.enterContext(patch.object(watcher.time, "sleep"))

    def response(self, host, deadline, endpoint, *fields):
        if endpoint == "user":
            return dict(login="viewer")
        if endpoint == "graphql":
            pr = dict(**self.graph, headRefOid=self.head, baseRefOid=self.base, baseRefName=self.branch,
                      reviewThreads=dict(nodes=self.threads, pageInfo=dict(hasNextPage=False)))
            return dict(data=dict(rateLimit=dict(remaining=self.remaining), repository=dict(pullRequest=pr)))
        route = endpoint.removeprefix("repos/owner/project/").split("?")[0]
        return {
            "pulls/7": dict(**self.pr, head=dict(sha=self.head), base=dict(sha=self.base, ref=self.branch)),
            f"rules/branches/{self.branch}": self.rules,
            "branches/main": dict(protected=True),
            "branches/main/protection": dict(required_status_checks=dict(contexts=["deploy"])),
            f"commits/{self.head}/check-runs": dict(check_runs=[{"head_sha": self.head, **c} for c in self.checks],
                                                    total_count=len(self.checks)),
            f"commits/{self.head}/status": dict(sha=self.head, statuses=self.statuses, total_count=len(self.statuses)),
            f"compare/{self.base}...{self.head}": dict(behind_by=self.behind),
            "pulls/7/reviews": self.reviews,
            "pulls/7/comments": [],
            "issues/7/comments": self.comments,
        }[route]

    def invoke(self, command="snapshot", *options, code=0):
        output = io.StringIO()
        with redirect_stdout(output):
            actual = watcher.main([command, "7", "--repo", "Owner/Project", "--state-dir", str(self.root),
                                   "--json", *options])
        lines = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(actual, code, lines)
        self.assertEqual(lines[-1]["ok"], code == 0)
        self.assertEqual(lines[-1]["kind"], "result")
        self.assertEqual(lines[-1]["schema_version"], 1)
        if command != "watch":
            self.assertEqual(len(lines), 1)
        self.events = lines[:-1]
        return lines[-1]

    def test_read_only_commands_and_author_takeover(self):
        self.assertTrue(self.invoke()["ready"])
        self.assertTrue(self.invoke("gate", "--when", "ready")["stable"])
        self.assertFalse(self.root.exists())
        self.assertFalse(self.invoke("gate", "--when", "any-change", code=1)["events"])
        self.invoke("snapshot", "--advance-state")
        baseline = next(self.root.glob("*.json"))
        if os.name != "nt":
            self.assertEqual(baseline.stat().st_mode & 0o777, 0o600)
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.root.iterdir()}
        self.comments.append(dict(id=1, user=dict(login="viewer"), body="test"))
        self.invoke("gate", "--when", "any-change", code=1)
        self.comments.append(dict(id=2, user=dict(login="writer"), body="private\n\x1b[31m"))
        for _ in range(2):
            result = self.invoke("gate", "--when", "any-change")
            self.assertEqual(result["events"], ["comments"])
            self.assertNotIn("private", str(result))
        self.assertEqual(before, {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.root.iterdir()})
        with patch.object(watcher.time, "time", return_value=watcher.time.time() + watcher.FRESH + 1):
            self.assertEqual(self.invoke("gate", "--when", "any-change", code=1)["events"], [])

    def test_stale_checks_cannot_count_toward_readiness(self):
        self.checks[0]["head_sha"] = "d" * 40
        self.assertEqual(self.invoke("gate", "--when", "ready", code=1)["issue"], "revision_changed")

    def test_requirements_and_duplicate_results(self):
        self.checks.append(dict(self.checks[0], conclusion="failure"))
        self.assertEqual(self.invoke("watch", code=1)["checks"]["failed"], ["tests"])
        self.checks = [dict(self.checks[0], app=dict(id=2))]
        self.assertEqual(self.invoke()["checks"]["missing"], ["tests"])
        self.checks = []
        self.statuses = []
        self.assertEqual(self.invoke("gate", "--when", "green", "--allow-no-checks", code=1)
                         ["checks"]["missing"], ["deploy", "tests"])
        self.rules = []
        self.graph["baseRef"]["branchProtectionRule"] = None
        self.assertFalse(self.invoke()["green"])
        self.assertTrue(self.invoke("gate", "--when", "green", "--allow-no-checks")["green"])

    def test_rate_reserve_and_rest_keep_threads_unknown_and_legacy_failures(self):
        self.remaining = 5
        result = self.invoke("gate", "--when", "ready", code=1)
        self.assertIsNone(result["unresolved_threads"])
        self.assertTrue(result["green"])
        self.invoke("snapshot", "--transport", "graphql", code=1)
        self.statuses[0]["state"] = "error"
        rest = self.invoke("gate", "--when", "green", "--transport", "rest", code=1)
        self.assertEqual(rest["checks"]["failed"], ["deploy"])

    def test_partial_or_unknown_data_never_opens_ready_gate(self):
        self.comments = [dict(id=i, user=dict(login="writer")) for i in range(100)]
        self.assertTrue(self.invoke("gate", "--when", "ready", code=1)["truncated"])
        self.comments = []
        with patch.object(watcher.GitHub, "requirements", side_effect=watcher.Failure("unavailable", "403")):
            self.assertIn("unknown_requirements", self.invoke("gate", "--when", "ready", code=1)["blockers"])
            self.assertFalse(self.invoke()["required_checks_known"])
        self.behind = 3
        self.assertIn("behind", self.invoke("gate", "--when", "ready", code=1)["blockers"])
        self.assertTrue(self.invoke("gate", "--when", "actionable")["actionable"])
        self.behind = 0
        self.threads = [dict(id="one", isResolved=False)]
        self.assertEqual(self.invoke("watch", code=1)["unresolved_threads"], 1)
        self.threads = []
        self.pr["draft"] = True
        self.assertIn("draft", self.invoke("gate", "--when", "ready", code=1)["blockers"])

    def test_bot_approval_must_cover_current_head(self):
        self.reviews = [dict(id=3, state="APPROVED", commit_id="c"*40, user=dict(login="judge[bot]"))]
        opts = ("--when", "ready", "--require-bot", "judge[bot]")
        self.invoke("gate", *opts, code=1)
        self.reviews[0]["commit_id"] = self.head
        self.invoke("gate", *opts)
        self.reviews.append(dict(self.reviews[0], id=4, state="CHANGES_REQUESTED"))
        self.invoke("gate", *opts, code=1)

    def test_automatic_landing_needs_attention_even_with_green_ci(self):
        self.invoke("snapshot", "--advance-state")
        for key, value, blocker in (("autoMergeRequest", {"enabledAt": "time"}, "auto_merge"),
                                    ("isInMergeQueue", True, "merge_queue")):
            with self.subTest(key=key), patch.dict(self.graph, {key: value}):
                result = self.invoke("gate", "--when", "ready", code=1)
                self.assertTrue(result["green"])
                self.assertFalse(result["ready"])
                self.assertIn(blocker, result["blockers"])
                self.assertEqual(result["events"], ["landing"])
                self.assertTrue(self.invoke("gate")["actionable"])
                self.invoke("gate", "--when", "green")
        self.assertIn("unknown_landing", self.invoke("snapshot", "--transport", "rest")["blockers"])
        self.pr["auto_merge"] = {"enabled_by": "writer"}
        self.assertEqual(self.invoke("gate", code=1)["issue"], "revision_changed")

    def test_change_detection_includes_identity_policy_and_thread_resolution(self):
        self.threads = [dict(id="one", isResolved=False), dict(id="two", isResolved=True)]
        self.invoke("snapshot", "--advance-state")
        self.threads.reverse()
        self.invoke("gate", "--when", "any-change", code=1)
        self.threads[0]["isResolved"], self.threads[1]["isResolved"] = False, True
        self.branch = "release"
        self.checks[0]["id"] += 1
        self.rules = []
        self.graph["mergeStateStatus"] = "BLOCKED"
        result = self.invoke("gate", "--when", "any-change")
        self.assertEqual(result["events"], ["base_ref", "checks", "merge_state", "requirements", "threads"])
        self.assertEqual(result["pr"]["base_ref"], "release")
        self.assertEqual(result["unresolved_threads"], 1)
        self.assertFalse(result["baseline_advanced"])

    def test_truncated_read_preserves_prior_baseline(self):
        self.assertTrue(self.invoke("snapshot", "--advance-state")["baseline_advanced"])
        self.comments = [dict(id=i, user=dict(login="writer")) for i in range(100)]
        result = self.invoke("snapshot", "--advance-state")
        self.assertTrue(result["truncated"])
        self.assertFalse(result["baseline_advanced"])
        self.comments = self.comments[:1]
        self.assertEqual(self.invoke("gate", "--when", "any-change")["events"], ["comments"])

    def test_rest_fallback_preserves_known_threads_and_old_format_expires(self):
        self.invoke("snapshot", "--advance-state")
        path = next(self.root.glob("*.json"))
        baseline = path.read_bytes()
        self.remaining = 5
        self.assertFalse(self.invoke("snapshot", "--advance-state")["baseline_advanced"])
        self.assertEqual(path.read_bytes(), baseline)
        self.remaining = 500
        self.threads = [dict(id="one", isResolved=True)]
        self.assertEqual(self.invoke("gate", "--when", "any-change")["events"], ["threads"])
        path.write_text(json.dumps(dict(json.loads(baseline), version=1)))
        self.assertFalse(self.invoke("gate", "--when", "any-change", code=1)["baseline_available"])

    def test_plain_gate_explains_missing_baseline_and_safe_blockers(self):
        output = io.StringIO()
        args = ["gate", "7", "--repo", "Owner/Project", "--state-dir", str(self.root)]
        with redirect_stdout(output):
            self.assertEqual(watcher.main([*args, "--when", "any-change"]), 1)
            self.graph["isInMergeQueue"] = True
            self.checks = [dict(self.checks[0], name="private\n\x1b[31m")]
            self.assertEqual(watcher.main([*args, "--when", "ready"]), 1)
        self.assertIn("snapshot --advance-state", output.getvalue())
        self.assertIn("missing, merge_queue", output.getvalue())
        self.assertNotIn("private", output.getvalue())

    def test_one_shot_stops_after_one_confirmation_on_drift(self):
        def push(_):
            self.head = "e" * 40

        self.sleep.side_effect = push
        result = self.invoke("gate", "--when", "ready", code=1)
        self.sleep.assert_called_once()
        self.assertFalse(result["green"])
        self.assertFalse(result["ready"])
        self.assertIn("unstable", result["blockers"])
        self.assertTrue(self.invoke("gate", "--when", "ready")["ready"])

    def test_retarget_during_read_rejects_checks_for_original_branch(self):
        def retarget(host, deadline, endpoint, *fields):
            if "/compare/" in endpoint:
                self.branch = "release"
            return self.response(host, deadline, endpoint, *fields)

        self.api.side_effect = retarget
        self.assertEqual(self.invoke("gate", code=1)["issue"], "revision_changed")

    def test_watch_stability_resets_after_a_push_and_events_are_real(self):
        def push(_):
            self.head = "d" * 40
        self.sleep.side_effect = push
        self.assertTrue(self.invoke("watch")["ready"])
        self.assertEqual(self.sleep.call_count, 2)
        self.assertEqual([line["events"] for line in self.events], [["head"]])
        self.pr.update(merged=True, state="closed")
        self.assertEqual(self.invoke("watch")["outcome"], "merged")
        self.invoke("gate", "--when", "ready", code=1)

    def test_lock_contention_and_unsafe_paths(self):
        path = self.root / (watcher.digest(["github.com", "owner/project", 7]) + ".json")
        with watcher.writer(path):
            self.assertEqual(self.invoke("watch", code=2)["issue"], "already_watched")
            self.invoke("snapshot", "--advance-state", code=2)
            self.api.assert_not_called()
            self.invoke("gate", "--when", "green")
        if os.name == "nt":
            return  # Symlink creation can require administrator rights.
        path.symlink_to(self.home / "outside")
        self.assertEqual(self.invoke("snapshot", "--advance-state", code=1)["issue"], "unsafe_state")

    def test_invalid_inputs_never_create_state_or_call_gh(self):
        for flag, value in [("--host", "../host"), ("--repo", "a/.."), ("--interval", "0"),
                            ("--timeout", "-1"), ("--state-dir", "relative")]:
            self.invoke("watch", flag, value, code=2)
        self.api.assert_not_called()
        self.assertFalse(self.root.exists())

    def test_unavailable_comparison_and_head_change_during_read(self):
        def changed(host, deadline, endpoint, *fields):
            if "/compare/" in endpoint:
                raise watcher.Failure("unavailable", "history unavailable")
            return self.response(host, deadline, endpoint, *fields)

        self.api.side_effect = changed
        result = self.invoke("gate", "--when", "ready", code=1)
        self.assertIsNone(result["behind_by"])
        self.assertIn("unknown_base", result["blockers"])

        def push(host, deadline, endpoint, *fields):
            if endpoint == "graphql":
                self.head = "e" * 40
            return self.response(host, deadline, endpoint, *fields)

        self.api.side_effect = push
        self.assertEqual(self.invoke("gate", code=1)["issue"], "revision_changed")
        self.assertFalse(self.root.exists())

    def test_deadline_and_interruption(self):
        with patch.object(watcher.time, "monotonic", side_effect=[10, 12]):
            self.assertEqual(self.invoke("watch", "--timeout", "1", code=124)["issue"], "wait_timeout")
        with patch.object(watcher.time, "monotonic", side_effect=[10, 12]):
            self.assertEqual(self.invoke("gate", "--timeout", "1", code=1)["issue"], "wait_timeout")
        self.api.side_effect = KeyboardInterrupt
        self.invoke("watch", code=130)
        self.api.side_effect = watcher.Failure("auth_required", "Login required")
        self.assertEqual(self.invoke("gate", code=1)["issue"], "auth_required")

    @unittest.skipIf(os.name == "nt", "POSIX executable fixture")
    def test_public_commands_use_only_read_routes_and_bound_output(self):
        # Exercise actual subprocess argv and output framing without a live forge.
        executable = self.home / "gh"
        executable.write_text("""#!/usr/bin/env python3
import json
import os
import sys
assert os.environ["GH_HOST"] == "git.example.test"
assert sys.argv[1:4] == ["api", "--hostname", "git.example.test"]
route = sys.argv[4].split("?")[0]
assert len(sys.argv) == 5
if os.getenv("OVERSIZE"):
    print("sensitive" * 500000)
    sys.exit(1)
if route == "user":
    reply = {"login": "owner"}
elif route == "repos/example/widget/pulls/7":
    reply = dict(head=dict(sha="a"*40), base=dict(sha="b"*40, ref="main"),
                 user=dict(login="writer"), merged=False, state="closed", draft=False)
else:
    raise ValueError
print(json.dumps(reply))
""")
        executable.chmod(0o700)
        env = dict(os.environ, PATH=str(self.home) + os.pathsep + os.environ["PATH"])
        for command, expected in (("snapshot", 0), ("gate", 0), ("watch", 1), ("oversize", 1)):
            if command == "oversize":
                env["OVERSIZE"] = "1"
                command = "snapshot"
            result = subprocess.run([sys.executable, "-I", str(SCRIPT), command, "7", "--host", "git.example.test",
                                     "--repo", "example/widget", "--state-dir", str(self.root), "--json"],
                                    cwd=self.home, env=env, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, expected, result)
            self.assertEqual(result.stderr, b"")
            self.assertNotIn(b"sensitive", result.stdout)
            reply = json.loads(result.stdout)
            if "OVERSIZE" in env:
                self.assertEqual(reply["issue"], "response_too_large")
            else:
                self.assertEqual(reply["pr"]["state"], "closed")
