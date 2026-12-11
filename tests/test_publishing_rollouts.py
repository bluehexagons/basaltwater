"""Track organization, a shared version, and one approval across destinations."""

from __future__ import annotations

import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from lib.publishing import Publishing
from lib.publishing_artifacts import complete_record
from lib.publishing_preparation import queue_preparation, work_preparations
from lib.publishing_rollouts import (
    RolloutError, approve_rollout, confirm_steam, ready_to_approve, retry_rollout_preparation,
    review_token, rollout_details, save_group, save_track, start_rollout, steam_ready,
)
from lib.publishing_store import digest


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

    def test_pending_and_failed_itch_processing_hold_the_steam_switch(self):
        for key in ("steam", "test", "linux"):
            self.prepare(key, "v1")
        rollout = self.start()
        work_preparations(self.manager)
        approved = approve_rollout(self.manager, rollout["id"], review_token(self.read(rollout)), "operator", self.tools)
        self.finish_uploads(rollout)
        test_run = next(item["run"] for item in approved["members"] if item["project"] == "test")
        for check, observation in (("queued", ""), ("observed", "failed"), ("observed", "current")):
            with self.manager.store.transaction() as db:
                run = self.manager.store.get(db, "runs", test_run)
                run.update(itch_check={"state": check}, itch_observation={"result": observation})
                self.manager.store.put(db, "runs", run)
            if observation != "current":
                self.assertFalse(steam_ready(self.read(rollout)))
                with self.assertRaises(RolloutError):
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
