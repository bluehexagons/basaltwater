"""Exercise read-only launch planning and per-release evidence through the panel."""

from __future__ import annotations

import json
import re
import unittest
from unittest.mock import patch

from common.service_tools import web_panel_publishing_workflow as flow
from common.service_tools.web_panel_service import WebPanelHandler
from lib.publishing_plan import parse_plan, review_plan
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
    open = releases.ReleaseWorkflowTests.open
    build = releases.ReleaseWorkflowTests.build
    publish = releases.ReleaseWorkflowTests.publish
    start = releases.ReleaseWorkflowTests.start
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
        self.enterContext(patch("lib.publishing_release_workflow.release_catalog", return_value=[self.release]))
        self.worker = self.enterContext(patch.object(self.manager, "start_worker"))

    def post(self, **fields):
        handler = self.handler(flow.ACTION, {"csrf": self.state.csrf_token, "group": self.group["id"], **fields})
        handler.do_POST()
        return handler._send.call_args.args[1]

    def test_rehearsal_has_no_side_effects_and_rejects_stale_selection(self):
        proposal = self.preview()
        project = proposal["entries"]["testing"][0]["rows"][0]["project"]
        self.manager.draft(project["id"], "en", "<Launch>", "Body", publish_at=1000)
        self.manager.draft("game", "en", "Unrelated", "Body", publish_at=1000)
        fields = dict(step="rehearse", tag=self.release[0], scope="all", revision=proposal["id"])
        report = self.post(**fields)
        for label in ("Launch rehearsal", "game-windows.zip", "May reach players", "Manual Steamworks",
                      "Expired", "&lt;Launch&gt;", "<h2>Testing</h2>", "<h2>Default</h2>"):
            self.assertIn(label, report)
        for label in ("Unrelated", 'value="approve"', 'value="prepare"'):
            self.assertNotIn(label, report)
        self.release[2]["game-windows.zip"]["asset_id"] = 55
        self.assertIn("release changed", self.post(**fields))
        self.worker.assert_not_called()
        for kind in ("preparations", "runs", "publishing_workspaces"):
            self.assertFalse(self.records(kind))

    def test_timeline_shows_partial_uploads_and_switches_across_stages(self):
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
        self.publish(workspace, "live")
        html = flow.render_status(self.state, self.read(workspace))
        self.assertIn("Testing · Full game · testing · BuildID", html)
        self.assertIn("Default · Full game · default · BuildID", html)
        self.assertIn("Previous release kept", html)

    def test_menu_marks_the_open_step_and_keeps_the_others_available(self):
        workspace = self.start()
        self.prepare(workspace)

        def page(stage=""):
            request = self.handler(flow.href(self.group["id"], workspace["id"], stage=stage))
            request.do_GET()
            return request._send.call_args.args[1]

        def menu(body):
            steps = re.search(r'aria-label="Release steps">(.*?)</ol>', body, re.S)[1]
            return [(name, "data-state" in attributes, "aria-current" in attributes, status) for attributes, name, status in
                    re.findall(r'<li([^>]*)><h3>([^<]+)<span class="release-route-who">([^<·]+?) ·', steps)]

        body = page()
        self.assertEqual(menu(body), [("Testing", False, True, "Ready to approve"), ("Default", False, False, "Not started")])
        self.assertIn("Prepare for Default", body)
        self.assertNotIn("Suggested next", body)
        self.approve(workspace)
        self.assertIn("uploads are not finished", page())
        self.upload()
        self.assertIn("in Steamworks. Then confirm it below.", page())
        self.post(step="prepare-step", id=workspace["id"], stage="live")
        self.prepare(workspace, "live")
        self.assertEqual(menu(page("live")), [("Testing", False, False, "Switch Steam branches"), ("Default", False, True, "Ready to approve")])
        self.finish(workspace, "testing")
        body = page("testing")
        self.assertEqual(menu(body), [("Testing", True, True, "Done"), ("Default", False, False, "Ready to approve")])
        self.assertIn("Open Default", body)

    def test_one_approval_can_leave_a_destination_for_later(self):
        workspace = self.start(stage="live")
        self.prepare(workspace, "live")
        view = self.read(workspace, "live")
        html = flow.render_status(self.state, view)
        checks = re.search('name="checks" value="([a-f0-9]+)"', html)[1]
        uploads = dict(re.findall(r'name="(upload\d)" value="([^"]+)" checked', html))
        self.assertEqual(len(uploads), 2)
        fields = dict(step="approve", confirmation="yes", id=workspace["id"], stage="live", revision=view["review"], checks=checks)
        self.post(**fields)
        self.assertEqual(self.records("runs"), [])
        self.post(**fields, upload1=uploads["upload1"])
        self.assertEqual([run["project"] for run in self.records("runs")], [uploads["upload1"]])
        self.upload()
        html = flow.render_status(self.state, self.read(workspace, "live"))
        self.assertIn("Approve remaining uploads", html)
        self.assertEqual(re.findall(r'name="upload\d" value="([^"]+)"', html), [uploads["upload2"]])

    def test_approval_rechecks_writing_windows(self):
        workspace = self.start()
        self.prepare(workspace)
        view = self.read(workspace)
        html = flow.render_status(self.state, view)
        checks = re.search('name="checks" value="([a-f0-9]+)"', html)[1]
        self.manager.draft(view["current"][0]["members"][0]["project"]["id"], "en", "Launch", "Details", publish_at=100)
        response = self.post(step="approve", stage="testing", confirmation="yes", id=workspace["id"], revision=view["review"],
                             checks=checks, upload1=view["current"][0]["members"][0]["project"]["id"])
        self.assertIn("Launch checks changed", response)
        self.worker.assert_not_called()
        self.assertFalse(self.records("runs"))
