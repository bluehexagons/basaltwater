"""Publisher admission, routing, receipts and failure recovery."""

from __future__ import annotations

import json
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from lib.publishing.workflow import Publishing
from lib.publishing.rollouts import archive_group, import_github_group, removal_review
from lib.publishing.runners import LEASE, RunnerError, dispatch_waiting, operate, pool_for, revision, route_state
from lib.publishing.store import PublishingBusy, digest, file_lock
from lib.publishing.worker import work


def runner(key):
    return {"id": key, "name": f"builder-{key}", "os": "Linux", "busy": False, "status": "online",
            "labels": [{"type": "read-only", "name": "self-hosted"}, {"type": "custom", "name": "linux-ci"},
                       {"type": "custom", "name": f"export-{key}"}]}


class PublishingRunnerTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.manager = Publishing(directory.name)
        self.group = import_github_group(self.manager, "example/game", 44, True)
        self.key = self.group["id"]
        self.repo = {"id": 44, "full_name": "Example/Game", "private": True, "default_branch": "main"}
        self.runners = [runner(1), runner(2)]
        self.runs = []
        self.workflow = {"path": ".github/workflows/export.yml", "state": "active"}
        self.enterContext(patch("lib.publishing.runners._github_token", return_value="fixture"))
        self.enterContext(patch("lib.publishing.runners._metadata", side_effect=self.read))
        self.https = self.enterContext(patch("lib.publishing.runners.http.client.HTTPSConnection"))
        self.response = self.https.return_value.getresponse.return_value
        self.response.status = 200
        self.response.read.return_value = b'{"workflow_run_id": 77}'

    def read(self, path, token, *, timeout):
        self.assertEqual(token, "fixture")
        return {"/repos/example/game": self.repo,
                "/repos/example/game/actions/workflows/export.yml": self.workflow,
                "/repos/example/game/actions/workflows/mac.yml": {"path": ".github/workflows/mac.yml", "state": "active"},
                "/repos/example/game/actions/runners?per_page=100": {"total_count": 2, "runners": self.runners},
                "/repos/example/game/actions/runs?event=workflow_dispatch&per_page=100": {"workflow_runs": self.runs},
                "/repos/example/game/actions/runs/77": {"id": 77, "status": "completed", "conclusion": "success"}}[path]

    def pool(self):
        with self.manager.store.transaction() as db:
            return pool_for(db, self.key)

    def submit(self, action, **fields):
        values = {"group": self.key, "revision": revision(self.group, self.pool()), **fields}
        operate(self.manager, "runner-" + action, values, "operator")

    def register(self):
        self.submit("refresh")
        for key in (1, 2):
            self.submit("register", choice=f"{key}:export-{key}", workflow="export.yml")

    def build(self, version="v1", **kw):
        self.submit("build", workflow="export.yml", version=version, **kw)

    def test_distribute_and_track_exact_dispatch(self):
        self.register()
        previous = revision(self.group, self.pool())
        self.build()
        self.https.assert_called_once_with("api.github.com", timeout=8)
        request = self.https.return_value.request
        self.assertEqual(request.call_args.args, ("POST", "/repos/example/game/actions/workflows/export.yml/dispatches"))
        self.assertEqual(json.loads(request.call_args.kwargs["body"]),
                         {"ref": "main", "inputs": {"runner_label": "export-1", "version": "v1"}})
        self.assertEqual(self.pool()["jobs"][0]["run"], 77)
        with self.assertRaisesRegex(RunnerError, "changed"):
            self.build(revision=previous)
        with self.assertRaisesRegex(RunnerError, "open request"):
            self.build()
        self.assertEqual(request.call_count, 1)
        self.runs = [{"id": 77, "status": "in_progress"}]
        self.response.read.return_value = b'{"workflow_run_id": 78}'
        self.build("v2")
        self.assertEqual([j["runner"] for j in self.pool()["jobs"]], [2, 1])
        self.assertEqual(self.pool()["jobs"][1]["state"], "running")
        self.build("v3")
        self.assertEqual(self.pool()["jobs"][0]["state"], "waiting")
        self.submit("check", job=self.pool()["jobs"][2]["id"])
        self.assertEqual(self.pool()["jobs"][2]["state"], "passed")
        self.assertNotIn("fixture", json.dumps(self.pool()))
        self.assertIsNone(removal_review(self.manager, self.key))

    def test_idle_rotation_busy_offline_and_changed_labels(self):
        self.register()
        self.build()
        self.runs = [{"id": 77, "status": "completed", "conclusion": "success"}]
        self.response.read.return_value = b'{"workflow_run_id": 78}'
        self.build("v2")
        self.assertEqual(self.pool()["jobs"][0]["runner"], 2)
        self.runners[0]["busy"] = True
        self.runners[1]["status"] = "offline"
        self.runs = [{"id": 78, "status": "completed", "conclusion": "failure"}]
        self.build("v3")
        self.assertEqual(self.pool()["jobs"][1]["state"], "failed")
        self.runners[0]["busy"] = False
        self.runners[1]["labels"].append({"name": "EXPORT-1", "type": "custom"})
        self.submit("refresh")
        pool = self.pool()
        self.assertEqual(route_state(pool, pool["routes"][0]), "unavailable")
        self.assertEqual(self.https.call_count, 2)

    def waiting(self):
        self.register()
        for item in self.runners:
            item["busy"] = True
        self.build()
        self.https.assert_not_called()

    def retry(self):
        with patch("lib.publishing.runners.now", return_value=self.pool()["next_at"] + 1):
            dispatch_waiting(self.manager)

    def test_tick_recovers_oldest_first_after_restart_and_stops_when_empty(self):
        self.waiting()
        self.build("v2")
        self.manager = Publishing(str(self.manager.home))
        with patch.object(self.manager, "start_worker") as start:
            self.manager.tick()
            start.assert_not_called()
            with patch("lib.publishing.workflow.now", return_value=self.pool()["next_at"]):
                self.manager.tick()
            start.assert_called_once_with(queue="runners")
            start.reset_mock()
            self.runners[0]["busy"] = False
            self.runners[1]["busy"] = False
            self.build("v3")
            self.https.assert_not_called()
            with file_lock(self.manager.store.root / LEASE):
                self.manager.tick()
                start.assert_not_called()
            with file_lock(self.manager.store.root / f"runners-{self.key}.lock"):
                dispatch_waiting(self.manager)
                self.https.assert_not_called()
            with patch("lib.publishing.worker.os.geteuid", return_value=0):
                with self.assertRaisesRegex(RuntimeError, "non-root"):
                    work(self.manager, queue="runners")
            self.https.assert_not_called()
            with patch("lib.publishing.worker.os.geteuid", return_value=1000):
                work(self.manager, queue="runners")
            self.assertEqual([j["state"] for j in self.pool()["jobs"]], ["waiting", "waiting", "queued"])
            self.runs = [{"id": 77, "status": "in_progress"}]
            self.response.read.return_value = b'{"workflow_run_id": 78}'
            self.retry()
            self.assertEqual([j["runner"] for j in self.pool()["jobs"]], [None, 2, 1])
            # The first run fell outside the recent page. Its exact check frees host 1.
            self.runs = [{"id": 78, "status": "in_progress"}]
            self.response.read.return_value = b'{"workflow_run_id": 79}'
            self.retry()
            self.assertEqual([j["state"] for j in self.pool()["jobs"]], ["queued", "running", "passed"])
            self.assertNotIn("next_at", self.pool())
            self.manager.tick()
            start.assert_not_called()
            self.assertEqual(self.https.call_count, 3)

    def test_cancel_duplicate_and_registration_guards(self):
        self.waiting()
        with self.assertRaisesRegex(RunnerError, "open request"):
            self.build()
        with self.assertRaisesRegex(RunnerError, "Register"):
            self.submit("build", workflow="missing.yml", version="v1")
        self.submit("remove", route=self.pool()["routes"][0]["id"])
        with self.assertRaisesRegex(RunnerError, "last one"):
            self.submit("remove", route=self.pool()["routes"][0]["id"])
        before = revision(self.group, self.pool())
        self.retry()
        job = self.pool()["jobs"][0]["id"]
        with self.assertRaises(RunnerError):
            self.submit("release", job=job, confirmation="yes")
        self.submit("cancel", job=job, revision=before)
        self.assertEqual(self.pool()["jobs"][0]["cancelled_by"], "operator")
        self.assertNotIn("next_at", self.pool())
        self.runners[1]["busy"] = False
        dispatch_waiting(self.manager)
        self.https.assert_not_called()
        self.build()
        with self.assertRaisesRegex(RunnerError, "still waiting"):
            self.submit("cancel", job=self.pool()["jobs"][0]["id"])

    def test_backoff_privacy_archive_and_branch_changes(self):
        self.waiting()
        self.runners[0]["busy"] = False
        archive_group(self.manager, self.key, digest(self.group), archived=True)
        self.retry()
        archive_group(self.manager, self.key, digest({**self.group, "archived": True}), archived=False)
        with patch("lib.publishing.runners._metadata", side_effect=TimeoutError("private diagnostic")):
            for delay in (60, 120, 240, 480, 900, 900):
                instant = self.pool()["next_at"] + 1
                self.retry()
                self.assertEqual(self.pool()["next_at"], instant + delay)
        self.assertNotIn("private diagnostic", json.dumps(self.pool()))
        with patch.dict(self.repo, private=False):
            self.retry()
        self.repo["default_branch"] = "other"
        self.retry()
        self.assertNotIn("failures", self.pool())
        self.assertNotIn("next_at", self.pool())
        self.assertEqual(self.pool()["jobs"][0]["state"], "branch-changed")
        self.https.assert_not_called()

    def test_worker_does_not_replay_uncertain_or_rejected_dispatches(self):
        self.waiting()
        self.build("v2")
        self.runners[0]["busy"] = False
        self.runners[1]["busy"] = False
        self.https.return_value.request.side_effect = TimeoutError()
        self.retry()
        self.https.return_value.request.side_effect = None
        self.response.status = 422
        self.retry()
        dispatch_waiting(self.manager)
        self.assertEqual([j["state"] for j in self.pool()["jobs"]], ["rejected", "unknown"])
        self.assertEqual([j["runner"] for j in self.pool()["jobs"]], [2, 1])
        self.assertEqual(self.https.call_count, 2)

    def test_archiving_during_capacity_check_prevents_dispatch(self):
        self.waiting()
        self.runners[0]["busy"] = False

        def archive_during_lookup(path, token, *, timeout):
            if "/runners?" in path:
                archive_group(self.manager, self.key, digest(self.group), archived=True)
            return self.read(path, token, timeout=timeout)

        with patch("lib.publishing.runners._metadata", side_effect=archive_during_lookup):
            self.retry()
        self.https.assert_not_called()
        self.assertEqual(self.pool()["jobs"][0]["state"], "waiting")

    def test_idle_workflow_can_pass_a_blocked_one_and_queue_is_bounded(self):
        self.waiting()
        self.submit("register", choice="2:export-2", workflow="mac.yml")
        self.submit("remove", route=self.pool()["routes"][1]["id"])
        self.runners[1]["busy"] = False
        self.submit("build", workflow="mac.yml", version="v1")
        self.assertEqual(self.pool()["jobs"][0]["runner"], 2)
        self.assertEqual(self.pool()["jobs"][1]["state"], "waiting")
        with patch("lib.publishing.runners.MAX_WAITING", 1), self.assertRaisesRegex(RunnerError, "waiting builds"):
            self.build("v2")

    def test_reserve_before_send_and_require_explicit_recovery(self):
        self.register()

        def interrupted(*args, **kw):
            self.assertEqual(self.pool()["jobs"][0]["state"], "unknown")
            raise TimeoutError("private diagnostic")

        self.https.return_value.request.side_effect = interrupted
        self.build()
        pool = self.pool()
        self.assertNotIn("private diagnostic", json.dumps(pool))
        with self.assertRaisesRegex(RunnerError, "open request"):
            self.build()
        with self.assertRaises(RunnerError):
            self.submit("remove", route=pool["routes"][0]["id"])
        with self.assertRaises(RunnerError):
            self.submit("release", job=pool["jobs"][0]["id"], confirmation="no")
        with file_lock(self.manager.store.root / f"runners-{self.key}.lock"), self.assertRaises(PublishingBusy):
            self.submit("release", job=pool["jobs"][0]["id"], confirmation="yes")
        self.submit("release", job=pool["jobs"][0]["id"], confirmation="yes")
        self.submit("remove", route=pool["routes"][0]["id"])
        self.assertEqual(len(self.pool()["routes"]), 1)
        self.assertEqual(self.pool()["jobs"][0]["state"], "released")
        self.assertEqual(self.https.call_count, 1)

    def test_rejected_and_unconfirmed_responses(self):
        self.register()
        self.response.status = 422
        self.build()
        self.assertEqual(self.pool()["jobs"][0]["state"], "rejected")
        self.response.status = 302
        self.build()
        self.assertEqual(self.pool()["jobs"][0]["state"], "unknown")
        self.assertEqual(self.https.call_count, 2)

    def test_reject_incomplete_inventory_untrusted_sources_and_stale_forms(self):
        self.submit("refresh")
        for label in ("linux-ci", "self-hosted", "unknown"):
            with self.assertRaises(RunnerError):
                self.submit("register", choice="1:" + label, workflow="export.yml")
        self.workflow["state"] = "disabled_manually"
        with self.assertRaises(RunnerError):
            self.submit("register", choice="1:export-1", workflow="export.yml")
        self.workflow["state"] = "active"
        self.register()
        with self.assertRaises(RunnerError):
            self.build("../secret")
        with self.assertRaises(RunnerError):
            self.build(ref="unreviewed")
        for changes in ({"private": False}, {"id": 45}, {"default_branch": "other"}):
            with patch.dict(self.repo, changes), self.assertRaises(RunnerError):
                self.build()
        self.runners.pop()
        with self.assertRaisesRegex(RunnerError, "complete runner list"):
            self.build()
        archive_group(self.manager, self.key, digest(self.group), archived=True)
        with self.assertRaisesRegex(RunnerError, "active private"):
            self.build()
        self.https.assert_not_called()
