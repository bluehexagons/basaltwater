"""Combined GitHub release setup and approval across editions, with every step available in any order."""

from __future__ import annotations

import json
import tempfile
import unittest
from itertools import permutations
from unittest.mock import patch

from lib.publishing.workflow import Publishing
from lib.publishing.dashboard import dashboard
from lib.publishing.itch_first import create_itch_tracks, itch_first_options, itch_first_revision
from lib.publishing.plan import parse_plan, review_plan
from lib.publishing.release_workflow import (
    STAGES, check_stage_channels, confirm_stage_previous, confirm_stage_steam, hold_stage, prepare_stage, release_preview, resume_upload,
    stage_itch_uploads, start_release, upload_prepared, upload_stage, workspace_details,
)
from lib.publishing.rollouts import (
    RolloutError, approve_rollout, confirm_steam, import_github_group, pending_previous_branch, pending_steam_branches, ready_uploads,
    review_token, save_track,
)
from lib.publishing.steam import PreviousBuildMismatch, previous_build, verify_live_build
from lib.publishing.store import digest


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

    def read(self, workspace, stage=""):
        return workspace_details(self.manager, self.group["id"], workspace["id"], stage)

    def records(self, kind):
        with self.manager.store.transaction() as db:
            return self.manager.store.records(db, kind)

    def start(self, scope="all", *, stage="", repeat=""):
        preview = self.preview(scope)
        return start_release(self.manager, preview, preview["id"], self.tools, stage=stage, repeat=repeat)

    def open(self, workspace, stage, release=None):
        with patch("lib.publishing.release_workflow.release_catalog", return_value=[release or self.release]):
            prepare_stage(self.manager, self.group["id"], workspace["id"], stage, self.tools)

    def one_click(self, stage="testing", *, scope="all", repeat=""):
        """Start a step the way its button does: prepare the files, then upload them."""
        preview = self.preview(scope)
        return start_release(self.manager, preview, preview["id"], self.tools, stage=stage, repeat=repeat, upload_as="operator")

    def settle(self):
        """Run what the preparation worker does after each finished build."""
        with patch.object(self.manager, "start_worker") as worker:
            upload_prepared(self.manager)
        return worker.called

    def queued(self):
        return [run for run in self.records("runs") if run["state"] == "queued"]

    def prepare(self, workspace, stage="", *, skip="", web=True):
        details = self.read(workspace, stage)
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
                                "digest": digest([self.release[0], source["asset"], filename]),
                                "github_provenance": {"commit": "a" * 40}, "source": source}
                    self.manager.store.put(db, "artifacts", artifact)
                    self.manager.store.put(db, "preparations", {**request, "state": "ready", "artifact": key})

    def approve(self, workspace, stage="", *, only=None):
        view = self.read(workspace, stage)
        upload_stage(self.manager, self.group["id"], workspace["id"], view["stage"], view["review"], "operator", self.tools, only=only)

    def upload(self):
        with self.manager.store.transaction() as db:
            for index, run in enumerate(reversed(self.manager.store.records(db, "runs")), 1):
                if run["state"] == "queued":
                    self.manager.store.put(db, "runs", {**run, "state": "uploaded", "receipt": str(index),
                                                       "itch_observation": {"result": "current"}})

    def finish(self, workspace, stage="", previous="900"):
        self.upload()
        for rollout in self.read(workspace, stage)["current"]:
            if not rollout["rollout"]["track"]["steam"]:
                continue
            args = self.manager, self.group["id"], workspace["id"], rollout["rollout"]["id"]
            if pending_previous_branch(rollout):
                confirm_stage_previous(*args, previous, "operator")
            for branch in pending_steam_branches(rollout):
                confirm_stage_steam(*args, self.build(rollout), "operator",
                                    version_branch="" if branch == rollout["rollout"]["track"]["branch"] else branch)

    def build(self, rollout):
        return next(item["run"]["receipt"] for item in rollout["members"] if item["member"]["provider"] == "steamcmd")

    def publish(self, workspace, stage, previous="900"):
        """Run one step from start to finish, whatever the others are doing."""
        self.open(workspace, stage)
        self.prepare(workspace, stage)
        self.approve(workspace, stage)
        self.finish(workspace, stage, previous)

    def test_one_request_prepares_and_uploads_a_step_when_every_build_is_ready(self):
        workspace = self.one_click()
        self.assertFalse(self.settle())
        self.prepare(workspace, skip="demo")
        self.assertFalse(self.settle())
        self.assertEqual(self.records("runs"), [])
        self.assertTrue(self.read(workspace)["waiting"])
        self.prepare(workspace)
        self.assertTrue(self.settle())
        self.assertEqual(len(self.queued()), 4)
        self.assertEqual({run["approved_by"] for run in self.queued()}, {"operator"})
        self.assertFalse(self.read(workspace)["waiting"])
        # Looking again never uploads twice.
        self.assertFalse(self.settle())
        self.assertEqual(len(self.records("runs")), 4)

    def test_one_failed_build_keeps_the_whole_step_back_until_it_is_fixed(self):
        workspace = self.one_click()
        self.prepare(workspace)
        with self.manager.store.transaction() as db:
            request = self.manager.store.records(db, "preparations")[0]
            failed = {key: value for key, value in request.items() if key != "artifact"}
            self.manager.store.put(db, "preparations", {**failed, "state": "failed", "message": "Download stopped"})
        self.assertFalse(self.settle())
        self.assertEqual(self.records("runs"), [])
        self.assertFalse(self.read(workspace)["waiting"])
        with self.manager.store.transaction() as db:
            self.manager.store.put(db, "preparations", request)
        resume_upload(self.manager, workspace["id"], "testing", "operator", request["project"])
        self.assertTrue(self.settle())
        self.assertEqual(len(self.queued()), 4)

    def test_a_held_step_keeps_its_builds_and_uploads_only_on_request(self):
        workspace = self.one_click()
        hold_stage(self.manager, self.group["id"], workspace["id"], "testing")
        self.prepare(workspace)
        self.assertFalse(self.settle())
        self.assertEqual(self.records("runs"), [])
        self.approve(workspace)
        self.assertEqual(len(self.queued()), 4)

    def test_default_reuses_the_steam_builds_from_testing_in_one_request(self):
        workspace = self.one_click()
        self.prepare(workspace)
        self.settle()
        self.finish(workspace)
        with patch("lib.publishing.release_workflow.release_catalog", return_value=[self.release]):
            prepare_stage(self.manager, self.group["id"], workspace["id"], "live", self.tools, upload_as="operator")
        self.prepare(workspace, "live")
        self.assertTrue(self.settle())
        self.assertEqual({run["project_config"]["provider"] for run in self.queued()}, {"butler"})
        self.finish(workspace, "live")
        self.assertTrue(self.read(workspace, "live")["complete"])

    def test_changed_settings_stop_a_waiting_upload(self):
        workspace = self.one_click()
        self.prepare(workspace)
        with self.manager.store.transaction() as db:
            track = next(item for item in self.manager.store.records(db, "publishing_tracks") if item["branch"] == "testing")
            self.manager.store.put(db, "publishing_tracks", {**track, "branch": "staging"})
        self.assertFalse(self.settle())
        self.assertEqual(self.records("runs"), [])
        self.assertFalse(self.read(workspace)["waiting"])

    def test_fixing_one_destination_leaves_the_ones_set_aside_alone(self):
        workspace = self.start(stage="live")
        self.prepare(workspace, "live")
        members = [item["member"]["project"] for details in self.read(workspace, "live")["current"] for item in details["members"]]
        self.approve(workspace, "live", only={members[0]})
        self.upload()
        resume_upload(self.manager, workspace["id"], "live", "operator", members[1])
        self.assertTrue(self.settle())
        self.assertEqual([run["project"] for run in self.queued()], [members[1]])

    def test_a_build_prepared_before_notes_became_optional_still_uploads(self):
        workspace = self.start()
        self.prepare(workspace)
        with self.manager.store.transaction() as db:
            for artifact in self.manager.store.records(db, "artifacts"):
                self.manager.store.put(db, "artifacts", {**artifact, "public_text": ["patch-notes.txt"]})
        self.approve(workspace)
        self.assertEqual(len(self.queued()), 4)

    def test_adding_testing_leaves_an_open_default_approval_alone(self):
        testing = [track for track in self.records("publishing_tracks") if track["branch"] == "testing"]
        with self.manager.store.transaction() as db:
            for track in testing:
                db.execute("DELETE FROM records WHERE kind='publishing_tracks' AND id=?", (track["id"],))
        workspace = self.start()
        self.prepare(workspace)
        before = self.read(workspace)
        self.assertEqual(before["stage"], "live")
        with self.manager.store.transaction() as db:
            for track in testing:
                self.manager.store.put(db, "publishing_tracks", track)
        after = self.read(workspace)
        self.assertEqual(after["outdated"], {"testing"})
        self.assertEqual(after["review"], before["review"])
        self.approve(workspace)
        self.assertTrue(self.records("runs"))
        with self.assertRaisesRegex(RolloutError, "started without that step"):
            self.open(workspace, "testing")
        self.assertEqual(self.read(self.start())["stage"], "testing")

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
        with self.assertRaisesRegex(RolloutError, "settings or files changed"):
            confirm_stage_steam(self.manager, self.group["id"], workspace["id"], rollout, "123", "operator", checked=True)
        self.assertEqual(self.records("releases"), [])

    def version_plan(self):
        self.plan["steam"]["full"].update(version_branch="v{major}.{minor}.x", stable_line="1.2")
        tracks = parse_plan(json.dumps(self.plan).encode())
        token = review_plan(self.manager, self.group, tracks, self.tools, steam_username="operator")
        review_plan(self.manager, self.group, tracks, self.tools, steam_username="operator", expected=token)

    def test_testing_and_version_branches_are_offered_together_and_recorded_in_any_order(self):
        self.version_plan()
        preview = self.preview("full")
        self.assertEqual(preview["plan"]["testing"][0]["version_branch"], "v1.2.x")
        self.assertNotIn("version_branch", preview["plan"]["live"][0])
        workspace = self.start("full")
        self.prepare(workspace)
        self.approve(workspace)
        self.upload()
        details = self.read(workspace)["current"][0]
        self.assertEqual(pending_steam_branches(details), ["testing", "v1.2.x"])
        args = self.manager, self.group["id"], workspace["id"], details["rollout"]["id"]
        build = self.build(details)
        with self.assertRaises(RolloutError):
            confirm_stage_steam(*args, build, "operator", version_branch="v1.1.x")
        with self.assertRaises(RolloutError):
            confirm_stage_steam(*args, "999", "operator", version_branch="v1.2.x")
        for _ in range(2):
            confirm_stage_steam(*args, build, "operator", version_branch="v1.2.x")
        self.assertEqual(pending_steam_branches(self.read(workspace)["current"][0]), ["testing"])
        self.assertFalse(self.read(workspace)["complete"])
        self.publish(workspace, "live")
        self.assertTrue(self.read(workspace)["finished"])
        self.assertEqual(self.read(workspace)["stage"], "testing")
        confirm_stage_steam(*args, build, "operator")
        self.assertTrue(self.read(workspace, "testing")["complete"])
        self.assertEqual(len(self.records("releases")), 3)
        self.assertEqual(len({switch["run"] for switch in self.records("releases")}), 1)

    def test_default_and_its_version_branch_switch_in_either_order_without_testing(self):
        self.plan["itch"].pop("testing_game")
        for edition in self.plan["steam"].values():
            edition.pop("testing_branch")
        with self.manager.store.transaction() as db:
            for track in self.manager.store.records(db, "publishing_tracks"):
                db.execute("DELETE FROM records WHERE kind='publishing_tracks' AND id=?", (track["id"],))
        self.version_plan()
        workspace = self.start("full")
        self.prepare(workspace)
        self.approve(workspace)
        self.upload()
        details = self.read(workspace)["current"][0]
        self.assertEqual(pending_steam_branches(details), ["v1.2.x", "default"])
        args = self.manager, self.group["id"], workspace["id"], details["rollout"]["id"]
        confirm_stage_steam(*args, self.build(details), "operator")
        self.assertFalse(self.read(workspace)["complete"])
        confirm_stage_steam(*args, self.build(details), "operator", version_branch="v1.2.x")
        self.assertTrue(self.read(workspace)["finished"])

    def itch_first(self, *, testing_pages=False):
        """Move the public channels into their own stage, as the panel does."""
        if not testing_pages:
            with self.manager.store.transaction() as db:
                for track in self.manager.store.records(db, "publishing_tracks"):
                    if track["branch"] == "testing":
                        self.manager.store.put(db, "publishing_tracks", {**track, "destinations": [track["steam"]]})
        with self.manager.store.transaction() as db:
            tracks = self.manager.store.records(db, "publishing_tracks")
            projects = {item["id"]: item for item in self.manager.store.records(db, "projects")}
        options = itch_first_options(self.group, tracks, projects)
        return options, itch_first_revision(self.group, options)

    def separate_itch(self):
        _, revision = self.itch_first()
        create_itch_tracks(self.manager, self.group["id"], revision, set())

    def test_itch_gets_its_own_step_and_is_suggested_first(self):
        self.version_plan()
        options, revision = self.itch_first()
        self.assertEqual(set(options), {"full", "demo"})
        channels = {edition: {item["id"] for item in option["channels"]} for edition, option in options.items()}
        create_itch_tracks(self.manager, self.group["id"], revision, set())
        with self.assertRaisesRegex(RolloutError, "project changed"):
            create_itch_tracks(self.manager, self.group["id"], revision, set())
        tracks = {track["name"]: track for track in self.records("publishing_tracks")}
        self.assertEqual(set(tracks["itch.io"]["destinations"]), channels["full"])
        self.assertEqual(set(tracks["Demo itch.io"]["destinations"]), channels["demo"])
        self.assertEqual(tracks["Default"]["destinations"], [tracks["Default"]["steam"]])
        self.assertEqual(tracks["Default"]["version_branch"], "v{major}.{minor}.x")
        preview = self.preview("full")
        self.assertEqual([stage for stage in STAGES if preview["route"][stage]], ["itch", "testing", "live"])
        workspace = self.start("full")
        self.prepare(workspace)
        self.assertEqual(self.read(workspace)["stage"], "itch")
        self.approve(workspace)
        self.assertEqual({run["project_config"]["provider"] for run in self.records("runs")}, {"butler"})
        self.upload()
        view = self.read(workspace)
        self.assertEqual((view["complete"], view["finished"], view["next"]), (True, False, "testing"))
        uploaded = len(self.records("runs"))
        for _ in range(2):
            self.open(workspace, "testing")
        self.publish(workspace, "testing")
        self.assertEqual(len(self.records("runs")), uploaded + 1)
        self.publish(workspace, "live")
        self.assertTrue(self.read(workspace)["finished"])
        self.assertEqual(len(self.records("runs")), uploaded + 1)

    def test_every_step_runs_on_its_own_in_any_order(self):
        self.separate_itch()
        for number, order in enumerate(permutations(STAGES)):
            with self.subTest(order=order):
                self.release = release_fixture(tag=f"v1.2.{number}")
                workspace = self.start("full", stage=order[0])
                for index, stage in enumerate(order):
                    self.publish(workspace, stage, "900" if number == 0 else "")
                    self.assertTrue(self.read(workspace, stage)["complete"])
                    self.assertEqual(set(self.read(workspace)["steps"]), set(order[:index + 1]))
                self.assertTrue(self.read(workspace)["finished"])

    def test_all_steps_can_be_open_at_once(self):
        self.separate_itch()
        workspace = self.start("full", stage="live")
        self.open(workspace, "itch")
        self.open(workspace, "testing")
        self.assertEqual(self.records("runs"), [])
        for stage in ("testing", "live", "itch"):
            self.prepare(workspace, stage)
        self.approve(workspace, "live")
        self.assertEqual([run["project_config"]["provider"] for run in self.records("runs")], ["steamcmd"])
        self.approve(workspace, "itch")
        self.finish(workspace, "live")
        self.assertTrue(self.read(workspace, "live")["complete"])
        self.assertFalse(self.read(workspace, "testing")["complete"])

    def test_one_destination_can_be_approved_and_finished_on_its_own(self):
        workspace = self.start("full", stage="live")
        self.prepare(workspace)
        members = {item["member"]["provider"]: item for item in self.read(workspace)["current"][0]["members"]}
        with self.assertRaisesRegex(RolloutError, "at least one destination"):
            self.approve(workspace, only=set())
        with self.assertRaisesRegex(RolloutError, "at least one destination"):
            self.approve(workspace, only={"unknown"})
        self.approve(workspace, only={members["steamcmd"]["member"]["project"]})
        self.assertEqual([run["project_config"]["provider"] for run in self.records("runs")], ["steamcmd"])
        self.finish(workspace)
        view = self.read(workspace)
        self.assertTrue(view["current"][0]["release"])
        self.assertFalse(view["complete"])
        self.approve(workspace, only={members["butler"]["member"]["project"]})
        self.upload()
        self.assertTrue(self.read(workspace)["complete"])

    def test_itch_first_is_not_offered_when_a_testing_page_is_set_up(self):
        self.assertEqual(self.itch_first(testing_pages=True)[0], {})

    def test_prerelease_can_use_every_step_with_a_note(self):
        self.separate_itch()
        self.release = (self.release[0], True, self.release[2])
        self.assertIn("prerelease", " ".join(self.preview("full")["notes"]))
        workspace = self.start("full", stage="itch")
        self.publish(workspace, "live")
        self.assertTrue(self.read(workspace)["finished"])

    def publish_default(self, previous):
        workspace = self.start("full")
        self.publish(workspace, "testing")
        self.open(workspace, "live")
        self.prepare(workspace, "live")
        self.approve(workspace, "live")
        if previous is not None:
            self.finish(workspace, "live", previous)
        return workspace

    def test_the_outgoing_build_can_be_recorded_on_previous_before_or_after_default(self):
        workspace = self.publish_default(None)
        self.upload()
        self.assertTrue(all(track.get("previous_branch") is None for track in self.records("publishing_tracks")))
        rollout = self.read(workspace)["current"][0]
        build = self.build(rollout)
        args = self.manager, self.group["id"], workspace["id"], rollout["rollout"]["id"]
        with self.assertRaisesRegex(RolloutError, "not the new BuildID"):
            confirm_stage_previous(*args, build, "operator")
        with self.assertRaisesRegex(RolloutError, "numeric BuildID"):
            confirm_stage_previous(*args, "latest", "operator")
        confirm_stage_steam(*args, build, "operator")
        view = self.read(workspace, "live")
        self.assertTrue(view["complete"])
        self.assertEqual(pending_previous_branch(view["current"][0]), "previous")
        for _ in range(2):
            confirm_stage_previous(*args, "900", "operator")
        with self.assertRaisesRegex(RolloutError, "different build"):
            confirm_stage_previous(*args, "901", "operator")
        kept = next(iter(dashboard(self.manager)[self.group["id"]]["previous"].values()))
        self.assertEqual((kept["branch"], kept["build_id"]), ("previous", "900"))

    def test_next_default_release_names_the_build_to_keep(self):
        first = self.publish_default("")
        with self.manager.store.transaction() as db:
            for run in self.manager.store.records(db, "runs"):
                if run["project_config"]["provider"] == "steamcmd":
                    self.manager.store.put(db, "runs", {**run, "receipt": "555"})
            for switch in self.manager.store.records(db, "releases"):
                self.manager.store.put(db, "releases", {**switch, "build_id": "555"})
        self.release = release_fixture(tag="v1.2.4")
        workspace = self.publish_default(None)
        self.upload()
        details = self.read(workspace)["current"][0]
        self.assertEqual((details["on_default"].receipt, details["on_default"].version), ("555", "v1.2.3"))
        args = self.manager, self.group["id"], workspace["id"], details["rollout"]["id"]
        confirm_stage_steam(*args, self.build(details), "operator")
        # The replaced build is still named after Default has moved on.
        details = self.read(workspace, "live")["current"][0]
        self.assertEqual((details["on_default"].receipt, details["on_default"].version), ("555", "v1.2.3"))
        confirm_stage_previous(*args, "555", "operator")
        self.assertEqual(self.read(workspace, "live")["current"][0]["rollout"]["previous"]["version"], "v1.2.3")
        self.assertFalse(pending_previous_branch(self.read(first, "live")["current"][0]))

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
        with patch("lib.publishing.steam.request", return_value={"betas": branches}):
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
            self.assertEqual(previous_build(self.manager, "100", "previous", "13", "12"), "12")
            with self.assertRaisesRegex(PreviousBuildMismatch, "replaced BuildID 11"):
                previous_build(self.manager, "100", "previous", "13", "11")
            del branches["previous"]
            with self.assertRaisesRegex(PreviousBuildMismatch, "Default already has"):
                previous_build(self.manager, "100", "previous", "13")

    def test_wrong_version_can_test_but_cannot_prepare_default(self):
        self.version_plan()
        self.release = release_fixture(tag="v1.20.4")
        preview = self.preview("full")
        self.assertFalse(preview["errors"]["testing"])
        self.assertIn("limited to 1.2.x", preview["errors"]["live"])
        with self.assertRaisesRegex(RolloutError, "limited to 1.2.x"):
            start_release(self.manager, preview, preview["id"], self.tools, stage="live")
        workspace = start_release(self.manager, preview, preview["id"], self.tools)
        self.prepare(workspace)
        self.approve(workspace)
        self.finish(workspace)
        review = dashboard(self.manager)[self.group["id"]]["reviews"][workspace["id"]]
        self.assertEqual(review["status"], "Testing done")
        self.assertFalse(review["promote"])
        with self.assertRaisesRegex(RolloutError, "limited to 1.2.x"):
            self.open(workspace, "live")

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

    def test_one_approval_per_stage_reuses_steam_builds_and_pins_the_archives(self):
        preview = self.preview()
        self.assertFalse(any(preview["errors"].values()))
        workspace = start_release(self.manager, preview, preview["id"], self.tools)
        self.assertEqual(start_release(self.manager, preview, preview["id"], self.tools), workspace)
        self.prepare(workspace, skip="demo")
        self.assertEqual([details["rollout"]["track"].get("edition", "full") for details in self.read(workspace)["ready"]], ["full"])
        self.assertEqual(self.records("runs"), [])
        self.prepare(workspace)
        details = self.read(workspace)["current"][0]
        with self.assertRaisesRegex(RolloutError, "project’s release page"):
            approve_rollout(self.manager, details["rollout"]["id"], review_token(details), "operator", self.tools)
        self.approve(workspace)
        self.assertEqual(len(self.records("runs")), 4)
        self.finish(workspace)
        self.assertTrue(self.read(workspace)["complete"])
        _, testing_revision = stage_itch_uploads(self.read(workspace))
        self.open(workspace, "live")
        self.prepare(workspace)
        self.approve(workspace)
        self.assertEqual(len(self.records("runs")), 6)
        self.assertEqual(len([run for run in self.records("runs") if run["project_config"]["provider"] == "steamcmd"]), 2)
        self.finish(workspace)
        self.assertEqual(self.read(workspace)["stage"], "live")
        self.assertTrue(self.read(workspace)["complete"])
        args = self.manager, self.group["id"], workspace["id"]
        with self.assertRaisesRegex(RolloutError, "uploads changed"):
            check_stage_channels(*args, "live", testing_revision, self.tools)
        self.assertFalse(any("itch_check" in run for run in self.records("runs")))
        # An earlier step stays available after a later one is done.
        check_stage_channels(*args, "testing", testing_revision, self.tools)
        self.assertEqual(sum("itch_check" in run for run in self.records("runs")), 2)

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
        self.open(original, "live")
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
                self.open(review, "live")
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
        self.assertIn("studio/game:demo-web", self.read(original, "live")["replaced"])
        self.assertFalse(self.read(review, "live")["replaced"])
        history = dashboard(self.manager)[self.group["id"]]["reviews"]
        self.assertEqual(history[original["id"]]["status"], "Past release")
        self.assertTrue(history[original["id"]]["complete"])
        self.assertEqual(len(self.records("releases")), 8)

    def test_replaced_itch_channel_is_reported_and_can_be_published_again(self):
        preview = self.preview()
        group = self.group["id"]
        original = self.start()
        self.publish(original, "testing")

        def replace_head(result):
            run = next(item["run"] for item in self.read(original)["current"][0]["members"]
                       if item["member"]["provider"] == "butler")
            with self.manager.store.transaction() as db:
                run["itch_observation"] = {"result": result, "head_build_id": "789"}
                self.manager.store.put(db, "runs", run)

        replace_head("not-reported")
        self.assertTrue(self.read(original)["replaced"])
        # Whatever happened to the testing page, Default is a separate step.
        self.publish(original, "live")
        replace_head("failed")
        self.assertFalse(self.read(original, "live")["complete"])
        replace_head("not-reported")
        summary = dashboard(self.manager, group)[group]["history"][0]
        self.assertTrue(summary["replaced"])
        self.assertEqual(summary["status"], "Past release")
        review = start_release(self.manager, preview, preview["id"], self.tools, repeat=original["id"])
        self.assertEqual(self.read(review)["stage"], "testing")
        self.assertEqual(len(self.records("runs")), 6)

    def test_replaced_testing_channel_can_be_published_again_with_a_fresh_approval(self):
        group = self.group["id"]
        original = self.start()
        with self.assertRaises(RolloutError):
            self.start(repeat=original["id"])
        self.publish(original, "testing")
        run = next(row for row in self.records("runs") if row["project_config"]["provider"] == "butler")
        with self.manager.store.transaction() as db:
            run["itch_observation"] = {"result": "not-reported", "head_build_id": "789"}
            self.manager.store.put(db, "runs", run)
        summary = dashboard(self.manager)[group]["history"][0]
        self.assertFalse(summary["promote"])
        self.assertTrue(summary["replaced"])
        review = self.start(repeat=original["id"])
        self.prepare(review)
        self.assertEqual(len(self.records("runs")), 4)
        self.assertFalse(self.read(review)["complete"])
        self.approve(review)
        queued = [row for row in self.records("runs") if row["state"] == "queued"]
        self.assertEqual(len(queued), 2)
        self.assertTrue(all(row["project_config"]["provider"] == "butler" for row in queued))
        self.finish(review)
        self.assertTrue(dashboard(self.manager)[group]["history"][0]["promote"])

    def test_newer_testing_upload_is_reported_without_stopping_default(self):
        preview = self.preview()
        group = self.group["id"]
        workspace = self.start()
        self.publish(workspace, "testing")
        run = next(row for row in self.records("runs") if row["project_config"]["target"].endswith(":windows"))
        with self.manager.store.transaction() as db:
            self.manager.store.put(db, "runs", {**run, "id": "standalone", "created": run["created"] + 1,
                                                 "receipt": "789", "build_id": "v2"})
        self.assertEqual(self.read(workspace)["replaced"], ["studio/game-test:windows"])
        summary = dashboard(self.manager)[group]["history"][0]
        self.assertFalse(summary["promote"])
        self.assertTrue(summary["replaced"])
        restarted = start_release(self.manager, preview, preview["id"], self.tools, repeat=workspace["id"])
        self.assertNotEqual(restarted["id"], workspace["id"])
        self.publish(workspace, "live")
        self.assertTrue(self.read(workspace, "live")["complete"])

    def test_only_a_new_build_on_the_same_steam_branch_replaces_testing(self):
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
            self.assertEqual(bool(self.read(workspace)["replaced"]), changed)
            self.assertEqual(dashboard(self.manager)[group]["history"][0]["promote"], not changed)

    def test_default_approval_covers_current_builds_on_only_the_selected_channels_and_branches(self):
        preview = self.preview("full")
        workspace = start_release(self.manager, preview, preview["id"], self.tools)
        self.prepare(workspace)
        self.approve(workspace)
        self.finish(workspace)
        group = self.group["id"]
        self.open(workspace, "live")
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
        with self.assertRaisesRegex(RolloutError, "changed since you opened this page"):
            upload_stage(self.manager, group, workspace["id"], "live", changed["review"], "operator", self.tools)
        self.assertFalse(any(run["state"] == "queued" for run in self.records("runs")))
        self.approve(workspace)
        self.assertEqual(sum(run["state"] == "queued" for run in self.records("runs")), 1)

    def test_changed_default_settings_only_hold_up_default(self):
        preview = self.preview()
        group = self.group["id"]
        workspace = self.start()
        self.prepare(workspace)
        with self.manager.store.transaction() as db:
            track = self.manager.store.get(db, "publishing_tracks", preview["plan"]["live"][0]["track"])
            destination = self.manager.store.get(db, "projects", track["destinations"][-1])
            self.manager.store.put(db, "projects", {**destination, "github_asset": "another.zip"})
        self.approve(workspace)
        self.finish(workspace)
        summary = dashboard(self.manager)[group]["history"][0]
        self.assertFalse(summary["changed"])
        self.assertFalse(summary["promote"])
        self.assertEqual(self.read(workspace)["outdated"], {"live"})
        with patch("lib.publishing.release_workflow.release_catalog") as lookup:
            with self.assertRaisesRegex(RolloutError, "Default settings changed"):
                prepare_stage(self.manager, group, workspace["id"], "live", self.tools)
            lookup.assert_not_called()
        self.assertEqual(list(self.read(workspace)["steps"]), ["testing"])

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
            self.assertEqual(dashboard(self.manager)[self.group["id"]]["history"][0]["status"],
                             "Needs attention" if result == "failed" else "Switch Steam branch")
            self.assertEqual(bool(self.read(workspace)["replaced"]), replaced)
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
        self.open(workspace, "live")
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
            upload_stage(self.manager, self.group["id"], again["id"], view["stage"], view["review"], "operator", self.tools)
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

    def test_changed_asset_needs_a_new_review_and_missing_demo_can_be_excluded(self):
        tag, pre, assets = self.release
        without_demo = {name: asset for name, asset in assets.items() if "demo" not in name}
        self.assertTrue(all(self.preview(release=(tag, pre, without_demo))["errors"][stage] for stage in ("testing", "live")))
        self.assertFalse(any(self.preview("full", (tag, pre, without_demo))["errors"].values()))
        preview = self.preview()
        workspace = start_release(self.manager, preview, preview["id"], self.tools)
        self.prepare(workspace, web=False)
        view = self.read(workspace)
        self.assertTrue(view["web_missing"])
        self.assertNotIn("studio/game-test:demo-web",
                         [item["member"]["target"] for details in view["ready"] for item in ready_uploads(details)])
        self.prepare(workspace)
        self.approve(workspace)
        self.finish(workspace)
        replaced = {**assets, "game-windows.zip": {**assets["game-windows.zip"], "asset_id": 999}}
        with self.assertRaisesRegex(RolloutError, "file in this release changed"):
            self.open(workspace, "live", (tag, pre, replaced))
        self.assertEqual(list(self.read(workspace)["steps"]), ["testing"])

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
        with patch("lib.publishing.steam.request", return_value=branches) as request:
            self.assertTrue(verify_live_build(self.manager, "100", "default", "123"))
            self.assertFalse(verify_live_build(self.manager, "100", "default", "456"))
            self.assertTrue(verify_live_build(self.manager, "100", "testing", "456"))
            self.assertFalse(verify_live_build(self.manager, "100", "other", "456"))
        self.assertEqual(request.call_count, 4)
        self.assertTrue(all(call.args[1:] == ("GetAppBetas", {"appid": "100"}) for call in request.call_args_list))
