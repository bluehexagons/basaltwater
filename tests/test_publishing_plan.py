"""Repository publishing plan review and transactional import."""

from __future__ import annotations

from contextlib import contextmanager
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from lib.publishing.workflow import Publishing
from lib.publishing.plan import parse_plan, read_plan, review_plan
from lib.publishing.rollouts import RolloutError, import_github_group, save_group, save_track


def plan_bytes(*tracks):
    return json.dumps({"version": 1, "tracks": tracks}).encode()


class PublishingPlanTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.publisher = Publishing(str(self.home))
        self.group = import_github_group(self.publisher, "Studio/Game", 32, True)
        self.tools = frozenset({"steamcmd", "butler"})
        self.default = {"name": "Default", "itch": [{"target": f"studio/game:{platform}", "archive": platform + "-{tag}.zip"}
                                                      for platform in ("web", "windows", "linux")],
                        "steam": {"app": "100", "branch": "default", "depots": {"101": "win.zip", "102": "linux.zip"}}}
        self.demo = {"name": "Demo Testing", "edition": "demo", "itch": [{"target": "studio/game:demo-windows", "archive": "demo.zip"}],
                     "steam": {"app": "200", "branch": "testing", "depots": {"201": "demo.zip"}}}

    def rows(self, kind):
        with self.publisher.store.transaction() as db:
            return self.publisher.store.records(db, kind)

    def test_reviews_and_applies_mappings_using_vm_account_and_archive_storage(self):
        self.publisher.save_project("web", "", "butler", "studio/game:web", github_repository="studio/game",
                                    github_asset="previous.zip", github_storage="/mnt/custom", github_attest=True, hidden=True)
        with self.publisher.store.transaction() as db:
            self.publisher.store.put(db, "settings", {"id": "github-archive-default", "mount": "/mnt/releases"})
            self.publisher.store.put(db, "accounts", {"id": "steamcmd", "username": "gamebuilder"})
        raw = plan_bytes(self.default, self.demo)

        @contextmanager
        def respond(path, accept, token, *, timeout):
            self.assertEqual(path, "/repos/Studio/Game/contents/.basaltwater/publishing.json")
            self.assertEqual(accept, "application/vnd.github.raw+json")
            self.assertEqual(token, "fixture-token")
            self.assertEqual(timeout, 7)
            yield BytesIO(raw)

        with patch("lib.publishing.github._release_token", return_value="fixture-token"), patch("lib.publishing.github._response", side_effect=respond):
            group, tracks = read_plan(self.publisher, self.group["id"])
        before = self.rows("projects")
        review = review_plan(self.publisher, group, tracks, self.tools)
        self.assertEqual(self.rows("projects"), before)
        self.assertEqual(self.rows("publishing_tracks"), [])
        with self.assertRaisesRegex(RolloutError, "changed"):
            review_plan(self.publisher, group, parse_plan(plan_bytes(self.default)), self.tools, expected=review)
        review_plan(self.publisher, group, tracks, self.tools, expected=review)
        projects = {item["target"]: item for item in self.rows("projects")}
        panel_tracks = {item["name"]: item for item in self.rows("publishing_tracks")}
        self.assertEqual(panel_tracks["Demo Testing"]["edition"], "demo")
        self.assertEqual(panel_tracks["Demo Testing"]["steam"], projects["200"]["id"])
        self.assertEqual(set(panel_tracks["Default"]["destinations"]), {projects[key]["id"] for key in
                         ("100", "studio/game:web", "studio/game:windows", "studio/game:linux")})
        self.assertEqual(projects["100"]["github_depot_assets"], {"101": "win.zip", "102": "linux.zip"})
        self.assertEqual(projects["200"]["github_asset"], "demo.zip")
        self.assertEqual(projects["100"]["username"], "gamebuilder")
        self.assertEqual(projects["studio/game:linux"]["github_storage"], "/mnt/releases")
        self.assertEqual(projects["studio/game:web"]["github_storage"], "/mnt/custom")
        self.assertTrue(projects["studio/game:web"]["github_attest"])
        self.assertTrue(projects["studio/game:web"]["hidden"])
        self.assertEqual(projects["studio/game:web"]["github_asset"], "web-{tag}.zip")
        self.assertEqual(self.rows("preparations"), [])
        self.assertEqual(self.rows("runs"), [])
        again = review_plan(self.publisher, group, tracks, self.tools)
        review_plan(self.publisher, group, tracks, self.tools, expected=again)
        self.assertEqual({item["name"]: item["id"] for item in self.rows("publishing_tracks")},
                         {key: item["id"] for key, item in panel_tracks.items()})

    def test_rejects_overlapping_tracks_and_leaves_existing_settings_intact(self):
        self.publisher.save_project("conflict", "", "butler", "studio/game:demo-windows", github_repository="Studio/Game",
                                    github_asset="existing.zip")
        other = save_group(self.publisher, "Another project")
        save_track(self.publisher, other["id"], "Demo", "", "", ["conflict"], edition="demo")
        before = self.rows("projects")
        with self.assertRaisesRegex(RolloutError, "one project"):
            review_plan(self.publisher, self.group, parse_plan(plan_bytes(self.default, self.demo)), self.tools,
                        steam_username="gamebuilder")
        self.assertEqual(self.rows("projects"), before)
        self.assertEqual(len(self.rows("publishing_tracks")), 1)

    def test_itch_goes_first_without_a_testing_page_and_leaves_a_saved_default(self):
        plan = {"version": 2, "builds": {"windows": {"archive": "win.zip"}},
                "itch": {"game": "studio/game", "channels": {"windows": "windows"}},
                "steam": {"full": {"app": "100", "depots": {"101": "windows"}}}}

        def apply():
            tracks = parse_plan(json.dumps(plan).encode())
            review = review_plan(self.publisher, self.group, tracks, self.tools, steam_username="gamebuilder")
            review_plan(self.publisher, self.group, tracks, self.tools, steam_username="gamebuilder", expected=review)
            return {track["name"]: track for track in self.rows("publishing_tracks")}

        before = apply()
        self.assertEqual(set(before), {"Default"})
        steam = before["Default"]["steam"]
        channel, = set(before["Default"]["destinations"]) - {steam}
        plan["steam"]["full"]["testing_branch"] = "testing"
        after = apply()
        self.assertEqual({name: track["destinations"] for name, track in after.items()},
                         {"itch.io": [channel], "Testing": [steam], "Default": [steam]})
        self.assertEqual(after["Default"]["id"], before["Default"]["id"])
        plan["itch"]["testing_game"] = "studio/playtest"
        tracks = {track["name"]: track for track in parse_plan(json.dumps(plan).encode())}
        self.assertEqual(set(tracks), {"Testing", "Default"})
        self.assertEqual(tracks["Default"]["itch"][0]["target"], "studio/game:windows")

    def test_shared_steam_mappings_require_reviewing_every_affected_branch(self):
        self.publisher.save_project("steam", "", "steamcmd", "100", depot="101", username="gamebuilder",
                                    extra_depots="102", github_repository="Studio/Game", github_private=True,
                                    github_depot_assets="101=previous-win.zip\n102=previous-linux.zip")
        save_track(self.publisher, self.group["id"], "Default", "steam", "default", [])
        save_track(self.publisher, self.group["id"], "Testing", "steam", "testing", [])
        before = self.rows("projects")
        with self.assertRaisesRegex(RolloutError, "Include all tracks using Steam app 100"):
            review_plan(self.publisher, self.group, parse_plan(plan_bytes(self.default)), self.tools)
        self.assertEqual(self.rows("projects"), before)
        testing = {"name": "Testing", "steam": {**self.default["steam"], "branch": "testing"}}
        tracks = parse_plan(plan_bytes(self.default, testing))
        review = review_plan(self.publisher, self.group, tracks, self.tools)
        review_plan(self.publisher, self.group, tracks, self.tools, expected=review)
        steam = next(project for project in self.rows("projects") if project["id"] == "steam")
        self.assertEqual(steam["github_depot_assets"], self.default["steam"]["depots"])

    def test_rejects_duplicate_targets_and_executable_or_vm_local_fields(self):
        for raw, error in ((plan_bytes({**self.default, "command": "./publish"}), "Check the fields"),
                           (plan_bytes({**self.default, "steam": {**self.default["steam"], "username": "builder"}}), "Check the fields"),
                           (plan_bytes(self.default, {**self.demo, "itch": self.default["itch"]}), "its own itch.io channels"),
                           (plan_bytes(self.default, {**self.demo, "steam": {**self.default["steam"], "branch": "testing"}}), "separate AppID")):
            with self.subTest(error=error), self.assertRaisesRegex(RolloutError, error):
                parse_plan(raw)
