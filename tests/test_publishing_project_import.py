"""Storefront and repository discovery through the publishing panel."""

from __future__ import annotations

from contextlib import contextmanager
from io import BytesIO
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock, patch

from lib.git_credentials import MANAGED_GIT_CONFIG, MANAGED_GIT_RELATIVE_DIR
from lib.publishing import steam
from lib.publishing.workflow import project_revision
from lib.publishing.auth import credential_paths
from lib.publishing.preparation import work_preparations
from lib.publishing.project_import import DiscoveryError, gogs_default_branch, itch_game
from tests import test_web_panel_publishing as panel_tests
from tests.test_publishing_github_ci import archive_bytes, release


class ProjectImportTests(unittest.TestCase):
    setUp = panel_tests.PublishingPanelTests.setUp
    handler = panel_tests.PublishingPanelTests.handler
    complete = panel_tests.PublishingPanelTests.complete

    def submit(self, step, **values):
        handler = self.handler("/actions/publishing/import", {"csrf": self.state.csrf_token, "step": step, **values})
        handler.do_POST()
        return handler

    def test_catalog_to_release_preparation(self):
        payload = archive_bytes("<title>Fixture</title>")
        metadata = release(payload, asset="web.zip")
        metadata["assets"] += [dict(metadata["assets"][0], name="no-digest.zip", digest=None),
                               dict(metadata["assets"][0], name="linux.tar.gz", id=43)]
        itch = json.dumps({"games": [
            {"url": "http://owner.itch.io/example", "title": "Example & Friends", "published": False},
            {"url": "https://elsewhere.example.test/example", "title": "Unsupported address"},
        ]}).encode()
        native = credential_paths("butler", self.home)
        native.write_text("fixture-itch-key\n")
        native.chmod(0o600)
        catalog = Mock()
        catalog.getresponse.return_value = BytesIO(itch)
        catalog.getresponse.return_value.status = 200
        status = {"type": "result", "value": {"target": "owner/example", "channels": [
            {"name": "web", "head": {"id": 21, "state": "completed", "userVersion": "1.0"},
             "pending": {"id": 22, "state": "processing", "version": 2}},
            {"name": "linux"},
        ]}}

        @contextmanager
        def github_response(path, accept, token, *, download=False, timeout=30):
            self.assertEqual(path, "/repos/example/game/releases/assets/42" if download else "/repos/example/game/releases/latest")
            yield BytesIO(payload if download else json.dumps(metadata).encode())

        with patch("lib.publishing.project_import.http.client.HTTPSConnection", return_value=catalog) as connection, \
                patch("lib.publishing.itch.executable", return_value="/fixture/butler"), \
                patch("lib.publishing.itch.run_captured", return_value=subprocess.CompletedProcess([], 0, json.dumps(status))) as run, \
                patch("lib.publishing.github._response", side_effect=github_response), \
                patch.object(self.state.publishing, "start_worker") as worker:
            start = self.handler("/publishing/import")
            start.do_GET()
            self.assertEqual(start._send.call_args.args[0], 200)
            connection.assert_not_called()
            run.assert_not_called()
            page = self.submit("catalog")._send.call_args.args[1]
            self.assertIn("Example &amp; Friends · owner/example · Unpublished", page)
            self.assertNotIn("Unsupported address", page)
            self.assertNotIn("fixture-itch-key", page)
            connection.assert_called_once_with("api.itch.io", timeout=8)
            self.assertEqual(catalog.request.call_args.args, ("GET", "/profile/games"))
            self.assertEqual(catalog.request.call_args.kwargs["headers"]["Authorization"], "Bearer fixture-itch-key")
            page = self.submit("choose", game_choice="owner/example|Example & Friends")._send.call_args.args[1]
            self.assertIn("Configure Example &amp; Friends", page)
            self.assertIn("Current · 1.0 · #21 · completed / Pending · 2 · #22 · processing", page)
            self.assertEqual(run.call_args.args[0][-2:], ["status", "owner/example"])
            settings = dict(game="owner/example", title="Example & Friends", id="example-web", channel="web",
                            github_repository="https://github.com/example/game.git")
            page = self.submit("github", **settings)._send.call_args.args[1]
            self.assertIn("v1.2.3", page)
            self.assertIn('<option value="web.zip"', page)
            self.assertIn('<option value="linux.tar.gz"', page)
            self.assertNotIn("no-digest.zip", page)
            settings["gogs_repository"] = "https://git.example.test/example/game"
            page = self.submit("review", asset_choice="web.zip", **settings)._send.call_args.args[1]
            self.assertIn("Review Example &amp; Friends", page)
            self.assertIn("owner/example:web", page)
            self.assertIn("nothing uploads until you choose to", page.lower())
            self.assertEqual(len(self.publisher.status()["projects"]), 1)
            saved = self.submit("save", github_asset="web.zip", **settings)
            self.assertEqual(saved._send.call_args.args[0], 303)
            self.assertEqual(saved._send.call_args.kwargs["headers"]["Location"], "/publishing?destination=example-web#project-example-web")
            projects = {p["id"]: p for p in self.publisher.status()["projects"]}
            self.assertEqual(projects["example-web"]["gogs_repository"], "https://git.example.test/example/game.git")
            worker.assert_not_called()
            request = self.handler("/actions/publishing/prepare", {"csrf": self.state.csrf_token,
                                   "project": "example-web", "latest": "yes"})
            request.do_POST()
            worker.assert_called_once_with(queue="preparation")
            work_preparations(self.state.publishing)
        snapshot = self.publisher.status()
        self.assertEqual(snapshot["artifacts"][0]["source"]["tag"], "v1.2.3")
        self.assertEqual(snapshot["runs"], [])

    def test_import_security_and_recovery(self):
        error = DiscoveryError("Fixture catalog unavailable")
        with patch("common.service_tools.web_panel_publishing_import.list_itch_games", side_effect=error) as catalog:
            bad = self.handler("/actions/publishing/import", {"csrf": self.state.csrf_token, "step": "catalog"}, proto="http")
            bad.do_POST()
            self.assertEqual(bad._send.call_args.args[0], 403)
            bad = self.handler("/actions/publishing/import", {"csrf": self.state.csrf_token, "step": "catalog"})
            del bad.headers["X-Basaltwater-User"]
            bad.do_POST()
            self.assertEqual(bad._send.call_args.args[0], 403)
            catalog.assert_not_called()
            page = self.submit("catalog")._send.call_args.args[1]
            self.assertIn(str(error), page)
            self.assertIn('name="step" value="choose"', page)
        fields = dict(game="owner/game", id="game", channel="web", github_repository="example/game")
        page = self.submit("save", **fields)._send.call_args.args[1]
        self.assertRegex(page, r'role="alert"[^>]*>[^<]*already in use')
        self.assertIn('name="id" type="text" value="game"', page)
        self.assertEqual(self.publisher.status()["projects"][0]["target"], "owner/game:linux")
        rejected = self.submit("gogs", **fields, gogs_repository="https://user:TOPSECRET@git.example.test/owner/game")
        self.assertNotIn("TOPSECRET", rejected._send.call_args.args[1])
        self.assertIn("credential-free Gogs HTTPS", rejected._send.call_args.args[1])
        with self.assertRaises(DiscoveryError):
            itch_game("https://wrong.itch.io.example.test/game")
        with self.assertRaises(DiscoveryError):
            itch_game("https://owner.itch.io/game#private-key")

    def test_guided_import_generates_a_free_id_and_links_an_existing_channel(self):
        fields = dict(game="owner/game", channel="web", build_root=str(self.output))
        page = self.submit("review", **fields)._send.call_args.args[1]
        self.assertIn('<dt>Destination ID</dt><dd>game-web</dd>', page)
        self.assertIn('name="suggested_id" value="game-web"', page)
        page = self.submit("edit", **fields, suggested_id="game-web")._send.call_args.args[1]
        self.assertIn('name="id" type="text" value=""', page)
        saved = self.submit("save", **fields, suggested_id="game-web")
        self.assertEqual(saved._send.call_args.kwargs["headers"]["Location"], "/publishing?destination=game-web#project-game-web")
        page = self.submit("review", game="owner/game", channel="web")._send.call_args.args[1]
        self.assertIn('href="/publishing?destination=game-web">Open the saved destination', page)
        self.assertNotIn("Save destination", page)
        page = self.submit("review", **{**fields, "game": "other/game"})._send.call_args.args[1]
        self.assertIn('<dt>Destination ID</dt><dd>game-web-2</dd>', page)
        self.publisher.save_project("game-web-2", str(self.repo), "butler", "other/game:linux")
        page = self.submit("save", **{**fields, "game": "other/game"}, suggested_id="game-web-2")._send.call_args.args[1]
        self.assertRegex(page, r'role="alert"[^>]*>[^<]*ID changed')
        self.assertIn('name="step" value="review"', page)
        self.assertNotIn('name="step" value="save"', page)

    def test_gogs_check_requires_configured_origin_and_never_configures_credentials(self):
        home = Path(self.home)
        managed = home / MANAGED_GIT_RELATIVE_DIR
        managed.mkdir(parents=True)
        config = managed / MANAGED_GIT_CONFIG
        config.write_text('[credential "https://git.example.test"]\n\tusername = fixture\n')
        config.chmod(0o600)
        reachable = subprocess.CompletedProcess([], 0, "ref: refs/heads/trunk\tHEAD\n")
        from lib.publishing.project_import import run_captured

        def run(command, **kwargs):
            if "ls-remote" in command:
                self.assertIn("http.followRedirects=false", command)
                self.assertEqual(kwargs["env"]["GIT_CONFIG_GLOBAL"], str(config))
                self.assertEqual(kwargs["env"]["GIT_ALLOW_PROTOCOL"], "https")
                return reachable
            return run_captured(command, **kwargs)

        with patch("lib.publishing.project_import.run_captured", side_effect=run) as commands:
            with self.assertRaisesRegex(DiscoveryError, "Configure HTTPS trust"):
                gogs_default_branch(home, "https://other.example.test/owner/game")
            self.assertEqual(commands.call_count, 1)
            page = self.submit("gogs", game="owner/game", id="game-web", channel="web",
                               gogs_repository="https://git.example.test/owner/game")._send.call_args.args[1]
            self.assertRegex(page, r'role="status">[^<]*\btrunk\b')
        self.assertFalse((managed / "credentials").exists())

    def test_linking_gogs_and_naming_a_destination_preserve_its_build_revision(self):
        prior = project_revision(self.project)
        edited = self.publisher.save_project("game", str(self.repo), "butler", "owner/game:linux",
                                             title="Example", gogs_repository="https://git.example.test/example/game")
        self.assertEqual(project_revision(edited), prior)
        self.assertEqual(self.publisher.status()["projects"][0]["revision"], prior)
        saved = self.publisher.save_project("game", str(self.repo), "butler", "owner/game:linux")
        self.assertEqual(saved, edited)

    def test_steam_release_can_use_an_upload_from_before_the_project_was_named(self):
        options = dict(depot="124", username="publisher")
        self.publisher.save_project("steam", str(self.repo), "steamcmd", "123", **options)
        artifact = self.publisher.prepare("steam")
        run = self.publisher.upload(artifact["id"])
        with self.publisher.store.transaction() as db:
            self.publisher.store.put(db, "runs", {**run, "state": "uploaded", "receipt": "456"})
        self.publisher.save_project("steam", str(self.repo), "steamcmd", "123", title="New name", **options)
        self.assertEqual(self.publisher.create_release(run["id"])["build_id"], "456")
        with patch.object(steam, "observe", return_value={"previous_build": "100", "observed_at": 1}):
            self.assertEqual(steam.prepare_beta(self.publisher, run["id"], "test")["build_id"], "456")
