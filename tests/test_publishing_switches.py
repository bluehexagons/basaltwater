"""Steam branches follow a finished upload through the saved API key, and Default never does."""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from lib.publishing.release_workflow import confirm_stage_previous, confirm_stage_steam
from lib.publishing.rollouts import RolloutError, pending_previous_branch, pending_steam_branches
from lib.publishing.steam import SteamRefused
from lib.publishing.store import now
from lib.publishing.switches import request_switch, switch_waiting
from lib.publishing.worker import _dispatch
from tests import test_publishing_release_workflow as fixtures


class SteamSwitchTests(unittest.TestCase):
    version_plan = fixtures.ReleaseWorkflowTests.version_plan
    preview = fixtures.ReleaseWorkflowTests.preview
    read = fixtures.ReleaseWorkflowTests.read
    records = fixtures.ReleaseWorkflowTests.records
    start = fixtures.ReleaseWorkflowTests.start
    prepare = fixtures.ReleaseWorkflowTests.prepare
    approve = fixtures.ReleaseWorkflowTests.approve
    one_click = fixtures.ReleaseWorkflowTests.one_click
    settle = fixtures.ReleaseWorkflowTests.settle
    upload = fixtures.ReleaseWorkflowTests.upload
    build = fixtures.ReleaseWorkflowTests.build

    def setUp(self):
        fixtures.ReleaseWorkflowTests.setUp(self)
        self.version_plan()
        self.key = self.enterContext(patch("lib.publishing.rollouts.api_key_saved", return_value=True))
        self.enterContext(patch("lib.publishing.switches.api_key_saved", return_value=True))
        self.enterContext(patch("lib.publishing.switches.time.sleep"))
        self.enterContext(patch("lib.publishing.steam.request", side_effect=self.steam))
        self.enterContext(patch("lib.publishing.switches.request", side_effect=self.steam))
        self.live = {"public": "900", "testing": "800", "v1.2.x": "0", "previous": "700"}
        self.sent = []
        self.refuse = self.lose = self.reads_fail = None
        self.ignore = False

    def steam(self, manager, method, fields, *, mutate=False):
        if method == "GetAppBetas":
            if self.reads_fail:
                raise self.reads_fail
            return {"betas": {name: {"buildid": build} for name, build in self.live.items()}}
        self.assertEqual((method, mutate, fields["appid"]), ("SetAppBuildLive", True, "100"))
        self.sent.append((fields["betakey"], fields["buildid"]))
        if self.refuse:
            raise self.refuse
        if not self.ignore:
            self.live[fields["betakey"]] = fields["buildid"]
        if self.lose:
            raise self.lose
        return {"success": True}

    def uploaded(self, stage="testing"):
        """Upload one step the way its button does."""
        workspace = self.start("full", stage=stage)
        self.prepare(workspace, stage)
        self.approve(workspace, stage)
        self.upload()
        return workspace

    def details(self, workspace, stage="testing"):
        return self.read(workspace, stage)["current"][0]

    def ask(self, workspace, branch, stage="testing"):
        request_switch(self.manager, self.details(workspace, stage)["rollout"]["id"], branch, "operator", workspace=workspace["id"])

    def test_testing_and_version_branches_follow_the_upload(self):
        workspace = self.start("full")
        self.prepare(workspace)
        self.approve(workspace)
        switch_waiting(self.manager)
        self.assertEqual(self.sent, [])
        self.assertEqual(set(self.details(workspace)["rollout"]["switches"]), {"testing", "v1.2.x"})
        self.assertFalse(self.details(workspace)["switching"])
        self.upload()
        self.assertTrue(self.details(workspace)["switching"])
        self.assertTrue(self.details(workspace)["active"])
        switch_waiting(self.manager)
        details = self.details(workspace)
        build = self.build(details)
        self.assertCountEqual(self.sent, [("testing", build), ("v1.2.x", build)])
        self.assertEqual(pending_steam_branches(details), [])
        self.assertEqual({release["verified_with"] for release in self.records("releases")}, {"steamworks-api"})
        self.assertNotIn("switches", details["rollout"])
        self.assertFalse(details["switching"])
        switch_waiting(self.manager)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.live["public"], "900")

    def test_one_click_upload_sets_the_configured_branches_from_the_dispatch_worker(self):
        workspace = self.one_click(scope="full")
        self.prepare(workspace)
        self.assertTrue(self.settle())

        def upload_result(manager, run, command, *, lease_fd):
            self.assertFalse(self.sent)
            return {"state": "uploaded", "receipt": "905", "finished": now()}

        with (patch.object(self.manager, "verify_snapshot"),
              patch("lib.publishing.worker.upload_command", return_value=["mock-upload"]),
              patch("lib.publishing.worker.execute", side_effect=upload_result)):
            _dispatch(self.manager)
        self.assertCountEqual(self.sent, [("testing", "905"), ("v1.2.x", "905")])
        self.assertFalse(pending_steam_branches(self.details(workspace)))

    def test_previous_keeps_the_outgoing_build_and_default_waits_for_the_operator(self):
        workspace = self.uploaded("live")
        switch_waiting(self.manager)
        self.assertEqual(self.sent, [("previous", "900")])
        details = self.details(workspace, "live")
        self.assertEqual(details["rollout"]["previous"]["build_id"], "900")
        self.assertEqual(pending_steam_branches(details), ["default"])
        with self.assertRaisesRegex(RolloutError, "cannot be switched"):
            self.ask(workspace, "default", "live")
        self.assertEqual(self.live["public"], "900")

    def test_a_first_default_release_leaves_previous_alone(self):
        self.live["public"] = "0"
        workspace = self.uploaded("live")
        switch_waiting(self.manager)
        self.assertEqual(self.sent, [])
        self.assertFalse(pending_previous_branch(self.details(workspace, "live")))

    def test_previous_never_takes_the_new_build_when_default_moved_first(self):
        workspace = self.uploaded("live")
        details = self.details(workspace, "live")
        build = self.live["public"] = self.build(details)
        confirm_stage_steam(self.manager, self.group["id"], workspace["id"], details["rollout"]["id"], build, "operator")
        switch_waiting(self.manager)
        self.assertEqual(self.sent, [])
        self.assertIn("no record of the one before it", self.details(workspace, "live")["rollout"]["switch_errors"]["previous"])
        # An unrelated older build on the branch does not identify the outgoing Default.
        self.assertEqual(self.live["previous"], "700")
        self.live["previous"] = "900"
        confirm_stage_previous(self.manager, self.group["id"], workspace["id"], details["rollout"]["id"], "900", "operator")
        self.assertEqual(self.details(workspace, "live")["rollout"]["previous"]["build_id"], "900")
        self.assertNotIn("switch_errors", self.details(workspace, "live")["rollout"])

    def test_a_failed_switch_keeps_its_reason_and_is_sent_again_only_on_request(self):
        missing = {name: build for name, build in self.live.items() if name != "testing"}
        cases = (
            ("missing", {"live": missing}, "has no testing branch", 0),
            ("refused", {"refuse": SteamRefused("Steam refused this API key.")}, "refused this API key", 1),
            ("ignored", {"ignore": True}, "does not show BuildID", 1),
            ("unreadable", {"reads_fail": OSError("secret detail")}, "could not be read", 0),
        )
        workspace = self.uploaded()
        for name, change, message, requests in cases:
            original = {key: getattr(self, key) for key in change}
            with self.subTest(name):
                self.sent.clear()
                for key, value in change.items():
                    setattr(self, key, value)
                self.ask(workspace, "testing")
                switch_waiting(self.manager)
                switch_waiting(self.manager)
                rollout = self.details(workspace)["rollout"]
                self.assertIn(message, rollout["switch_errors"]["testing"])
                self.assertNotIn("secret", json.dumps(rollout))
                self.assertNotIn("switches", rollout)
                self.assertEqual(sum(branch == "testing" for branch, _ in self.sent), requests)
                self.assertIn("testing", pending_steam_branches(self.details(workspace)))
            for key, value in original.items():
                setattr(self, key, value)
        self.ask(workspace, "testing")
        self.assertNotIn("switch_errors", self.details(workspace)["rollout"])
        switch_waiting(self.manager)
        self.assertNotIn("testing", pending_steam_branches(self.details(workspace)))

    def test_a_lost_response_is_read_back_instead_of_sent_again(self):
        self.lose = TimeoutError()
        workspace = self.uploaded()
        switch_waiting(self.manager)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(pending_steam_branches(self.details(workspace)), [])

    def test_restart_reads_back_an_interrupted_write_even_after_a_duplicate_submission(self):
        workspace = self.uploaded()
        self.ignore = True
        self.lose = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            switch_waiting(self.manager)
        self.assertEqual(len(self.sent), 1)
        branch, build = self.sent[0]
        self.assertEqual(self.details(workspace)["rollout"]["switches"][branch]["build_id"], build)
        self.ask(workspace, branch)
        self.ignore = False
        self.lose = None
        switch_waiting(self.manager)
        self.assertEqual(sum(name == branch for name, _ in self.sent), 1)
        self.assertIn("does not show BuildID", self.details(workspace)["rollout"]["switch_errors"][branch])

    def test_previous_is_read_back_after_default_moves_during_worker_recovery(self):
        workspace = self.uploaded("live")
        build = self.build(self.details(workspace, "live"))
        self.lose = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            switch_waiting(self.manager)
        self.live["public"] = build
        switch_waiting(self.manager)
        self.assertEqual(self.sent, [("previous", "900")])
        self.assertEqual(self.details(workspace, "live")["rollout"]["previous"]["build_id"], "900")

    def test_a_branch_that_already_has_the_build_is_only_recorded(self):
        workspace = self.uploaded()
        self.live["testing"] = self.live["v1.2.x"] = self.build(self.details(workspace))
        switch_waiting(self.manager)
        self.assertEqual(self.sent, [])
        self.assertEqual(pending_steam_branches(self.details(workspace)), [])

    def test_without_a_key_every_branch_is_left_to_the_operator(self):
        self.key.return_value = False
        workspace = self.uploaded()
        self.assertNotIn("switches", self.details(workspace)["rollout"])
        switch_waiting(self.manager)
        self.assertEqual(self.sent, [])
        with patch("lib.publishing.switches.api_key_saved", return_value=False), self.assertRaisesRegex(RolloutError, "API key"):
            self.ask(workspace, "testing")

    def test_a_failed_upload_stops_the_switch(self):
        workspace = self.start("full")
        self.prepare(workspace)
        self.approve(workspace)
        with self.manager.store.transaction() as db:
            for run in self.manager.store.records(db, "runs"):
                self.manager.store.put(db, "runs", {**run, "state": "failed"})
        switch_waiting(self.manager)
        self.assertEqual(self.sent, [])
        self.assertNotIn("switches", self.details(workspace)["rollout"])

    def test_changed_settings_stop_the_switch(self):
        self.uploaded()
        with self.manager.store.transaction() as db:
            track = next(item for item in self.manager.store.records(db, "publishing_tracks")
                         if item["branch"] == "testing" and item.get("edition", "full") == "full")
            self.manager.store.put(db, "publishing_tracks", {**track, "branch": "staging"})
        switch_waiting(self.manager)
        self.assertEqual(self.sent, [])
        self.assertFalse(any(record.get("switches") for record in self.records("rollouts")))

    def test_a_request_for_another_branch_or_release_is_rejected(self):
        workspace = self.uploaded()
        for branch in ("default", "public", "v1.1.x", "previous", ""):
            with self.subTest(branch), self.assertRaisesRegex(RolloutError, "cannot be switched"):
                self.ask(workspace, branch)
        with self.assertRaisesRegex(RolloutError, "release page"):
            request_switch(self.manager, self.details(workspace)["rollout"]["id"], "testing", "operator")

    def test_the_timer_restarts_a_worker_that_stopped_before_switching(self):
        workspace = self.uploaded()
        with patch.object(self.manager, "start_worker") as worker:
            self.manager.tick()
            worker.assert_called()
            worker.reset_mock()
            switch_waiting(self.manager)
            self.manager.tick()
        self.assertEqual(pending_steam_branches(self.details(workspace)), [])
        worker.assert_not_called()


if __name__ == "__main__":
    unittest.main()
