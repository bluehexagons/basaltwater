"""Track organization, a shared version, and one approval across destinations."""

from __future__ import annotations

import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from lib.publishing import Publishing
from lib.publishing_artifacts import complete_record
from lib.publishing_auth import credential_paths
from lib.publishing_preparation import queue_preparation, work_preparations
from lib.publishing_rollouts import (
    RolloutError, approve_rollout, confirm_previous, confirm_steam, import_github_group, link_github_destination, project_organization,
    ready_to_approve, retry_rollout_preparation,
    review_token, rollout_details, save_group, save_track, start_rollout, steam_ready,
)
from lib.publishing_store import digest
from lib.publishing_worker import work


class RolloutTests(unittest.TestCase):
    tools = frozenset({"butler", "steamcmd"})

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.manager = Publishing(str(self.home))
        self.group = save_group(self.manager, "Example Game")
        for key, provider, target in (("steam", "steamcmd", "123"), ("test", "butler", "studio/game:test"),
                                      ("web", "butler", "studio/game:web"), ("linux", "butler", "studio/game:linux")):
            repository = self.home / key
            (repository / "export").mkdir(parents=True)
            (repository / "export" / "game.bin").write_bytes(b"build")
            self.manager.save_project(key, str(repository), provider, target,
                                      **({"depot": "124", "username": "operator"} if key == "steam" else {}))
        self.track = save_track(self.manager, self.group["id"], "Testing", "steam", "testing", ["test", "linux"])

    def prepare(self, key, version):
        complete_record(str(self.home / key), "export", version, ".basaltwater/publishing-complete.json")

    def start(self, track=None, version="v1"):
        track = track or self.track
        return start_rollout(self.manager, track["id"], digest(track), version, self.tools)

    def read(self, rollout):
        return rollout_details(self.manager, rollout["id"])

    def finish_uploads(self, rollout):
        with self.manager.store.transaction() as db:
            current = self.manager.store.get(db, "rollouts", rollout["id"])
            for member in current["members"]:
                run = self.manager.store.get(db, "runs", member["run"])
                if run["state"] == "queued":
                    run.update(state="uploaded", receipt="42" if member["provider"] == "steamcmd" else "43")
                    self.manager.store.put(db, "runs", run)

    def test_github_import_can_attach_to_an_existing_group_without_duplicates(self):
        group = import_github_group(self.manager, "Team/Snake-Game", 42, True, group_id=self.group["id"])
        self.assertEqual(group["title"], self.group["title"])
        self.assertEqual(import_github_group(self.manager, "team/snake-game", 42, True), group)
        renamed = save_group(self.manager, "New display name", group["id"])
        self.assertEqual(renamed["github_repository"], "Team/Snake-Game")
        other = save_group(self.manager, "Other")
        with self.assertRaisesRegex(RolloutError, "already has a publishing project"):
            import_github_group(self.manager, "Team/Snake-Game", 42, True, group_id=other["id"])
        with self.assertRaisesRegex(RolloutError, "different GitHub repository"):
            import_github_group(self.manager, "Team/Snake-Game", 43, True)

    def test_github_project_links_two_providers_and_prepares_the_same_tag(self):
        group = import_github_group(self.manager, "Team/Snake-Game", 42, True)
        itch = link_github_destination(self.manager, group["id"], "butler", "Default", "",
                                      storefront_target="studio/snake:web", asset="web-{tag}.zip")
        track = link_github_destination(self.manager, group["id"], "steamcmd", "default", "public",
                                       storefront_target="456", depot="457", username="operator",
                                       extra_depots="458", depot_assets="457=win-{tag}.zip\n458=linux-{tag}.zip")
        self.assertEqual((track["id"], track["branch"]), (itch["id"], "default"))
        self.assertEqual(len(track["destinations"]), 2)
        testing = link_github_destination(self.manager, group["id"], "steamcmd", "Testing", "testing",
                                         existing=track["steam"])
        self.assertEqual(testing["steam"], track["steam"])
        rollout = self.start(track, "v1.2.3")
        with self.manager.store.transaction() as db:
            for member in rollout["members"]:
                record = self.manager.store.get(db, "projects", member["project"])
                self.assertEqual((record["github_repository"], record["github_private"]), ("Team/Snake-Game", True))
                request = self.manager.store.get(db, "preparations", member["preparation"])
                self.assertEqual(request["state"], "queued")
        self.assertEqual({member["mode"] for member in rollout["members"]}, {"github"})
        self.assertEqual(self.manager.status(include_tools=False)["runs"], [])

    def test_multiple_steam_depots_require_saved_mappings_for_track_preparation(self):
        group = import_github_group(self.manager, "Team/Snake-Game", 42, False)
        track = link_github_destination(self.manager, group["id"], "steamcmd", "Default", "default",
                                       storefront_target="456", depot="457", username="operator",
                                       extra_depots="458", asset="win.zip")
        with self.assertRaisesRegex(RolloutError, "Set a release archive"):
            self.start(track)
        self.assertEqual(self.manager.status(include_tools=False)["preparations"], [])

    def test_link_failure_rolls_back_destination_and_rejects_mismatched_sources(self):
        group = import_github_group(self.manager, "Team/Snake-Game", 42, False)
        track = link_github_destination(self.manager, group["id"], "steamcmd", "Default", "default",
                                       storefront_target="456", depot="457", username="operator", asset="win.zip")
        with self.assertRaisesRegex(RolloutError, "already has a Steam"):
            link_github_destination(self.manager, group["id"], "steamcmd", "Default", "testing",
                                    storefront_target="500", depot="501", username="operator", asset="win.zip")
        self.assertNotIn("500", {item["target"] for item in self.manager.status(include_tools=False)["projects"]})
        self.manager.save_project("different", "", "butler", "studio/other:web",
                                  github_repository="Team/Other", github_asset="web.zip")
        with self.assertRaisesRegex(RolloutError, "project’s GitHub repository"):
            save_track(self.manager, group["id"], "Testing", "", "", ["different"])
        with self.assertRaisesRegex(RolloutError, "project’s GitHub repository"):
            link_github_destination(self.manager, group["id"], "butler", "Default", "", existing="different")
        settings = {"github_repository": "Team/Snake-Game", "github_asset": "game-win.zip", "depot": "457", "username": "operator"}
        with self.assertRaisesRegex(RolloutError, "before changing its storefront target"):
            self.manager.save_project(track["steam"], "", "steamcmd", "987", **settings)
        with self.assertRaisesRegex(RolloutError, "project’s GitHub repository"):
            self.manager.save_project(track["steam"], "", "steamcmd", "456", **{**settings, "github_repository": "Team/Other"})
        with self.manager.store.transaction() as db:
            original = self.manager.store.get(db, "projects", track["steam"])
        self.assertEqual((original["target"], original["github_repository"], original["github_asset"]), ("456", "Team/Snake-Game", "win.zip"))
        saved = self.manager.save_project(track["steam"], "", "steamcmd", "456", **settings)
        self.assertEqual(saved["github_asset"], "game-win.zip")
        self.assertEqual(self.start(track)["members"][0]["target"], "456")
        with self.manager.store.transaction() as db:
            self.manager.store.put(db, "projects", {**saved, "github_repository": "Team/Other"})
        with self.assertRaisesRegex(RolloutError, "different GitHub repository"):
            self.start(track)

    def test_project_organization_keeps_the_latest_rollout_for_each_track(self):
        other = save_track(self.manager, self.group["id"], "Default", "", "", ["web"])
        with self.manager.store.transaction() as db:
            for number in range(34):
                track = self.track if number < 2 else other
                self.manager.store.put(db, "rollouts", {"id": f"release-{number}", "version": f"v{number}",
                                                         "track": track, "group_title": self.group["title"], "created": number})
            older = self.manager.store.get(db, "rollouts", "release-0")
            self.manager.store.put(db, "rollouts", {**older, "approved_by": "operator"})
        _, _, recent, latest = project_organization(self.manager)
        self.assertEqual(len(recent), 30)
        self.assertTrue(all(item["track"] == other["id"] for item in recent))
        self.assertEqual(latest[self.track["id"]]["version"], "v1")
        self.assertEqual(latest[other["id"]]["version"], "v33")

    def test_rollout_waits_for_matching_builds_then_reuses_steam_upload_for_default(self):
        for key in ("steam", "test", "linux", "web"):
            self.prepare(key, "v0" if key == "linux" else "v1")
        rollout = self.start()
        self.assertEqual(self.start()["id"], rollout["id"])
        work_preparations(self.manager)
        details = self.read(rollout)
        self.assertFalse(ready_to_approve(details))
        with self.assertRaisesRegex(RolloutError, "blocked destination"):
            approve_rollout(self.manager, rollout["id"], review_token(details), "operator", self.tools)
        self.assertEqual(self.manager.status(include_tools=False)["runs"], [])
        self.prepare("linux", "v1")
        retry_rollout_preparation(self.manager, rollout["id"], "linux", self.tools)
        work_preparations(self.manager)
        details = self.read(rollout)
        self.assertTrue(ready_to_approve(details))
        approve_rollout(self.manager, rollout["id"], review_token(details), "operator", self.tools)
        self.assertFalse(steam_ready(self.read(rollout)))
        self.finish_uploads(rollout)
        self.assertTrue(steam_ready(self.read(rollout)))
        with self.assertRaisesRegex(RolloutError, "exact BuildID"):
            confirm_steam(self.manager, rollout["id"], "99", "operator")
        beta = confirm_steam(self.manager, rollout["id"], "42", "operator")
        self.assertEqual((beta["branch"], beta["state"]), ("testing", "operator-confirmed"))

        default = save_track(self.manager, self.group["id"], "Default", "steam", "public", ["web"])
        second = self.start(default)
        work_preparations(self.manager)
        approve_rollout(self.manager, second["id"], review_token(self.read(second)), "operator", self.tools)
        self.finish_uploads(second)
        with self.assertRaisesRegex(RolloutError, "onto previous"):
            confirm_steam(self.manager, second["id"], "42", "operator")
        confirm_previous(self.manager, second["id"], "41", "operator")
        stable = confirm_steam(self.manager, second["id"], "42", "operator")
        self.assertEqual((stable["branch"], stable["run"]), ("default", beta["run"]))
        self.assertEqual(confirm_steam(self.manager, second["id"], "42", "operator")["id"], stable["id"])
        runs = self.manager.status(include_tools=False)["runs"]
        self.assertEqual({run["project"] for run in runs}, {"steam", "test", "web", "linux"})
        self.assertTrue(all(run["operation"] == "upload" for run in runs))

    def test_prepare_rolls_back_if_one_destination_is_busy(self):
        self.manager.save_project("test", "", "butler", "studio/game:test",
                                  github_repository="studio/game", github_asset="game-{tag}.zip")
        first = queue_preparation(self.manager, "test", tag="v0")
        with self.assertRaisesRegex(RolloutError, "current|different preparation"):
            self.start()
        self.assertEqual([row["id"] for row in self.manager.status(include_tools=False)["preparations"]], [first["id"]])

    def test_unchanged_itch_build_gets_the_new_rollout_version_and_steam_reuses_its_upload(self):
        for key in ("steam", "test", "linux"):
            self.prepare(key, "v1")
        first = self.start()
        work_preparations(self.manager)
        approved = approve_rollout(self.manager, first["id"], review_token(self.read(first)), "operator", self.tools)
        first_runs = {item["project"]: item["run"] for item in approved["members"]}

        (self.home / "linux/export/game.bin").write_bytes(b"new Linux build")
        for key in first_runs:
            self.prepare(key, "v2")
        second = self.start(version="v2")
        work_preparations(self.manager)
        self.assertFalse(ready_to_approve(self.read(second)))
        self.finish_uploads(first)
        details = self.read(second)
        self.assertTrue(ready_to_approve(details))
        self.assertEqual({run["build_id"] for run in self.manager.status(include_tools=False)["runs"]}, {"v1"})
        approved = approve_rollout(self.manager, second["id"], review_token(details), "operator", self.tools)
        second_runs = {item["project"]: item["run"] for item in approved["members"]}
        self.assertEqual(second_runs["steam"], first_runs["steam"])
        self.assertNotEqual(second_runs["test"], first_runs["test"])
        self.assertNotEqual(second_runs["linux"], first_runs["linux"])
        self.assertFalse(steam_ready(self.read(second)))

        identity = credential_paths("butler", self.home)
        identity.write_text("disposable test credential")
        identity.chmod(0o600)
        with (
            patch("lib.publishing_worker.os.geteuid", return_value=1000),
            patch("lib.publishing_worker.executable", return_value="/fixture/butler"),
            patch("lib.publishing_worker.execute", return_value={"state": "uploaded", "receipt": "44"}) as execute,
        ):
            work(self.manager, queue="dispatch")
        self.assertEqual(execute.call_count, 2)
        self.assertEqual({call.args[2][-3] for call in execute.call_args_list}, {"studio/game:test", "studio/game:linux"})
        self.assertTrue(all(call.args[2][-2:] == ["--userversion", "v2"] for call in execute.call_args_list))
        self.assertTrue(all("--if-changed" not in call.args[2] for call in execute.call_args_list))

    def test_pending_and_failed_itch_processing_hold_the_steam_switch(self):
        for key in ("steam", "test", "linux"):
            self.prepare(key, "v1")
        rollout = self.start()
        work_preparations(self.manager)
        approved = approve_rollout(self.manager, rollout["id"], review_token(self.read(rollout)), "operator", self.tools)
        self.finish_uploads(rollout)
        test_run = next(item["run"] for item in approved["members"] if item["project"] == "test")
        for check, observation, head in (
            ("queued", "current", "43"), ("observed", "failed", "40"),
            ("observed", "processing", "40"), ("failed", "queued", "40"), ("observed", "reported", "43"),
            ("observed", "not-reported", "40"), ("observed", "not-reported", ""), ("observed", "current", "43"),
        ):
            with self.subTest(check=check, observation=observation, head=head):
                with self.manager.store.transaction() as db:
                    run = self.manager.store.get(db, "runs", test_run)
                    run.update(itch_check={"state": check, "automatic_ended": check != "queued"},
                               itch_observation={"result": observation, "head_build_id": head})
                    self.manager.store.put(db, "runs", run)
                ready = check == "observed" and (observation == "current" or not head)
                self.assertEqual(steam_ready(self.read(rollout)), ready)
                if not ready:
                    with self.assertRaisesRegex(RolloutError, "itch.io processing checks"):
                        confirm_steam(self.manager, rollout["id"], "42", "operator")
        self.assertTrue(steam_ready(self.read(rollout)))
        save_track(self.manager, self.group["id"], "Testing", "steam", "preview", ["test", "linux"],
                   track_id=self.track["id"], expected=digest(self.track))
        self.assertFalse(steam_ready(self.read(rollout)))

    def test_track_and_membership_validation(self):
        with self.assertRaisesRegex(RolloutError, "separate testing"):
            save_track(self.manager, self.group["id"], "Default", "", "", ["linux"])
        other = save_group(self.manager, "Other")
        with self.assertRaisesRegex(RolloutError, "one project"):
            save_track(self.manager, other["id"], "Default", "steam", "default", [])
        track = save_track(self.manager, self.group["id"], "Preview", "steam", "preview", ["test", "linux"],
                           track_id=self.track["id"], expected=digest(self.track))
        self.assertNotEqual(digest(self.track), digest(track))
        with self.assertRaisesRegex(RolloutError, "track changed"):
            self.start()

    def test_github_destinations_pin_one_tag_with_distinct_archive_patterns(self):
        for key, provider, target, asset in (
            ("steam", "steamcmd", "123", "steam-{tag}.zip"), ("test", "butler", "studio/game:test", "web.zip"),
        ):
            self.manager.save_project(key, "", provider, target,
                                      github_repository="studio/game", github_asset=asset,
                                      **({"depot": "124", "username": "operator"} if key == "steam" else {}))
        with patch("lib.publishing_preparation.resolve_release", side_effect=ValueError("Fixture download omitted")) as resolve:
            self.start()
            work_preparations(self.manager)
        self.assertEqual({(args[1], args[2], args[3]) for args, _ in resolve.call_args_list},
                         {("studio/game", "v1", "steam-{tag}.zip"), ("studio/game", "v1", "web.zip")})
