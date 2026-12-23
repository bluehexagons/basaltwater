"""Runner controls use the publishing panel's authenticated form path."""

from __future__ import annotations

import re
import unittest
from unittest.mock import patch

from common.service_tools.web_panel_features import PanelFeatures
from common.service_tools.web_panel_service import WebPanelHandler
from lib.publishing.rollouts import import_github_group
from lib.publishing.runners import dispatch_waiting, pool_for, revision
from tests import test_web_panel_publishing as panel_tests
from tests.test_publishing_runners import runner


class RunnerPanelTests(unittest.TestCase):
    handler = panel_tests.PublishingPanelTests.handler
    complete = panel_tests.PublishingPanelTests.complete

    def setUp(self):
        panel_tests.PublishingPanelTests.setUp(self)
        self.enterContext(patch.object(self.state, "features", return_value=PanelFeatures(tools=frozenset({"gh", "butler"}))))
        self.enterContext(patch.object(WebPanelHandler, "_trusted_panel_proxy", return_value=True))
        self.group = import_github_group(self.publisher, "studio/game", 42, True)
        self.url = "/publishing?view=runners&group=" + self.group["id"]
        self.token = self.enterContext(patch("lib.publishing.runners._github_token", return_value="fixture"))
        self.metadata = self.enterContext(patch("lib.publishing.runners._metadata", side_effect=self.read))
        self.send = self.enterContext(patch("lib.publishing.runners._send", return_value=("queued", 123)))
        self.busy = False

    def read(self, path, token, timeout):
        item = runner(1)
        item["busy"] = self.busy
        item["name"] = "North <Builder>"
        return {"/repos/studio/game": {"private": True, "id": 42, "full_name": "studio/game", "default_branch": "main"},
                "/repos/studio/game/actions/runners?per_page=100": {"total_count": 1, "runners": [item]},
                "/repos/studio/game/actions/workflows/build.yml": {"path": ".github/workflows/build.yml", "state": "active"},
                "/repos/studio/game/actions/runs/123": {"id": 123, "status": "completed", "conclusion": "success"}}[path]

    def page(self, url=None, proto="https"):
        handler = self.handler(url or self.url, proto=proto)
        handler.do_GET()
        self.assertEqual(handler._send.call_args.args[0], 200)
        return handler._send.call_args.args[1]

    def post(self, action, proto="https", **fields):
        with self.publisher.store.transaction() as db:
            current = revision(self.group, pool_for(db, self.group["id"]))
        data = {"group": self.group["id"], "csrf": self.state.csrf_token, "revision": current, **fields}
        handler = self.handler("/actions/publishing/runner-" + action, data, proto=proto)
        handler.do_POST()
        return handler

    def test_registration_build_status_and_review(self):
        self.assertIn("Find runners", self.page())
        self.token.assert_not_called()
        self.post("refresh").send_header.assert_any_call("Location", self.url)
        page = self.page()
        self.assertIn("North &lt;Builder&gt;", page)
        self.assertNotIn("North <Builder>", page)
        self.assertIn('value="1:export-1"', page)
        self.post("register", choice="1:export-1", workflow="build.yml").send_header.assert_any_call("Location", self.url)
        self.assertIn("Start build", self.page())
        jobs = self.page("/publishing?view=build-jobs")
        self.assertIn("GitHub Actions · studio/game · build.yml", jobs)
        self.assertIn("data-publishing-build-jobs", jobs)
        self.post("build", workflow="build.yml", version="v2").send_header.assert_any_call("Location", self.url + "#build-requests")
        page = self.page()
        self.assertIn('href="https://github.com/studio/game/actions/runs/123"', page)
        self.assertIn("Reserved", page)
        self.assertNotIn("Unregister", page)
        key = re.search(r'name="job" value="([0-9a-f]+)"', page)[1]
        self.post("check", job=key).send_response.assert_called_once_with(303)
        self.assertIn("Passed", self.page())
        self.assertIn("Unregister", self.page())
        self.send.assert_called_once()
        with self.publisher.store.transaction() as db:
            self.assertEqual(self.publisher.store.records(db, "runs"), [])

    def test_waiting_list_can_be_cancelled_and_dispatches_without_browser(self):
        self.busy = True
        self.post("refresh")
        self.post("register", choice="1:export-1", workflow="build.yml")
        for version in ("v1", "v2"):
            self.post("build", workflow="build.yml", version=version)
        page = self.page()
        self.assertIn("Queue position 2", page)
        self.assertIn("Next check scheduled", page)
        self.assertIn("Cancel request", page)
        self.assertNotIn("Release reservation", page)
        key = re.search(r'name="job" value="([0-9a-f]+)"', page)[1]
        self.post("cancel", job=key, csrf="bad")._send.assert_called_once()
        self.assertIn("Queue position 2", self.page())
        self.post("cancel", job=key).send_header.assert_any_call("Location", self.url + "#build-requests")
        self.assertIn("Cancelled", self.page())
        self.assertNotIn("Queue position 2", self.page())
        with patch("lib.publishing.runners.now", return_value=2**32):
            with patch("lib.publishing.runners._metadata", side_effect=TimeoutError("private diagnostic")):
                dispatch_waiting(self.publisher)
        self.assertIn("retry automatically", self.page())
        self.assertNotIn("private diagnostic", self.page())
        self.send.assert_not_called()
        self.busy = False
        with patch("lib.publishing.runners.now", return_value=2**32 + 100):
            dispatch_waiting(self.publisher)
        self.assertEqual(self.send.call_args.args[1]["version"], "v2")
        self.assertIn("Queued on GitHub", self.page())
        self.assertNotIn("Cancel request", self.page())

    def test_https_csrf_single_fields_and_secret_free_errors(self):
        for args, code in [({"proto": "http"}, 403), ({"csrf": "wrong"}, 403),
                           ({"group": ["a", "b"]}, 400), ({"token": "secret"}, 400)]:
            self.assertEqual(self.post("refresh", **args)._send.call_args.args[0], code)
        self.assertNotIn("Find runners", self.page(proto="http"))
        self.token.assert_not_called()
        self.metadata.side_effect = ValueError("sensitive provider response")
        failure = self.post("refresh")
        status, body = failure._send.call_args.args[:2]
        self.assertEqual(status, 422)
        self.assertIn("Check the private repository", body)
        self.assertNotIn("sensitive provider response", body)
        self.send.assert_not_called()
