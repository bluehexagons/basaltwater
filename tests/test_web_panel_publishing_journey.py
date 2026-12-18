"""Exercise read-only launch planning and per-release evidence through the panel."""

from __future__ import annotations

import json
import re
import unittest
from unittest.mock import patch

from common.service_tools import web_panel_publishing_workflow as flow
from common.service_tools.web_panel_service import WebPanelHandler
from lib.publishing_plan import parse_plan, review_plan
from lib.publishing_release_workflow import advance_release
from lib.publishing_rollouts import import_github_group
from tests import test_publishing_release_workflow as releases
from tests import test_web_panel_publishing as panel


class JourneyTests(unittest.TestCase):
    handler = panel.PublishingPanelTests.handler
    complete = panel.PublishingPanelTests.complete
    preview = releases.ReleaseWorkflowTests.preview
    prepare = releases.ReleaseWorkflowTests.prepare
    approve = releases.ReleaseWorkflowTests.approve
    upload = releases.ReleaseWorkflowTests.upload
    finish = releases.ReleaseWorkflowTests.finish
    read = releases.ReleaseWorkflowTests.read
    records = releases.ReleaseWorkflowTests.records

    def setUp(self):
        panel.PublishingPanelTests.setUp(self)
        self.enterContext(patch.object(WebPanelHandler, "_trusted_panel_proxy", return_value=True))
        self.manager = self.state.publishing
        self.group = import_github_group(self.manager, "Studio/Game", 42, True)
        self.tools = self.state.features().tools
        self.release = releases.release_fixture()
        plan = {"version": 2, "builds": {"windows": {"archive": "game-windows.zip"}},
                "itch": {"game": "studio/game", "testing_game": "studio/playtest", "channels": {"windows": "windows"}},
                "steam": {"full": {"app": "100", "depots": {"101": "windows"}, "testing_branch": "testing"}}}
        tracks = parse_plan(json.dumps(plan).encode())
        token = review_plan(self.manager, self.group, tracks, self.tools, steam_username="operator")
        review_plan(self.manager, self.group, tracks, self.tools, steam_username="operator", expected=token)
        self.enterContext(patch.object(flow, "release_catalog", return_value=[self.release]))
        self.worker = self.enterContext(patch.object(self.manager, "start_worker"))

    def post(self, **fields):
        handler = self.handler(flow.ACTION, {"csrf": self.state.csrf_token, "group": self.group["id"], **fields})
        handler.do_POST()
        return handler._send.call_args.args[1]

    def start(self):
        proposal = self.preview()
        return flow.start_release(self.manager, proposal, proposal["id"], self.tools)

    def test_rehearsal_has_no_side_effects_and_rejects_stale_selection(self):
        proposal = self.preview()
        project = proposal["entries"]["testing"][0]["rows"][0]["project"]
        self.manager.draft(project["id"], "en", "<Launch>", "Body", publish_at=1000)
        self.manager.draft("game", "en", "Unrelated", "Body", publish_at=1000)
        fields = dict(step="rehearse", tag=self.release[0], scope="all", revision=proposal["id"])
        report = self.post(**fields)
        for label in ("Launch rehearsal", "game-windows.zip", "May reach players", "Manual Steamworks",
                      "Expired", "&lt;Launch&gt;", "Testing · Approve", "Default · Approve"):
            self.assertIn(label, report)
        for label in ("Unrelated", 'value="approve"', 'value="prepare"'):
            self.assertNotIn(label, report)
        self.release[2]["game-windows.zip"]["asset_id"] = 55
        self.assertIn("release changed", self.post(**fields))
        self.worker.assert_not_called()
        for kind in ("preparations", "runs", "publishing_workspaces"):
            self.assertFalse(self.records(kind))

    def test_timeline_shows_partial_upload_and_playtest_across_stages(self):
        workspace = self.start()
        self.prepare(workspace)
        self.approve(workspace)
        with self.manager.store.transaction() as db:
            run = self.manager.store.records(db, "runs")[0]
            self.manager.store.put(db, "runs", {**run, "state": "unknown"})
        html = flow.render_status(self.state, self.read(workspace))
        self.assertLess(html.index("Preparation requested"), html.index("Build prepared"))
        for label in ("Release timeline · v1.2.3", "Preparation requested", "Build prepared", "Uploads approved",
                      "Reconcile the upload for", "Reconciliation needed", "run=" + run["id"]):
            self.assertIn(label, html)
        with self.manager.store.transaction() as db:
            self.manager.store.put(db, "runs", run)
        self.finish(workspace)
        with patch("lib.publishing_release_workflow.release_catalog", return_value=[self.release]):
            advance_release(self.manager, self.group["id"], workspace["id"], "testing", "operator", self.tools)
        html = flow.render_status(self.state, self.read(workspace))
        self.assertLess(html.index("Steam switch recorded"), html.index("Playtest confirmed"))
        self.assertIn("Default · Full game", html)

    def test_status_names_the_current_step_and_what_is_left(self):
        workspace = self.start()
        self.prepare(workspace)

        def steps():
            page = self.handler(flow.href(self.group["id"], workspace["id"]))
            page.do_GET()
            body = page._send.call_args.args[1]
            return re.findall(r'<li data-state="(\w+)"[^>]*><h3>([^<]+)', body), body

        self.assertEqual(steps()[0], [("now", "Testing"), ("later", "Your playtest"), ("later", "Default")])
        self.approve(workspace)
        self.assertIn("approved uploads are not finished", steps()[1])
        self.upload()
        self.assertIn("record each switch below", steps()[1])
        self.finish(workspace)
        self.assertEqual(steps()[0], [("done", "Testing"), ("now", "Your playtest"), ("later", "Default")])

    def test_approval_rechecks_writing_windows(self):
        workspace = self.start()
        self.prepare(workspace)
        view = self.read(workspace)
        html = flow.render_status(self.state, view)
        checks = re.search('name="checks" value="([a-f0-9]+)"', html)[1]
        self.manager.draft(view["current"][0]["members"][0]["project"]["id"], "en", "Launch", "Details", publish_at=100)
        response = self.post(step="approve", confirmation="yes", id=workspace["id"], revision=view["review"], checks=checks)
        self.assertIn("Launch checks changed", response)
        self.worker.assert_not_called()
        self.assertFalse(self.records("runs"))
