"""Play a prepared snapshot without starting a real gateway or storefront."""

from __future__ import annotations

from http.client import HTTPConnection
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
from zipfile import ZipFile

from common.service_tools import web_panel_publishing as panel
from lib.publishing.archive import complete_archive
from lib.publishing.artifacts import complete_record
from lib.publishing.build_playtest import current_playtest, start_playtest, stop_playtest
from lib.publishing.play_server import PlayServer
from lib.publishing.workflow import Publishing
from tests import test_web_panel_publishing as fixtures


class BuildPlaytestTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.publisher = Publishing(str(self.home))
        self.repo = self.home / "repo"
        self.export = self.repo / "out"
        self.export.mkdir(parents=True)
        (self.export / "index.html").write_text('<script type="module" src="game.js"></script>')
        (self.export / "game.js").write_text("document.body.textContent = 'ready'")
        complete_record(str(self.repo), "out", "v1", ".basaltwater/publishing-complete.json")
        self.publisher.save_project("game", str(self.repo), "butler", "studio/game:web")
        self.build = self.publisher.prepare("game")
        self.key = self.build["id"]
        self.routes = []
        self.gateway = self.enterContext(patch("lib.publishing.build_playtest._gateway", side_effect=self.request))

    def request(self, *args):
        if args[0] == "routes":
            return {"routes": self.routes}
        if args[1] == "start":
            self.directory = Path(args[4])
            self.routes.append(dict(name=args[2], kind="preview", project=args[4], client_url="https://vm.example.test:8448"))
        else:
            self.assertEqual(args[1:3], ("stop", self.routes[0]["name"]))
            self.routes.clear()

    def test_snapshot_and_link_expiry(self):
        (self.export / "game.js").write_text("different")
        start_playtest(self.publisher, self.key)
        record = current_playtest(self.publisher)
        with self.assertRaises(ValueError):
            start_playtest(self.publisher, self.key)
        with PlayServer(self.directory, 0) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                prefix = urlsplit(record["url"]).path

                def get(path, code=200):
                    connection = HTTPConnection(*server.server_address, timeout=5)
                    try:
                        connection.request("GET", path)
                        response = connection.getresponse()
                        self.assertEqual(response.status, code)
                        return response.read()
                    finally:
                        connection.close()

                self.assertIn(b"<iframe", get(prefix))
                self.assertIn(b"ready", get(prefix + "game/game.js?v=1"))
                for path in ("/game/game.js", prefix + "game/%2e%2e/session.json", prefix + "game/Game.js"):
                    get(path, 404)
                server.expires = 0
                get(prefix + "game/game.js", 404)
            finally:
                server.shutdown()
                thread.join()
        with self.assertRaises(ValueError):
            stop_playtest(self.publisher, "unrelated")
        stop_playtest(self.publisher, record["name"])
        self.assertFalse(self.directory.exists())
        self.assertFalse(self.routes)
        self.assertIsNone(current_playtest(self.publisher))

    def test_archive_only_playtest_verifies_the_retained_zip(self):
        path = self.home / "build.zip"
        with ZipFile(path, "w") as archive:
            archive.writestr("index.html", "ready")
        complete_archive(str(self.home), path.name, "v1")
        self.publisher.save_project("archive", "", "butler", "studio/test:web", archive_root=str(self.home))
        build = self.publisher.prepare("archive")
        start_playtest(self.publisher, build["id"])
        self.assertEqual(next((self.directory / "payload").iterdir()).read_text(), "ready")
        stop_playtest(self.publisher, self.directory.name)
        path.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            start_playtest(self.publisher, build["id"])
        self.assertFalse(self.routes)

    def test_invalid_build_and_failed_gateway(self):
        self.publisher.save_project("other", str(self.repo), "butler", "studio/game:linux")
        with self.assertRaises(ValueError):
            start_playtest(self.publisher, self.publisher.prepare("other")["id"])
        with patch("lib.publishing.build_playtest._client_url", side_effect=ValueError):
            with self.assertRaises(ValueError):
                start_playtest(self.publisher, self.key)
        self.assertFalse(self.routes)
        self.assertFalse(self.directory.exists())
        (Path(self.build["snapshot"]) / "game.js").write_text("tampered")
        with self.assertRaises(ValueError):
            start_playtest(self.publisher, self.key)
        self.assertIsNone(current_playtest(self.publisher))


class PlaytestPanelTests(unittest.TestCase):
    handler = fixtures.PublishingPanelTests.handler
    setUp = fixtures.PublishingPanelTests.setUp
    complete = fixtures.PublishingPanelTests.complete

    def test_only_secure_playtest_controls_and_post(self):
        from common.service_tools.web_panel_service import WebPanelHandler

        self.enterContext(patch.object(WebPanelHandler, "_trusted_panel_proxy", return_value=True))
        self.publisher.save_project("browser", str(self.repo), "butler", "studio/game:web")
        (self.output / "index.html").write_text("game")
        self.complete()
        key = self.publisher.prepare("browser")["id"]
        self.assertIn("Play this build", panel.render_publishing(self.state, "", artifact_id=key))
        self.assertNotIn("Play this build", panel.render_publishing(self.state, "", artifact_id=key, read_only=True))
        action = "/actions/publishing/play-build"
        with patch("lib.publishing.build_playtest.start_playtest") as start:
            form = {"csrf": self.state.csrf_token, "artifact": key}
            self.handler(action, form, proto="http").do_POST()
            self.handler(action, {**form, "csrf": "bad"}).do_POST()
            self.handler(action, {**form, "extra": "key"}).do_POST()
            start.assert_not_called()
            self.handler(action, form).do_POST()
            start.assert_called_once_with(self.state.publishing, key)
