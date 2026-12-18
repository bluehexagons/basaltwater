"""Combined GitHub release setup, approval and promotion across editions."""

from __future__ import annotations

import json
import tempfile
import unittest
from unittest.mock import patch

from lib.publishing import Publishing
from lib.publishing_dashboard import dashboard
from lib.publishing_plan import parse_plan, review_plan
from lib.publishing_release_workflow import (
    approve_stage, check_stage_channels, confirm_stage_previous, confirm_stage_steam, prepare_live, release_preview, stage_itch_uploads,
    start_release, workspace_details,
)
from lib.publishing_rollouts import RolloutError, approve_rollout, confirm_steam, import_github_group, pending_previous_branch, review_token, save_track
from lib.publishing_steam import PreviousBuildMismatch, previous_build, verify_live_build
from lib.publishing_store import digest


def release_fixture(repository="Studio/Game", tag="v1.2.3"):
    assets = {name: {"kind": "github", "repository": repository, "tag": tag, "asset": name, "asset_id": i,
                     "sha256": str(i) * 64, "size": 42}
              for i, name in enumerate(("game-windows.zip", "game-demo-web.zip", "game-demo-windows.zip"), 1)}
    return tag, False, assets


class ReleaseWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.manager = Publishing(self.enterContext(tempfile.TemporaryDirectory()))
        self.group = import_github_group(self.manager, "Studio/Game", 42, True)
        self.tools = frozenset({"butler", "steamcmd"})
        self.release = release_fixture()
        self.plan = {
            "version": 2,
            "builds": {"windows": {"archive": "game-windows.zip"}, "demo-web": {"edition": "demo", "archive": "game-demo-web.zip"},
                       "demo-windows": {"edition": "demo", "archive": "game-demo-windows.zip"}},
            "itch": {"game": "studio/game", "testing_game": "studio/game-test",
                     "channels": {"windows": "windows", "demo-web": "demo-web"}},
            "steam": {"full": {"app": "100", "depots": {"101": "windows"}, "testing_branch": "testing"},
                      "demo": {"app": "200", "depots": {"201": "demo-windows"}, "testing_branch": "testing"}},
        }
        tracks = parse_plan(json.dumps(self.plan).encode())
        token = review_plan(self.manager, self.group, tracks, self.tools, steam_username="operator")
        review_plan(self.manager, self.group, tracks, self.tools, steam_username="operator", expected=token)

    def preview(self, scope="all", release=None):
        return release_preview(self.manager, self.group["id"], self.tools, scope, release or self.release)

    def read(self, workspace):
        return workspace_details(self.manager, self.group["id"], workspace["id"])

    def records(self, kind):
        with self.manager.store.transaction() as db:
            return self.manager.store.records(db, kind)

    def prepare(self, workspace, *, skip="", web=True):
        details = self.read(workspace)
        with self.manager.store.transaction() as db:
            for rollout in details["current"]:
                if rollout["rollout"]["track"].get("edition", "full") == skip:
                    continue
                for item in rollout["members"]:
                    project, request = item["project"], item["request"]
                    source = request["source"]
                    key = self.manager.store.new_id()
                    filename = "index.html" if project["provider"] == "butler" and "web" in project["target"] and web else "game.bin"
                    artifact = {"id": key, "created": request["created"], "project": project["id"], "build_id": self.release[0],
                                "project_revision": request["project_revision"], "entries": [{"path": filename}],
                                "public_text": [], "digest": digest([self.release[0], source["asset"], filename]),
                                "github_provenance": {"commit": "a" * 40}, "source": source}
                    self.manager.store.put(db, "artifacts", artifact)
                    self.manager.store.put(db, "preparations", {**request, "state": "ready", "artifact": key})

    def approve(self, workspace):
        approve_stage(self.manager, self.group["id"], workspace["id"], self.read(workspace)["review"], "operator", self.tools)

    def upload(self):
        with self.manager.store.transaction() as db:
            for index, run in enumerate(reversed(self.manager.store.records(db, "runs")), 1):
                if run["state"] == "queued":
                    self.manager.store.put(db, "runs", {**run, "state": "uploaded", "receipt": str(index),
                                                       "itch_observation": {"result": "current"}})

    def finish(self, workspace, previous="900"):
        self.upload()
        for rollout in self.read(workspace)["current"]:
            steam = next(item for item in rollout["members"] if item["project"]["provider"] == "steamcmd")
            if pending_previous_branch(rollout) and not (
                    rollout["rollout"].get("version_branch") and not rollout["version_release"]):
                confirm_stage_previous(self.manager, self.group["id"], workspace["id"], rollout["rollout"]["id"],
                                       previous, "operator")
            confirm_stage_steam(self.manager, self.group["id"], workspace["id"], rollout["rollout"]["id"],
                                steam["run"]["receipt"], "operator")

    def test_adding_testing_invalidates_an_open_default_only_approval(self):
        testing = [track for track in self.records("publishing_tracks") if track["branch"] == "testing"]
        with self.manager.store.transaction() as db:
            for track in testing:
                db.execute("DELETE FROM records WHERE kind='publishing_tracks' AND id=?", (track["id"],))
        preview = self.preview()
        workspace = start_release(self.manager, preview, preview["id"], self.tools)
        self.prepare(workspace)
        before = self.read(workspace)
        self.assertEqual(before["stage"], "live")
        self.assertTrue(before["review"])
        with self.manager.store.transaction() as db:
            for track in testing:
                self.manager.store.put(db, "publishing_tracks", track)
        self.assertTrue(self.read(workspace)["testing_changed"])
        self.assertFalse(self.read(workspace)["review"])
        with self.assertRaisesRegex(RolloutError, "review changed"):
            approve_stage(self.manager, self.group["id"], workspace["id"], before["review"], "operator", self.tools)
        self.assertEqual(self.records("runs"), [])
        updated = self.preview()
        fresh = start_release(self.manager, updated, updated["id"], self.tools)
        self.assertEqual(self.read(fresh)["stage"], "testing")

    def test_shared_switch_rechecks_the_other_edition_before_recording(self):
        preview = self.preview()
        workspace = start_release(self.manager, preview, preview["id"], self.tools)
        self.prepare(workspace)
        self.approve(workspace)
        with self.manager.store.transaction() as db:
            for run in self.manager.store.records(db, "runs"):
                self.manager.store.put(db, "runs", {**run, "state": "uploaded", "receipt": "123"})
            other = self.manager.store.get(db, "publishing_tracks", preview["plan"]["testing"][1]["track"])
            self.manager.store.put(db, "publishing_tracks", {**other, "branch": "beta"})
        rollout = self.read(workspace)["current"][0]["rollout"]["id"]
        with self.assertRaisesRegex(RolloutError, "shared release review"):
            confirm_steam(self.manager, rollout, "123", "operator")
        with self.assertRaisesRegex(RolloutError, "shared release review"):
            confirm_stage_steam(self.manager, self.group["id"], workspace["id"], rollout, "123", "operator", checked=True)
        self.assertEqual(self.records("releases"), [])

    def version_plan(self):
        self.plan["steam"]["full"].update(version_branch="v{major}.{minor}.x", stable_line="1.2")
        tracks = parse_plan(json.dumps(self.plan).encode())
        token = review_plan(self.manager, self.group, tracks, self.tools, steam_username="operator")
        review_plan(self.manager, self.group, tracks, self.tools, steam_username="operator", expected=token)

    def test_version_switch_is_separate_idempotent_and_bound_to_the_tested_build(self):
        self.version_plan()
        preview = self.preview("full")
        self.assertNotIn("version_branch", preview["plan"]["testing"][0])
        self.assertEqual(preview["plan"]["live"][0]["version_branch"], "v1.2.x")
        workspace = start_release(self.manager, preview, preview["id"], self.tools)
        self.prepare(workspace)
        self.approve(workspace)
        self.finish(workspace)
        tested = self.read(workspace)["current"][0]["release"]
        with patch("lib.publishing_release_workflow.release_catalog", return_value=[self.release]):
            prepare_live(self.manager, self.group["id"], workspace["id"], "operator", self.tools)
        self.prepare(workspace)
        self.approve(workspace)
        with self.assertRaisesRegex(RolloutError, "version branch before Default"):
            self.finish(workspace)
        rollout = self.read(workspace)["current"][0]["rollout"]
        args = self.manager, self.group["id"], workspace["id"], rollout["id"]
        with self.assertRaises(RolloutError):
            confirm_stage_steam(*args, tested["build_id"], "operator", version_branch="v1.1.x")
        with self.assertRaises(RolloutError):
            confirm_stage_steam(*args, "999", "operator", version_branch="v1.2.x")
        for _ in range(2):
            confirm_stage_steam(*args, tested["build_id"], "operator", version_branch="v1.2.x")
        details = self.read(workspace)["current"][0]
        self.assertEqual(details["version_release"]["run"], tested["run"])
        self.assertFalse(details["release"])
        self.assertFalse(self.read(workspace)["complete"])
        self.assertEqual(len(self.records("releases")), 2)
        self.finish(workspace)
        self.assertTrue(self.read(workspace)["complete"])
        self.assertEqual(self.read(workspace)["current"][0]["release"]["run"], tested["run"])

    def publish_default(self, previous, *, repeat=""):
        preview = self.preview("full")
        workspace = start_release(self.manager, preview, preview["id"], self.tools, repeat=repeat)
        self.prepare(workspace)
        self.approve(workspace)
        self.finish(workspace)
        with patch("lib.publishing_release_workflow.release_catalog", return_value=[self.release]):
            prepare_live(self.manager, self.group["id"], workspace["id"], "operator", self.tools)
        self.prepare(workspace)
        self.approve(workspace)
        if previous is not None:
            self.finish(workspace, previous)
        return workspace

    def test_default_keeps_the_outgoing_build_on_the_previous_branch(self):
        workspace = self.publish_default(None)
        self.upload()
        self.assertTrue(all(track.get("previous_branch") is None for track in self.records("publishing_tracks")))
        with self.assertRaisesRegex(RolloutError, "onto previous"):
            rollout = self.read(workspace)["current"][0]
            build = next(item["run"]["receipt"] for item in rollout["members"] if item["member"]["provider"] == "steamcmd")
            args = self.manager, self.group["id"], workspace["id"], rollout["rollout"]["id"]
            confirm_stage_steam(*args, build, "operator")
        with self.assertRaisesRegex(RolloutError, "not the new BuildID"):
            confirm_stage_previous(*args, build, "operator")
        with self.assertRaisesRegex(RolloutError, "numeric BuildID"):
            confirm_stage_previous(*args, "latest", "operator")
        for _ in range(2):
            confirm_stage_previous(*args, "900", "operator")
        with self.assertRaisesRegex(RolloutError, "different build"):
            confirm_stage_previous(*args, "901", "operator")
        confirm_stage_steam(*args, build, "operator")
        self.assertTrue(self.read(workspace)["complete"])
        kept = next(iter(dashboard(self.manager)[self.group["id"]]["previous"].values()))
        self.assertEqual((kept["branch"], kept["build_id"]), ("previous", "900"))

    def test_next_default_release_names_the_build_to_keep(self):
        self.publish_default("")
        with self.manager.store.transaction() as db:
            for run in self.manager.store.records(db, "runs"):
                if run["project_config"]["provider"] == "steamcmd":
                    self.manager.store.put(db, "runs", {**run, "receipt": "555"})
            for switch in self.manager.store.records(db, "releases"):
                self.manager.store.put(db, "releases", {**switch, "build_id": "555"})
        self.release = release_fixture(tag="v1.2.4")
        workspace = self.publish_default(None)
        details = self.read(workspace)["current"][0]
        self.assertEqual((details["on_default"].receipt, details["on_default"].version), ("555", "v1.2.3"))
        self.finish(workspace, "555")
        self.assertEqual(self.read(workspace)["current"][0]["rollout"]["previous"]["version"], "v1.2.3")

    def test_previous_branch_can_be_renamed_or_turned_off_but_not_shared(self):
        track = next(item for item in self.records("publishing_tracks")
                     if item["branch"] == "default" and item.get("edition", "full") == "full")
        itch = [key for key in track["destinations"] if key != track["steam"]]

        def save(previous):
            current = next(item for item in self.records("publishing_tracks") if item["id"] == track["id"])
            return save_track(self.manager, self.group["id"], current["name"], current["steam"], "default", itch,
                              track_id=current["id"], expected=digest(current), previous=previous)

        self.assertEqual(save("last-release")["previous_branch"], "last-release")
        self.assertEqual(save(None)["previous_branch"], "last-release")
        for branch in ("testing", "default", "two words"):
            with self.subTest(branch), self.assertRaises(RolloutError):
                save(branch)
        self.assertEqual(save("")["previous_branch"], "")
        workspace = self.publish_default(None)
        self.assertFalse(pending_previous_branch(self.read(workspace)["current"][0]))
        self.assertNotIn("previous_branch", save("previous"))
        self.plan["steam"]["full"]["testing_branch"] = "previous"
        with self.assertRaisesRegex(RolloutError, "previous release"):
            parse_plan(json.dumps(self.plan).encode())
        self.plan["steam"]["full"]["previous_branch"] = ""
        parse_plan(json.dumps(self.plan).encode())

    def test_previous_branch_readback_requires_the_outgoing_default_build(self):
        branches = {"public": {"buildid": "12"}, "previous": {"buildid": "11"}}
        with patch("lib.publishing_steam.request", return_value={"betas": branches}):
            for build, kept in (("0", "11"), ("12", "0"), ("12", "11"), ("13", "13"), ("13", "0")):
                branches["public"]["buildid"], branches["previous"]["buildid"] = build, kept
                with self.subTest(build=build, kept=kept):
                    if build == "0":
                        self.assertEqual(previous_build(self.manager, "100", "previous", "13"), "")
                    else:
                        with self.assertRaises(PreviousBuildMismatch):
                            previous_build(self.manager, "100", "previous", "13")
            branches["public"]["buildid"] = branches["previous"]["buildid"] = "12"
            self.assertEqual(previous_build(self.manager, "100", "previous", "13"), "12")
            branches["public"]["buildid"] = "13"
            self.assertEqual(previous_build(self.manager, "100", "previous", "13"), "12")
            self.assertTrue(verify_live_build(self.manager, "100", "default", "13", holding={"previous": "12"}))
            self.assertFalse(verify_live_build(self.manager, "100", "default", "13", holding={"previous": "11"}))
            del branches["previous"]
            with self.assertRaisesRegex(PreviousBuildMismatch, "Default already has"):
                previous_build(self.manager, "100", "previous", "13")

    def test_wrong_version_can_test_but_cannot_prepare_default(self):
        self.version_plan()
        self.release = release_fixture(tag="v1.20.4")
        preview = self.preview("full")
        self.assertFalse(preview["blocked"])
        self.assertIn("limited to 1.2.x", preview["default_error"])
        workspace = start_release(self.manager, preview, preview["id"], self.tools)
        self.prepare(workspace)
        self.approve(workspace)
        self.finish(workspace)
        review = dashboard(self.manager)[self.group["id"]]["reviews"][workspace["id"]]
        self.assertEqual(review["status"], "Testing only")
        self.assertFalse(review["promote"])
        with self.assertRaisesRegex(RolloutError, "limited to 1.2.x"):
            prepare_live(self.manager, self.group["id"], workspace["id"], "operator", self.tools)

    def test_version_policy_cannot_be_lost_or_reuse_a_testing_branch(self):
        self.version_plan()
        steam = self.plan["steam"]["full"]
        for updates in ({"testing_branch": "v1.10.x"}, {"version_branch": "x{minor}"},
                        {"stable_line": "1.02"}, {"testing_branch": "v1..2.x"}):
            self.plan["steam"]["full"] = {**steam, **updates}
            with self.assertRaises(RolloutError):
                parse_plan(json.dumps(self.plan).encode())
        self.plan["steam"]["full"] = {k: v for k, v in steam.items() if k not in {"version_branch", "stable_line"}}
        with self.assertRaisesRegex(RolloutError, "version branch rule"):
            review_plan(self.manager, self.group, parse_plan(json.dumps(self.plan).encode()), self.tools, steam_username="operator")

    def test_one_approval_per_stage_reuses_steam_builds_and_pins_the_tested_archives(self):
        preview = self.preview()
        self.assertFalse(preview["blocked"])
        workspace = start_release(self.manager, preview, preview["id"], self.tools)
        self.assertEqual(start_release(self.manager, preview, preview["id"], self.tools), workspace)
        self.prepare(workspace, skip="demo")
        self.assertFalse(self.read(workspace)["review"])
        self.assertEqual(self.records("runs"), [])
        self.prepare(workspace)
        details = self.read(workspace)["current"][0]
        with self.assertRaisesRegex(RolloutError, "shared release"):
            approve_rollout(self.manager, details["rollout"]["id"], review_token(details), "operator", self.tools)
        self.approve(workspace)
        self.assertEqual(len(self.records("runs")), 4)
        self.finish(workspace)
        self.assertTrue(self.read(workspace)["complete"])
        _, testing_revision = stage_itch_uploads(self.read(workspace))
        with patch("lib.publishing_release_workflow.release_catalog", return_value=[self.release]):
            prepare_live(self.manager, self.group["id"], workspace["id"], "operator", self.tools)
        self.prepare(workspace)
        self.approve(workspace)
        self.assertEqual(self.read(workspace)["workspace"]["tested_by"], "operator")
        self.assertEqual(len(self.records("runs")), 6)
        self.assertEqual(len([run for run in self.records("runs") if run["project_config"]["provider"] == "steamcmd"]), 2)
        self.finish(workspace)
        self.assertEqual(self.read(workspace)["stage"], "live")
        self.assertTrue(self.read(workspace)["complete"])
        with self.assertRaisesRegex(RolloutError, "uploads changed"):
            check_stage_channels(self.manager, self.group["id"], workspace["id"], testing_revision, self.tools)
        self.assertFalse(any("itch_check" in run for run in self.records("runs")))

    def test_republish_needs_new_approvals_and_switches_and_keeps_old_receipts(self):
        preview = self.preview()
        def start(repeat):
            return start_release(self.manager, preview, preview["id"], self.tools, repeat=repeat)

        original = start("")
        with self.assertRaises(RolloutError):
            start(original["id"])
        self.prepare(original)
        self.approve(original)
        self.finish(original)
        with patch("lib.publishing_release_workflow.release_catalog", return_value=[self.release]):
            prepare_live(self.manager, self.group["id"], original["id"], "operator", self.tools)
        self.prepare(original)
        self.approve(original)
        self.finish(original)
        changed = self.preview(release=release_fixture(tag="v3"))
        with self.assertRaises(RolloutError):
            start_release(self.manager, changed, changed["id"], self.tools, repeat=original["id"])
        prior = self.records("runs")
        review = start(original["id"])
        self.assertEqual(start(original["id"]), review)
        self.assertNotEqual(original["id"], review["id"])
        for stage in ("testing", "live"):
            if stage == "live":
                with patch("lib.publishing_release_workflow.release_catalog", return_value=[self.release]):
                    prepare_live(self.manager, self.group["id"], review["id"], "operator", self.tools)
            self.prepare(review)
            self.assertFalse(self.read(review)["complete"])
            self.assertEqual(len(self.records("runs")), 6 if stage == "testing" else 8)
            self.approve(review)
            self.assertFalse(self.read(review)["complete"])
            self.finish(review)
        self.assertEqual(len(self.records("runs")), 10)
        self.assertEqual(prior, self.records("runs")[-6:])
        self.assertTrue(self.read(original)["complete"])
        self.assertTrue(self.read(review)["complete"])
        self.assertIn("studio/game:demo-web", self.read(original)["historical"])
        self.assertFalse(self.read(review)["historical"])
        history = dashboard(self.manager)[self.group["id"]]["reviews"]
        self.assertEqual(history[original["id"]]["status"], "Past release")
        self.assertTrue(history[original["id"]]["complete"])
        self.assertEqual(len(self.records("releases")), 8)

    def test_replaced_itch_channel_can_be_prepared_again_but_cannot_be_promoted(self):
        preview = self.preview()
        group = self.group["id"]
        original = start_release(self.manager, preview, preview["id"], self.tools)
        self.prepare(original)
        self.approve(original)
        self.finish(original)

        def replace_head(result):
            run = next(item["run"] for item in self.read(original)["current"][0]["members"]
                       if item["member"]["provider"] == "butler")
            with self.manager.store.transaction() as db:
                run["itch_observation"] = {"result": result, "head_build_id": "789"}
                self.manager.store.put(db, "runs", run)

        replace_head("not-reported")
        with self.assertRaises(RolloutError):
            prepare_live(self.manager, group, original["id"], "operator", self.tools)
        replace_head("current")
        with patch("lib.publishing_release_workflow.release_catalog", return_value=[self.release]):
            prepare_live(self.manager, group, original["id"], "operator", self.tools)
        self.prepare(original)
        self.approve(original)
        self.finish(original)
        replace_head("failed")
        with self.assertRaises(RolloutError):
            start_release(self.manager, preview, preview["id"], self.tools, repeat=original["id"])
        replace_head("not-reported")
        summary = dashboard(self.manager, group)[group]["history"][0]
        self.assertTrue(summary["replaced"])
        self.assertFalse(summary["complete"])
        review = start_release(self.manager, preview, preview["id"], self.tools, repeat=original["id"])
        self.assertEqual(self.read(review)["stage"], "testing")
        self.assertEqual(len(self.records("runs")), 6)

    def test_replaced_testing_channel_needs_fresh_approval_before_promotion(self):
        preview = self.preview()
        group = self.group["id"]
        original = start_release(self.manager, preview, preview["id"], self.tools)
        self.prepare(original)
        self.approve(original)
        self.finish(original)
        with self.assertRaises(RolloutError):
            start_release(self.manager, preview, preview["id"], self.tools, repeat=original["id"])
        run = next(row for row in self.records("runs") if row["project_config"]["provider"] == "butler")
        with self.manager.store.transaction() as db:
            run["itch_observation"] = {"result": "not-reported", "head_build_id": "789"}
            self.manager.store.put(db, "runs", run)
        summary = dashboard(self.manager)[group]["history"][0]
        self.assertFalse(summary["promote"])
        self.assertTrue(summary["replaced"])
        with self.assertRaises(RolloutError):
            prepare_live(self.manager, group, original["id"], "operator", self.tools)
        review = start_release(self.manager, preview, preview["id"], self.tools, repeat=original["id"])
        self.prepare(review)
        self.assertEqual(len(self.records("runs")), 4)
        self.assertFalse(self.read(review)["complete"])
        self.approve(review)
        queued = [row for row in self.records("runs") if row["state"] == "queued"]
        self.assertEqual(len(queued), 2)
        self.assertTrue(all(row["project_config"]["provider"] == "butler" for row in queued))
        self.finish(review)
        self.assertTrue(dashboard(self.manager)[group]["history"][0]["promote"])

    def test_new_testing_upload_during_github_lookup_prevents_promotion_and_allows_restart(self):
        preview = self.preview()
        group = self.group["id"]
        workspace = start_release(self.manager, preview, preview["id"], self.tools)
        self.prepare(workspace)
        self.approve(workspace)
        self.finish(workspace)
        run = next(row for row in self.records("runs") if row["project_config"]["target"].endswith(":windows"))

        def upload(*args):
            with self.manager.store.transaction() as db:
                self.manager.store.put(db, "runs", {**run, "id": "standalone", "created": run["created"] + 1,
                                                     "receipt": "789", "build_id": "v2"})
            return [self.release]

        with patch("lib.publishing_release_workflow.release_catalog", side_effect=upload):
            with self.assertRaises(RolloutError):
                prepare_live(self.manager, group, workspace["id"], "operator", self.tools)
        self.assertEqual(self.read(workspace)["stage"], "testing")
        self.assertTrue(self.read(workspace)["replaced"])
        summary = dashboard(self.manager)[group]["history"][0]
        self.assertFalse(summary["promote"])
        self.assertTrue(summary["replaced"])
        with patch("lib.publishing_release_workflow.release_catalog") as lookup:
            with self.assertRaisesRegex(RolloutError, "Restart Testing"):
                prepare_live(self.manager, group, workspace["id"], "operator", self.tools)
            lookup.assert_not_called()
        restarted = start_release(self.manager, preview, preview["id"], self.tools, repeat=workspace["id"])
        self.assertNotEqual(restarted["id"], workspace["id"])
        self.assertEqual(len(self.records("runs")), 5)

    def test_only_a_new_build_on_the_same_steam_branch_invalidates_testing(self):
        preview = self.preview()
        group = self.group["id"]
        workspace = start_release(self.manager, preview, preview["id"], self.tools)
        self.prepare(workspace)
        self.approve(workspace)
        self.finish(workspace)
        switch = self.records("releases")[0]
        for branch, build, changed in [("default", "789", False), ("Testing", switch["build_id"], False),
                                       ("testing", "789", True)]:
            with self.manager.store.transaction() as db:
                self.manager.store.put(db, "releases", {**switch, "id": "later", "branch": branch,
                                                        "build_id": build, "confirmed_at": switch["confirmed_at"] + 1})
            self.assertEqual(self.read(workspace)["replaced"], changed)
            self.assertEqual(dashboard(self.manager)[group]["history"][0]["promote"], not changed)

    def test_default_approval_covers_current_builds_on_only_the_selected_channels_and_branches(self):
        preview = self.preview("full")
        workspace = start_release(self.manager, preview, preview["id"], self.tools)
        self.prepare(workspace)
        self.approve(workspace)
        self.finish(workspace)
        group = self.group["id"]
        with patch("lib.publishing_release_workflow.release_catalog", return_value=[self.release]):
            prepare_live(self.manager, group, workspace["id"], "operator", self.tools)
        self.prepare(workspace)
        before = self.read(workspace)
        self.assertTrue(before["review"])
        self.assertFalse(any(row["before"] for row in before["destinations"]))
        upload = next(run for run in self.records("runs") if run["project_config"]["provider"] == "butler")
        switch, = self.records("releases")
        with self.manager.store.transaction() as db:
            self.manager.store.put(db, "releases", {**switch, "id": "other", "branch": "staging"})
        self.assertEqual(before["review"], self.read(workspace)["review"])
        with self.manager.store.transaction() as db:
            self.manager.store.put(db, "releases", {**switch, "id": "another", "branch": "default", "build_id": "987"})
        changed = self.read(workspace)
        self.assertNotEqual(before["review"], changed["review"])
        with self.manager.store.transaction() as db:
            self.manager.store.put(db, "runs", {**upload, "id": "standalone", "build_id": "v2", "receipt": "555",
                                               "project_config": {**upload["project_config"], "target": "studio/game:windows"}})
        current = self.read(workspace)
        self.assertCountEqual([row["before"].receipt for row in current["destinations"]], ["555", "987"])
        with self.assertRaisesRegex(RolloutError, "review changed"):
            approve_stage(self.manager, group, workspace["id"], changed["review"], "operator", self.tools)
        self.assertFalse(any(run["state"] == "queued" for run in self.records("runs")))
        self.approve(workspace)
        self.assertEqual(sum(run["state"] == "queued" for run in self.records("runs")), 1)

    def test_default_mapping_change_invalidates_promotion_before_github_lookup(self):
        preview = self.preview()
        group = self.group["id"]
        workspace = start_release(self.manager, preview, preview["id"], self.tools)
        self.prepare(workspace)
        self.approve(workspace)
        self.finish(workspace)
        with self.manager.store.transaction() as db:
            track = self.manager.store.get(db, "publishing_tracks", preview["plan"]["live"][0]["track"])
            destination = self.manager.store.get(db, "projects", track["destinations"][-1])
            self.manager.store.put(db, "projects", {**destination, "github_asset": "another.zip"})
        summary = dashboard(self.manager)[group]["history"][0]
        self.assertTrue(summary["changed"])
        self.assertFalse(summary["promote"])
        self.assertTrue(self.read(workspace)["default_changed"])
        with patch("lib.publishing_release_workflow.release_catalog") as lookup:
            with self.assertRaisesRegex(RolloutError, "Default storefronts changed"):
                prepare_live(self.manager, group, workspace["id"], "operator", self.tools)
            lookup.assert_not_called()
        self.assertEqual(self.read(workspace)["stage"], "testing")

    def test_replacement_before_steam_switch_allows_a_restart_but_not_a_failed_upload(self):
        preview = self.preview()
        workspace = start_release(self.manager, preview, preview["id"], self.tools)
        self.prepare(workspace)
        self.approve(workspace)
        with self.manager.store.transaction() as db:
            for index, run in enumerate(self.manager.store.records(db, "runs"), 1):
                run.update(state="uploaded", receipt=str(index), itch_observation={"result": "current"})
                if run["project_config"]["provider"] == "butler":
                    channel = run
                self.manager.store.put(db, "runs", run)
        for result, replaced in [("current", False), ("failed", False), ("not-reported", True)]:
            with self.manager.store.transaction() as db:
                channel["itch_observation"] = {"result": result, "head_build_id": "789"}
                self.manager.store.put(db, "runs", channel)
            self.assertEqual(dashboard(self.manager)[self.group["id"]]["history"][0]["replaced"], replaced)
            self.assertEqual(self.read(workspace)["replaced"], replaced)
            self.assertFalse(self.read(workspace)["complete"])
        restarted = start_release(self.manager, preview, preview["id"], self.tools, repeat=workspace["id"])
        self.assertEqual(self.read(restarted)["stage"], "testing")
        self.assertEqual(self.records("releases"), [])

    def test_repeat_blocks_a_new_unresolved_upload_even_if_the_original_succeeded(self):
        preview = self.preview()
        workspace = start_release(self.manager, preview, preview["id"], self.tools)
        self.prepare(workspace)
        self.approve(workspace)
        self.finish(workspace)
        with patch("lib.publishing_release_workflow.release_catalog", return_value=[self.release]):
            prepare_live(self.manager, self.group["id"], workspace["id"], "operator", self.tools)
        self.prepare(workspace)
        self.approve(workspace)
        self.finish(workspace)
        again = start_release(self.manager, preview, preview["id"], self.tools, repeat=workspace["id"])
        self.prepare(again)
        view = self.read(again)
        self.assertTrue(view["review"])
        with self.manager.store.transaction() as db:
            prior = next(item["replace_run"] for item in view["current"][0]["members"] if item.get("replace_run"))
            run = self.manager.store.get(db, "runs", prior)
            self.manager.store.put(db, "runs", {**run, "state": "unknown", "id": "unresolved"})
        with self.assertRaises(RolloutError):
            approve_stage(self.manager, self.group["id"], again["id"], view["review"], "operator", self.tools)
        self.assertFalse(self.read(again)["review"])
        self.assertFalse(any(item["state"] == "queued" for item in self.records("runs")))

    def test_dashboard_keeps_recorded_versions_separate_from_the_latest_attempt(self):
        preview = self.preview()
        workspace = start_release(self.manager, preview, preview["id"], self.tools)
        group = self.group["id"]
        self.assertFalse(dashboard(self.manager)[group]["recorded"])
        self.prepare(workspace)
        self.approve(workspace)
        self.finish(workspace)
        summary = dashboard(self.manager, group)[group]
        self.assertTrue(summary["history"][0]["promote"])
        self.assertEqual({r["status"] for r in summary["recorded"].values()}, {"Recorded", "Verified"})
        newer = self.preview(release=release_fixture(tag="v2"))
        start_release(self.manager, newer, newer["id"], self.tools)
        summary = dashboard(self.manager)[group]
        self.assertEqual([item["tag"] for item in summary["history"]], ["v2", "v1.2.3"])
        self.assertEqual({r["tag"] for r in summary["recorded"].values()}, {"v1.2.3"})
        self.assertFalse(summary["history"][0]["promote"])

    def test_changed_asset_requires_testing_again_and_missing_demo_can_be_excluded(self):
        tag, pre, assets = self.release
        without_demo = {name: asset for name, asset in assets.items() if "demo" not in name}
        self.assertTrue(self.preview(release=(tag, pre, without_demo))["blocked"])
        self.assertFalse(self.preview("full", (tag, pre, without_demo))["blocked"])
        preview = self.preview()
        workspace = start_release(self.manager, preview, preview["id"], self.tools)
        self.prepare(workspace, web=False)
        self.assertFalse(self.read(workspace)["review"])
        self.prepare(workspace)
        self.approve(workspace)
        self.finish(workspace)
        replaced = {**assets, "game-windows.zip": {**assets["game-windows.zip"], "asset_id": 999}}
        with patch("lib.publishing_release_workflow.release_catalog", return_value=[(tag, pre, replaced)]):
            with self.assertRaisesRegex(RolloutError, "tested file changed"):
                prepare_live(self.manager, self.group["id"], workspace["id"], "operator", self.tools)
        self.assertEqual(self.read(workspace)["stage"], "testing")

    def test_plan_keeps_both_browser_editions_from_sharing_one_embed(self):
        self.plan["builds"]["web"] = {"archive": "game-web.zip"}
        self.plan["itch"]["channels"]["web"] = "web"
        with self.assertRaisesRegex(RolloutError, "one browser build"):
            parse_plan(json.dumps(self.plan).encode())
        self.plan["itch"].update(demo_game="studio/demo", demo_testing_game="studio/demo-test")
        tracks = {track["name"]: track for track in parse_plan(json.dumps(self.plan).encode())}
        self.assertEqual(tracks["Demo Testing"]["itch"][0]["target"], "studio/demo-test:demo-web")

    def test_steam_readback_checks_the_exact_application_branch_and_build(self):
        branches = {"betas": {"public": {"buildid": "123"}, "testing": {"buildid": "456"}}}
        with patch("lib.publishing_steam.request", return_value=branches) as request:
            self.assertTrue(verify_live_build(self.manager, "100", "default", "123"))
            self.assertFalse(verify_live_build(self.manager, "100", "default", "456"))
            self.assertTrue(verify_live_build(self.manager, "100", "testing", "456"))
            self.assertFalse(verify_live_build(self.manager, "100", "other", "456"))
        self.assertEqual(request.call_count, 4)
        self.assertTrue(all(call.args[1:] == ("GetAppBetas", {"appid": "100"}) for call in request.call_args_list))
