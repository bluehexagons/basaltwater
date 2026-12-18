"""Human review, secret handling, TLS and escaped translation panel boundaries."""

from __future__ import annotations

from contextlib import contextmanager
from email.message import Message
import hashlib
import html
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import time
from types import SimpleNamespace
import unittest
import urllib.parse
from unittest.mock import Mock, patch
from zipfile import ZipFile

from common.service_tools import web_panel_service as panel
from common.service_tools import web_panel_publishing as view
from common.service_tools import web_panel_publishing_git as git_projects
from common.service_tools import web_panel_publishing_github as github_projects
from common.service_tools.web_panel_features import PanelFeatures
from lib.publishing import project_revision, upload_identity
from lib.publishing_archive import complete_archive
from lib.publishing_artifacts import complete_record
from lib.publishing_auth import PublishingAuth, credential_paths
from lib.publishing_build_status import project_build_sources
from lib.publishing_git_project import review_git_project
from lib.publishing_github import GitHubSignInRequired, ReleaseImportError
from lib.publishing_itch import queue_check, work_check
from lib.publishing_plan import parse_plan, review_plan
from lib.publishing_preparation import work_preparations
from lib.publishing_rollouts import approve_rollout, confirm_steam, import_github_group, remove_track, review_token, rollout_details, save_group, save_track, start_rollout
from lib.publishing_steam import set_api_key_from_panel
from lib.publishing_store import digest, file_lock
from lib.publishing_worker import work
from tests import test_publishing as fixtures
from tests.test_publishing_github_ci import archive_bytes, release
from tests.test_publishing_release_workflow import release_fixture


class PublishingPanelTests(unittest.TestCase):
    complete = fixtures.PublishingTests.complete
    approve = fixtures.PublishingTests.approve

    def setUp(self):
        fixtures.PublishingTests.setUp(self)
        self.enterContext(patch("lib.publishing_github._github_token", side_effect=ReleaseImportError("Fixture is signed out")))
        self.enterContext(patch("lib.publishing_preparation.release_provenance", return_value={}))
        self.state = panel.WebPanelState({"host": "vm.example.test", "username": "operator", "system_type": "agent_vm",
            "features": {}, "services": [], "access": [], "panel_url": "https://vm.example.test/"}, agent_home=str(self.home))
        self.assertEqual(self.state.publishing.home, self.home)
        self.enterContext(patch.object(self.state, "features", return_value=PanelFeatures(tools=frozenset({"butler", "steamcmd", "codex"}))))
        self.state.publishing_auth = SimpleNamespace(views=lambda: [], begin=Mock())
        nonroot = patch.object(panel.os, "geteuid", return_value=1000)
        nonroot.start()
        self.addCleanup(nonroot.stop)

    def handler(self, action, values=None, proto="https"):
        handler = object.__new__(panel.WebPanelHandler)
        handler.state = self.state
        handler.path = action
        body = urllib.parse.urlencode(values or {}, doseq=True).encode()
        handler.rfile = BytesIO(body)
        handler.headers = Message()
        handler.headers["Content-Length"] = str(len(body))
        handler.headers["X-Forwarded-Proto"] = proto
        handler.headers["X-Basaltwater-User"] = "operator"
        handler._send = Mock()
        handler._send_json = Mock()
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        return handler

    def test_import_github_and_connect_storefronts_from_the_panel(self):
        self.enterContext(patch.object(self.state, "features", return_value=PanelFeatures(
            tools=frozenset({"butler", "steamcmd", "gh"}))))
        self.enterContext(patch.object(panel.WebPanelHandler, "_trusted_panel_proxy", return_value=True))
        page = self.handler("/publishing")
        page.do_GET()
        self.assertIn('href="/publishing/github-project">Import from GitHub', page._send.call_args.args[1])

        def post(**fields):
            handler = self.handler(github_projects.ACTION, {"csrf": self.state.csrf_token, **fields})
            handler.do_POST()
            return handler._send.call_args

        repo = {"id": 42, "name": "Studio/Snake", "private": True}
        with patch.object(self.state.git_settings, "github_repository_info", return_value=repo) as lookup:
            imported = post(step="import", github_repository="https://github.com/studio/snake")
            duplicate = post(step="import", github_repository="Studio/Snake")
        lookup.assert_any_call("studio/snake")
        self.assertEqual(imported.args[0], panel.HTTPStatus.SEE_OTHER)
        location = imported.kwargs["headers"]["Location"]
        self.assertEqual(duplicate.kwargs["headers"]["Location"], location)
        group = location.split("#publishing-project-")[1]
        page = self.handler(location.split("#")[0])
        page.do_GET()
        body = page._send.call_args.args[1]
        self.assertIn("Studio/Snake</a>", body)
        self.assertIn("Set up publishing", body)
        settings = self.handler(f"/publishing?view=project-settings&group={group}")
        settings.do_GET()
        body = settings._send.call_args.args[1]
        self.assertIn(f"?group={group}&amp;provider=butler", body)
        self.assertIn(f"?group={group}&amp;provider=steamcmd", body)
        with self.publisher.store.transaction() as db:
            self.publisher.store.put(db, "settings", {"id": "github-archive-default", "mount": "/mnt/publishing"})

        with patch.object(github_projects, "release_choices", return_value=("v1.2", ["snake-web-v1.2.zip"])) as archives:
            catalog = post(step="releases", group=group, provider="butler", game="https://studio.itch.io/snake",
                           channel="web", track="Default", prerelease="yes")
        archives.assert_called_once_with(self.home, "Studio/Snake", private=True, prerelease=True)
        self.assertIn("snake-web-{tag}.zip", catalog.args[1])
        self.assertIn('value="https://studio.itch.io/snake"', catalog.args[1])
        self.assertIn('name="github_storage" type="text" value="/mnt/publishing"', catalog.args[1])
        itch_fields = dict(step="create", group=group, provider="butler", game="studio/snake", channel="web",
                           track="Default", asset_choice="snake-web-{tag}.zip")
        invalid_storage = post(**itch_fields, github_storage="relative/path")
        self.assertIn("Enter the absolute HDD or SMB mount point", invalid_storage.args[1])
        self.assertIn('name="github_storage" type="text" value="relative/path"', invalid_storage.args[1])
        itch = post(**itch_fields, github_storage="/mnt/itch-archives")
        with self.publisher.store.transaction() as db:
            track, = self.publisher.store.records(db, "publishing_tracks")
        track_location = github_projects.project_href(group, track=track["id"])
        self.assertEqual(itch.kwargs["headers"]["Location"], track_location)
        new_setup = self.handler(github_projects.project_href(group, "butler"))
        new_setup.do_GET()
        self.assertIn('name="track" type="text" value=""', new_setup._send.call_args.args[1])
        steam_setup = self.handler(github_projects.project_href(group, "steamcmd", track["id"]))
        steam_setup.do_GET()
        status, body = steam_setup._send.call_args.args[:2]
        self.assertEqual(status, panel.HTTPStatus.OK)
        self.assertIn("Release track <strong>Default</strong>", body)
        self.assertIn(f'name="track_id" value="{track["id"]}"', body)
        self.assertIn('name="branch" type="text" value="default"', body)
        renamed = save_track(self.publisher, group, "Live", "", "", track["destinations"],
                             track_id=track["id"], expected=digest(track))
        draft = dict(step="create", group=group, provider="steamcmd", track_id=track["id"], branch="default",
                     target="1234", depot="1235", username="operator", asset="snake-win.zip", unwrap="yes", github_storage="")
        stale = post(**draft, revision=digest(track))
        self.assertIn("The release track changed", stale.args[1])
        self.assertIn('value="snake-win.zip"', stale.args[1])
        self.assertIn("Release track <strong>Live</strong>", stale.args[1])
        self.assertNotIn("1234", {item["target"] for item in self.publisher.status(include_tools=False)["projects"]})
        steam = post(**draft, revision=digest(renamed))
        self.assertEqual(steam.kwargs["headers"]["Location"], track_location)
        with self.publisher.store.transaction() as db:
            current, = self.publisher.store.records(db, "publishing_tracks")
            steam_destination = self.publisher.store.get(db, "projects", current["steam"])
            itch_destination = self.publisher.store.get(db, "projects", track["destinations"][0])
        self.assertTrue(steam_destination["github_unwrap"])
        self.assertNotIn("github_storage", steam_destination)
        self.assertEqual(itch_destination["github_storage"], "/mnt/itch-archives")
        other = save_group(self.publisher, "Another game")
        wrong_group = self.handler(github_projects.project_href(other["id"], "steamcmd", track["id"]))
        wrong_group.do_GET()
        self.assertEqual(wrong_group._send.call_args.args[0], panel.HTTPStatus.UNPROCESSABLE_ENTITY)
        page.do_GET()
        body = page._send.call_args.args[1]
        self.assertIn("itch.io · studio/snake:web", body)
        self.assertIn("Steam · default branch · App 1234", body)
        self.assertIn("Choose GitHub release", body)
        self.assertNotIn('name="target"', body)
        for destination in (steam_destination, itch_destination):
            settings = self.handler("/publishing?view=destination-settings&destination=" + destination["id"])
            settings.do_GET()
            self.assertIn(f'name="target" type="text" value="{destination["target"]}" readonly', settings._send.call_args.args[1])
        add_steam = self.handler(github_projects.project_href(group, "steamcmd"))
        add_steam.do_GET()
        body = add_steam._send.call_args.args[1]
        self.assertIn('<details class="publishing-disclosure" open><summary>Link a saved destination</summary>', body)
        self.assertIn('<details class="publishing-disclosure"><summary>Configure a different Steam app</summary>', body)
        testing = post(step="link", group=group, provider="steamcmd", track="Testing", branch="testing", existing=current["steam"])
        with self.publisher.store.transaction() as db:
            test_track = next(item for item in self.publisher.store.records(db, "publishing_tracks") if item["name"] == "Testing")
        self.assertEqual(testing.kwargs["headers"]["Location"], github_projects.project_href(group, track=test_track["id"]))
        self.assertEqual(test_track["steam"], current["steam"])
        remove_track(self.publisher, current["id"], digest(current))
        removed = post(**{**draft, "target": "2345"}, revision=digest(current))
        self.assertIn("release track is no longer available", removed.args[1])
        self.assertIn('name="track" type="text" value=""', removed.args[1])
        self.assertIn('name="target" type="text" value="2345"', removed.args[1])
        self.assertNotIn("2345", {item["target"] for item in self.publisher.status(include_tools=False)["projects"]})
        draft.pop("track_id")
        retried = post(**{**draft, "target": "2345"}, track="Recovered")
        with self.publisher.store.transaction() as db:
            recovered = next(item for item in self.publisher.store.records(db, "publishing_tracks") if item["name"] == "Recovered")
            self.assertEqual(self.publisher.store.get(db, "projects", recovered["steam"])["target"], "2345")
        self.assertEqual(retried.kwargs["headers"]["Location"], github_projects.project_href(group, track=recovered["id"]))

    def test_panel_two_depot_steam_release_reuses_one_upload_and_rechecks_rollback(self):
        group = import_github_group(self.publisher, "Studio/Game", 123, False)
        tools = self.state.features().tools
        flow = panel.publishing_workflow
        tag = "v1.10.23"
        plan = {"version": 2, "builds": {"windows": {"archive": "game_{version}_win.zip"},
                                         "linux": {"archive": "game_{version}_linux.zip"}},
                "steam": {"full": {"app": "100", "depots": {"101": "windows", "102": "linux"},
                                   "testing_branch": "canary", "version_branch": "v{major}.{minor}.x", "stable_line": "1.10"}}}
        tracks = parse_plan(json.dumps(plan).encode())
        token = review_plan(self.publisher, group, tracks, tools, steam_username="operator")
        review_plan(self.publisher, group, tracks, tools, steam_username="operator", expected=token)
        files = {"42": archive_bytes("windows"), "43": archive_bytes("linux")}
        metadata = release(files["42"], tag=tag, asset="game_1.10.23_win.zip")
        metadata["assets"] += release(files["43"], tag=tag, asset="game_1.10.23_linux.zip", asset_id=43)["assets"]

        @contextmanager
        def respond(path, accept, token, *, download=False, timeout=30):
            yield BytesIO(files[path.rsplit("/", 1)[1]] if download else json.dumps(metadata).encode())

        self.enterContext(patch("lib.publishing_github._response", side_effect=respond))
        self.enterContext(patch.object(self.state.publishing, "start_worker"))
        self.enterContext(patch.object(flow, "api_key_saved", return_value=True))
        live = {"public": {"buildid": 12}, "canary": {"buildid": 13}, "v1.10.x": {"buildid": 0}}
        self.enterContext(patch("lib.publishing_steam.request", return_value={"betas": live}))
        self.enterContext(patch("lib.publishing_worker.executable", return_value="/fixture/steamcmd"))
        upload = self.enterContext(patch("lib.publishing_worker.execute", return_value={"state": "uploaded", "receipt": "456"}))
        project = group["id"]
        proposal = flow.release_preview(self.publisher, project, tools, "all", flow.release_catalog(self.publisher, project, tag)[0])
        record = flow.start_release(self.publisher, proposal, proposal["id"], tools)
        context = {"group": project, "id": record["id"]}

        def details(stage="live"):
            return flow.workspace_details(self.publisher, project, record["id"], stage)

        def action(step, **fields):
            page, location = flow.action(self.state, "", {**context, "step": step, **fields})
            self.assertTrue(location, re.findall(r'<p class="status[^"]*">([^<]+)', page))

        rollouts = {}
        for stage in ("testing", "live"):
            work_preparations(self.publisher)
            current = details(stage)
            self.assertEqual(current["stage"], stage)
            self.assertTrue(current["review"], current["current"][0]["members"][0]["request"])
            action("approve", stage=stage, confirmation="yes", revision=current["review"],
                   upload1=current["current"][0]["members"][0]["project"]["id"])
            work(self.publisher)
            rollout = rollouts[stage] = current["current"][0]["rollout"]["id"]
            upload.assert_called_once()
            if stage == "testing":
                html = flow.render_status(self.state, details(stage))
                self.assertIn("Set canary live", html)
                self.assertIn("Set v1.10.x live", html)
                self.assertIn("Prepare for Default", html)
                live["canary"]["buildid"] = 456
                action("verify-steam", rollout=rollout)
                html = flow.render_status(self.state, details(stage))
                self.assertNotIn("Set canary live", html)
                self.assertIn("Set v1.10.x live", html)
                with self.assertRaisesRegex(ValueError, "Invalid release action"):
                    flow.action(self.state, "", {**context, "step": "prepare-step", "stage": "later"})
                action("prepare-step", stage="live")
        self.assertFalse(details("testing")["complete"])
        live["v1.10.x"]["buildid"] = 456
        action("verify-version", rollout=rollouts["testing"], version_branch="v1.10.x")
        html = flow.render_status(self.state, details("live"))
        self.assertNotIn("Verify v1.10.x", html)
        self.assertIn("Verify Steam switch", html)
        self.assertIn("Verify previous", html)
        error, location = flow.action(self.state, "", {**context, "step": "verify-previous", "rollout": rollout})
        self.assertFalse(location)
        self.assertIn("previous does not exist yet. Set previous to 12 in Steamworks", error)
        live["previous"] = {"buildid": 12}
        action("verify-previous", rollout=rollout)
        self.assertIn("Verify Steam switch", flow.render_status(self.state, details()))
        error, location = flow.action(self.state, "", {**context, "step": "verify-steam", "rollout": rollout})
        self.assertFalse(location)
        self.assertIn("has not reported", error)
        self.assertFalse(details()["complete"])
        live["public"]["buildid"] = 456
        action("verify-steam", rollout=rollout)
        self.assertTrue(details()["complete"])
        page = self.handler(github_projects.project_href(project))
        page.do_GET()
        html = page._send.call_args.args[1]
        self.assertIn("Edit version branches", html)
        self.assertIn("v1.10.x · BuildID 456", html)

    def test_steam_version_setup_previews_missing_branch_without_switching(self):
        self.enterContext(patch.object(panel.WebPanelHandler, "_trusted_panel_proxy", return_value=True))
        group = import_github_group(self.publisher, "Studio/Example", 123, False)
        catalog = [release_fixture(repository=group["github_repository"])]
        fields = {"csrf": self.state.csrf_token, "group": group["id"], "tag": catalog[0][0]}
        setup = {**fields, "role_windows": "game-windows.zip", "depot_windows": "101", "username": "operator",
                 "steam_full": "100", "beta_full": "qa", "version_branch_full": "v{major}.{minor}.x", "stable_line_full": "1.2"}
        with patch.object(github_projects.quick_setup, "release_catalog", return_value=catalog):
            review = self.handler(github_projects.ACTION, {**setup, "step": "quick-review"})
            review.do_POST()
            html = review._send.call_args.args[1]
            self.assertIn("v1.2.x", html)
            token = re.search(r'name="plan_review" value="([^"]+)"', html)[1]
            saved = self.handler(github_projects.ACTION, {**setup, "step": "quick-save", "plan_review": token})
            saved.do_POST()
        flow = panel.publishing_workflow
        self.enterContext(patch.object(flow, "release_catalog", return_value=catalog))
        self.enterContext(patch.object(flow, "api_key_saved", return_value=True))
        observed = {"betas": {"public": {"buildid": 12}, "qa": {"buildid": 13, "reqpassword": True},
                              "v1.1.x": {"buildid": 11}, "other": {"buildid": 10}}}
        lookup = self.enterContext(patch("lib.publishing_steam.request", return_value=observed))
        page = self.handler(saved._send.call_args.kwargs["headers"]["Location"])
        page.do_GET()
        html = page._send.call_args.args[1]
        self.assertIn("<strong>qa</strong> and <strong>v1.2.x</strong>", html)
        self.assertIn("Check live Steam branches", html)
        lookup.assert_not_called()
        revision = re.search(r'name="revision" value="([^"]+)"', html)[1]
        request = self.handler(flow.ACTION, {**fields, "step": "branches", "scope": "all", "revision": revision})
        request.do_POST()
        html = request._send.call_args.args[1]
        lookup.assert_called_once_with(self.state.publishing, "GetAppBetas", {"appid": "100"})
        for label in ("Testing · qa", "Password required", "BuildID 13", "v1.1.x", "v1.2.x", "Missing", "Back to release review"):
            self.assertIn(label, html)
        self.assertNotIn("BuildID 10", html)
        self.assertEqual(self.publisher.status(include_tools=False)["runs"], [])

    def test_github_quick_setup_and_combined_review_require_explicit_post(self):
        self.enterContext(patch.object(panel.WebPanelHandler, "_trusted_panel_proxy", return_value=True))
        group = import_github_group(self.publisher, "Studio/Example", 123, False)
        catalog = [release_fixture(repository=group["github_repository"])]
        fields = {"csrf": self.state.csrf_token, "group": group["id"]}
        setup = {**fields, "tag": catalog[0][0], "itch_live": "studio/example", "itch_test": "studio/example-testing",
                 "role_windows": "game-windows.zip", "role_demo-web": "game-demo-web.zip"}

        with patch("common.service_tools.web_panel_publishing_quick_setup.release_catalog", return_value=catalog):
            review = self.handler(github_projects.ACTION, {**setup, "step": "quick-review"})
            review.do_POST()
            html = review._send.call_args.args[1]
            confirmation = re.search(r'name="plan_review" value="([^"]+)"', html)[1]
            self.assertIn("Review publishing setup", html)
            self.assertIn("studio/example-testing:demo-web", html)
            self.assertIn("Save and open releases", html)
            saved = self.handler(github_projects.ACTION, {**setup, "step": "quick-save", "plan_review": confirmation})
            saved.do_POST()
        location = panel.publishing_workflow.href(group["id"], tag=catalog[0][0])
        self.assertEqual(saved._send.call_args.kwargs["headers"]["Location"], location)
        with patch.object(panel.publishing_workflow, "release_catalog", return_value=catalog):
            page = self.handler(location)
            page.do_GET()
            html = page._send.call_args.args[1]
            self.assertIn(f"Prepare {catalog[0][0]} for Testing", html)
            self.assertIn("game-demo-web.zip", html)
            review_key = re.search(r'name="revision" value="([^"]+)"', html)[1]
            with patch.object(self.state.publishing, "start_worker") as worker:
                prepared = self.handler(panel.publishing_workflow.ACTION, {**fields, "step": "prepare", "scope": "all",
                                        "stage": "testing", "tag": catalog[0][0], "revision": review_key})
                prepared.do_POST()
                worker.assert_called_once_with(queue="preparation")
        workspace_url = prepared._send.call_args.kwargs["headers"]["Location"]
        workspace = self.handler(workspace_url)
        workspace.do_GET()
        html = workspace._send.call_args.args[1]
        self.assertIn("Full game + demo", html)
        self.assertIn("Preparing archive", html)
        self.assertIn(panel.publishing_workflow.href(group["id"], tag=catalog[0][0]).replace("&", "&amp;"), html)
        self.assertIn("Back to GitHub releases", html)
        self.assertNotIn("Send to testing", html)
        self.assertEqual(self.publisher.status(include_tools=False)["runs"], [])

    def test_import_opens_setup_directly_and_partial_testing_is_caught_before_review(self):
        self.state.features.return_value = PanelFeatures(tools=frozenset({"gh", "steamcmd", "butler"}))
        repo = {"name": "Studio/Game", "private": False, "id": 42}
        with patch.object(panel.WebPanelHandler, "_trusted_panel_proxy", return_value=True), patch.object(
                self.state.git_settings, "github_repository_info", return_value=repo):
            handler = self.handler(github_projects.ACTION, {"csrf": self.state.csrf_token, "step": "import-setup",
                                                          "github_repository": "Studio/Game"})
            handler.do_POST()
            location = handler._send.call_args.kwargs["headers"]["Location"]
            self.assertIn("setup=1", location)
            page = self.handler(location)
            with patch.object(github_projects.quick_setup, "read_plan", side_effect=github_projects.quick_setup.RepositoryFileMissing), patch.object(
                    github_projects.quick_setup, "release_catalog", return_value=[release_fixture()]):
                page.do_GET()
            self.assertIn("Review publishing setup", page._send.call_args.args[1])
        fields = {"itch_live": "studio/game", "itch_test": "studio/test", "steam_full": "123", "depot_windows": "124",
                  "role_windows": "game-windows.zip"}
        with self.assertRaisesRegex(ValueError, "beta branch"):
            github_projects.quick_setup._tracks(fields, "v1.2.3", release_fixture()[2])
        fields.update(itch_test="", beta_full="testing")
        tracks = github_projects.quick_setup._tracks(fields, "v1.2.3", release_fixture()[2])
        self.assertEqual({track["name"] for track in tracks}, {"itch.io", "Testing", "Default"})

    def _testing_fields(self, page):
        form = re.search(r'action="/actions/publishing/track-testing">(.*?)</form>', page, re.DOTALL)[1]
        return {name: html.unescape(value) for name, value in re.findall(r'type="hidden" name="(\w+)" value="([^"]*)"', form)}

    def add_testing(self, fields, **options):
        handler = self.handler("/actions/publishing/track-testing", {**fields, **options})
        handler.do_POST()
        return handler

    def test_add_testing_from_prerelease_copies_both_editions_and_returns_to_the_tag(self):
        self.enterContext(patch.object(panel.WebPanelHandler, "_trusted_panel_proxy", return_value=True))
        group = import_github_group(self.publisher, "Studio/Game", 123, True)
        steam = self.publisher.save_project("steam", "", "steamcmd", "100", depot="101", username="publisher",
                                            github_repository="Studio/Game", github_asset="game-windows.zip")
        for name, asset in (("windows", "game-windows.zip"), ("demo-web", "game-demo-web.zip")):
            self.publisher.save_project(name, "", "butler", "studio/game:" + name, github_repository="Studio/Game",
                                        github_private=True, github_unwrap=True, github_asset=asset)
        live = save_track(self.publisher, group["id"], "Default", "steam", "default", ["windows"])
        demo = save_track(self.publisher, group["id"], "Demo Default", "", "", ["demo-web"], edition="demo")
        tag, _, assets = release_fixture()
        workflow = panel.publishing_workflow
        self.enterContext(patch.object(workflow, "release_catalog", return_value=[(tag, True, assets)]))
        worker = self.enterContext(patch.object(self.state.publishing, "start_worker"))
        location = workflow.href(group["id"], tag=tag)
        page = self.handler(location)
        page.do_GET()
        body = page._send.call_args.args[1]
        self.assertIn("Add Testing tracks", body)
        self.assertIn(f"Prepare {tag} for Default</button>", body)
        self.assertIn("GitHub marks this as a prerelease.", body)
        fields = self._testing_fields(body)
        options = {"itch_full": "https://studio.itch.io/qa", "itch_demo": "studio/game", "beta_full": "qa"}
        failed = self.add_testing(fields, **options)
        self.assertEqual(failed._send.call_args.args[0], 422)
        self.assertIn("separate restricted", failed._send.call_args.args[1])
        with self.publisher.store.transaction() as db:
            self.assertEqual(len(self.publisher.store.records(db, "publishing_tracks")), 2)
            self.assertEqual(len(self.publisher.store.records(db, "projects")), 4)
        options["itch_demo"] = "studio/qa"
        saved = self.add_testing(self._testing_fields(failed._send.call_args.args[1]), **options)
        saved.send_header.assert_any_call("Location", location)
        self.assertEqual(self.add_testing(fields, **options)._send.call_args.args[0], 422)
        with self.publisher.store.transaction() as db:
            tracks = {track["name"]: track for track in self.publisher.store.records(db, "publishing_tracks")}
            self.assertEqual(tracks["Default"], live)
            self.assertEqual(tracks["Demo Default"], demo)
            self.assertEqual(tracks["Testing"]["branch"], "qa")
            self.assertEqual(tracks["Testing"]["steam"], steam["id"])
            self.assertEqual(tracks["Demo Testing"]["edition"], "demo")
            for name, key in (("Testing", "windows"), ("Demo Testing", "demo-web")):
                dest = self.publisher.store.get(db, "projects", tracks[name]["destinations"][-1])
                self.assertEqual(dest["target"], "studio/qa:" + key)
                self.assertTrue(dest["github_private"] and dest["github_unwrap"])
                self.assertEqual(dest["github_asset"], self.publisher.store.get(db, "projects", key)["github_asset"])
            self.assertFalse(self.publisher.store.records(db, "preparations"))
        worker.assert_not_called()
        page = self.handler(location)
        page.do_GET()
        body = page._send.call_args.args[1]
        self.assertIn(f"Prepare {tag} for Testing", body)
        self.assertNotIn("Add Testing track", body)

    def test_itch_first_form_adds_the_step_before_steam(self):
        self.enterContext(patch.object(panel.WebPanelHandler, "_trusted_panel_proxy", return_value=True))
        release = release_fixture()
        workflow = panel.publishing_workflow
        self.enterContext(patch.object(workflow, "release_catalog", return_value=[release]))
        for held in (True, False):
            with self.subTest(held_by_default=held):
                name = "held" if held else "spare"
                group = import_github_group(self.publisher, "Studio/" + name, 123 + held, True)
                steam, itch = name + "-steam", name + "-windows"
                self.publisher.save_project(steam, "", "steamcmd", "100" if held else "200", depot="101", username="publisher",
                                            github_repository="Studio/" + name, github_asset="game-windows.zip")
                channel = {"github_repository": "Studio/" + name, "github_asset": "game-windows.zip"}
                self.publisher.save_project(itch, "", "butler", f"studio/{name}:windows", **channel)
                save_track(self.publisher, group["id"], "Default", steam, "default", [itch] if held else [])
                save_track(self.publisher, group["id"], "Testing", steam, "testing", [])

                def setup():
                    page = self.handler(workflow.href(group["id"], tag=release[0]))
                    page.do_GET()
                    body = page._send.call_args.args[1]
                    found = re.search(r'action="/actions/publishing/track-itch">(.*?)</form>', body, re.DOTALL)
                    fields = re.findall(r'type="hidden" name="(\w+)" value="([^"]*)"', found[1]) if found else []
                    return body, {key: html.unescape(value) for key, value in fields}

                def post(fields):
                    handler = self.handler("/actions/publishing/track-itch", {**fields, **({} if held else {"itch": [itch]})})
                    handler.do_POST()
                    return handler

                body, stale = setup()
                self.assertIn("published together with Default" if held else "part of this release yet", body)
                self.publisher.save_project(itch, "", "butler", f"studio/{name}:windows", title="Renamed", hidden=True, **channel)
                refused = post(stale)._send.call_args.args
                self.assertEqual(refused[0], 422)
                self.assertIn("project changed", refused[1])
                post(setup()[1]).send_header.assert_any_call("Location", workflow.href(group["id"], tag=release[0]))
                with self.publisher.store.transaction() as db:
                    tracks = {track["name"]: track["destinations"] for track in self.publisher.store.records(db, "publishing_tracks")
                              if track["group"] == group["id"]}
                    self.assertEqual(self.publisher.store.records(db, "runs"), [])
                self.assertEqual(tracks, {"itch.io": [itch], "Testing": [steam], "Default": [steam]})
                body, fields = setup()
                self.assertEqual(fields, {})
                self.assertIn(f"Prepare {release[0]} for itch.io", body)
                steps = re.findall(r"<li><h3>([^<]+)", body)
                self.assertEqual(steps, ["itch.io", "Testing", "Default"])
                for step in steps:
                    self.assertIn(f"Prepare {release[0]} for {step}</button>", body)

    def test_testing_track_rechecks_default_and_rejects_live_branches(self):
        group = save_group(self.publisher, "Game")
        self.publisher.save_project("steam", str(self.repo), "steamcmd", "123", username="publisher", depot="124")
        save_track(self.publisher, group["id"], "Default", "steam", "default", [])
        selection = {"view": "project-settings", "group_id": group["id"]}
        fields = self._testing_fields(view.render_publishing(self.state, panel._PAGE_STYLE, **selection))
        self.assertNotIn("Add Testing track", view.render_publishing(self.state, panel._PAGE_STYLE, read_only=True, **selection))
        with patch("lib.publishing_steam.testing_branches", return_value=[("qa", "qa")]) as lookup:
            choices = self.add_testing(fields, lookup="beta_full")._send.call_args.args
            self.assertEqual(choices[0], 200)
            self.assertIn('list="testing-choices"', choices[1])
            self.assertIn('value="qa"', choices[1])
            lookup.assert_called_once_with(self.state.publishing, "123")
        for branch in ("", "PUBLIC", "Default", "wrong branch"):
            self.assertEqual(self.add_testing(fields, beta_full=branch)._send.call_args.args[0], 422)
        self.assertEqual(self.add_testing(fields, beta_full="qa", csrf="bad")._send.call_args.args[0], 403)
        self.assertEqual(self.add_testing(fields, beta_full=["qa", "qa"])._send.call_args.args[0], 400)
        self.publisher.save_project("steam", str(self.repo), "steamcmd", "123", username="publisher", depot="125")
        stale = self.add_testing(fields, beta_full="qa")._send.call_args.args[1]
        self.assertIn("project changed", stale)
        self.assertIn("depot 125", stale)
        self.add_testing(self._testing_fields(stale), beta_full="qa").send_response.assert_called_once_with(303)

    def test_git_version_policy_is_in_the_review_and_only_on_default(self):
        (self.repo / ".git").mkdir()
        data = {"location": str(self.repo), "app": "100", "depot": "101", "beta": "qa", "username": "operator",
                "version_branch": "{major}.{minor}.x", "stable_line": "1.10"}
        tools = frozenset({"steamcmd"})
        plan = review_git_project(self.publisher, data, tools)
        review = git_projects.render(self.state, "", data, plan=plan)
        self.assertIn("Version branch · 1.10.x", review.split("<h2>Testing</h2>")[1].split("<h2>Default</h2>")[0])
        with self.assertRaisesRegex(ValueError, "setup changed"):
            review_git_project(self.publisher, {**data, "stable_line": "1.11"}, tools, expected=plan["revision"])
        review_git_project(self.publisher, data, tools, expected=plan["revision"])
        with self.publisher.store.transaction() as db:
            tracks = {item["name"]: item for item in self.publisher.store.records(db, "publishing_tracks")}
        self.assertEqual(tracks["Default"]["stable_line"], "1.10")
        self.assertNotIn("version_branch", tracks["Testing"])

    def test_git_project_publishes_itch_first_without_a_testing_page(self):
        (self.repo / ".git").mkdir()
        tools = frozenset({"butler", "steamcmd"})
        data = {"location": str(self.repo), "itch_live": "studio/game", "channel": "windows",
                "app": "100", "depot": "101", "username": "operator"}
        with self.assertRaisesRegex(ValueError, "beta branch"):
            review_git_project(self.publisher, {**data, "itch_test": "studio/qa"}, tools)
        data["beta"] = "qa"
        plan = review_git_project(self.publisher, data, tools)
        review = git_projects.render(self.state, "", data, plan=plan)
        self.assertIn("studio/game:windows", review.split("<h2>itch.io</h2>")[1].split("<h2>Testing</h2>")[0])
        review_git_project(self.publisher, data, tools, expected=plan["revision"])
        with self.publisher.store.transaction() as db:
            tracks = {track["name"]: track for track in self.publisher.store.records(db, "publishing_tracks")}
        self.assertEqual({name: (bool(track["steam"]), len(track["destinations"])) for name, track in tracks.items()},
                         {"itch.io": (False, 1), "Testing": (True, 1), "Default": (True, 1)})

    def test_add_testing_from_git_project_uses_all_default_channels(self):
        (self.repo / ".git").mkdir()
        tools = frozenset({"butler"})
        data = {"location": str(self.repo), "itch_live": "studio/game", "channel": "windows"}
        plan = review_git_project(self.publisher, data, tools)
        group = review_git_project(self.publisher, data, tools, expected=plan["revision"])["id"]
        with self.publisher.store.transaction() as db:
            track, = self.publisher.store.records(db, "publishing_tracks")
        self.publisher.save_project("mac", str(self.repo), "butler", "studio/game:mac")
        save_track(self.publisher, group, "Default", "", "", track["destinations"] + ["mac"],
                   track_id=track["id"], expected=digest(track))
        page = view.render_publishing(self.state, panel._PAGE_STYLE, group_id=group, view="project")
        fields = self._testing_fields(page)
        invalid = self.add_testing(fields, itch_full="https://token@studio.itch.io/qa")
        self.assertNotIn("token@", invalid._send.call_args.args[1])
        saved = self.add_testing(fields, itch_full="studio/qa")
        with self.publisher.store.transaction() as db:
            testing, _ = self.publisher.store.records(db, "publishing_tracks")
            saved.send_header.assert_any_call("Location", "/publishing?track=" + testing["id"] + "#publishing-track-" + testing["id"])
            channels = [self.publisher.store.get(db, "projects", key) for key in testing["destinations"]]
            self.assertEqual({dest["target"] for dest in channels}, {"studio/qa:windows", "studio/qa:mac"})
            self.assertEqual({dest["repository"] for dest in channels}, {str(self.repo)})

    def test_git_import_rolls_back_review_and_blocks_replaced_build_after_testing(self):
        self.enterContext(patch.object(panel.WebPanelHandler, "_trusted_panel_proxy", return_value=True))
        self.enterContext(patch.object(self.state.publishing, "start_worker"))
        self.enterContext(patch.object(self.state.publishing_build_status, "request"))
        (self.repo / ".git").mkdir()
        fields = {"csrf": self.state.csrf_token, "location": str(self.repo), "itch_live": "studio/game",
                  "itch_test": "studio/game-test", "channel": "windows"}

        def post(step, **extra):
            handler = self.handler(git_projects.ACTION, {**fields, "step": step, **extra})
            handler.do_POST()
            return handler._send.call_args

        denied = self.handler(git_projects.ACTION, {**fields, "step": "review"}, proto="http")
        denied.do_POST()
        self.assertEqual(denied._send.call_args.args[0], panel.HTTPStatus.FORBIDDEN)
        reviewed = post("review").args[1]
        self.assertIn("studio/game-test:windows", reviewed)
        token = re.search(r'name="revision" value="([^"]+)"', reviewed)[1]
        self.assertIn("setup changed", post("save", revision=token, channel="mac").args[1])
        with self.publisher.store.transaction() as db:
            self.assertFalse(self.publisher.store.records(db, "publishing_groups"))
            self.assertFalse(self.publisher.store.records(db, "publishing_tracks"))
            self.assertEqual(len(self.publisher.store.records(db, "projects")), 1)
        location = post("save", revision=token).kwargs["headers"]["Location"]
        workflow = panel.publishing_workflow
        group = workflow.parse_query(urllib.parse.urlsplit(location).query)[0]
        self.assertIn("already connected", post("save", revision=token).args[1])
        with patch.object(workflow, "release_catalog", side_effect=AssertionError):
            picker = self.handler(workflow.href(group, tag="internal-1"))
            picker.do_GET()
            html = picker._send.call_args.args[1]
            self.assertIn("Publish internal-1", html)
            revision = re.search(r'name="revision" value="([^"]+)"', html)[1]
            _, url = workflow.action(self.state, "", {"step": "prepare", "group": group, "tag": "internal-1",
                                                     "stage": "testing", "scope": "all", "revision": revision})
        workspace = workflow.parse_query(urllib.parse.urlsplit(url).query)[1]
        work_preparations(self.publisher)
        context = {"group": group, "id": workspace, "confirmation": "yes"}
        view = workflow.workspace_details(self.publisher, group, workspace)
        self.assertTrue(view["review"])
        uploads = {f"upload{index}": item["project"]["id"] for index, item in enumerate(view["current"][0]["members"], 1)}
        workflow.action(self.state, "", {**context, "step": "approve", "stage": "testing", "revision": view["review"], **uploads})
        with self.publisher.store.transaction() as db:
            run, = self.publisher.store.records(db, "runs")
            self.publisher.store.put(db, "runs", {**run, "state": "uploaded", "receipt": "123",
                                                   "itch_observation": {"result": "current"}})
        (self.output / "game.bin").write_bytes(b"replacement")
        self.complete()
        workflow.action(self.state, "", {"group": group, "id": workspace, "step": "prepare-step", "stage": "live"})
        work_preparations(self.publisher)
        changed = workflow.workspace_details(self.publisher, group, workspace, "live")
        self.assertEqual(changed["stage"], "live")
        self.assertTrue(changed["mismatch"])
        self.assertFalse(changed["review"])
        self.assertIn("build contents differ", workflow.render_status(self.state, changed))

    def test_remote_git_import_requires_clean_url_and_shared_build_folder(self):
        self.enterContext(patch.object(self.state.publishing_build_status, "request"))
        fields = {"step": "review", "location": "https://git.example.test/team/subgroup/game.git",
                  "app": "101", "depot": "102", "beta": "playtest", "username": "publisher"}
        body, _ = git_projects.action(self.state, "", fields.copy())
        self.assertIn("delivers completed ZIPs", body)
        fields["archive_root"] = str(self.home / "incoming")
        body, _ = git_projects.action(self.state, "", {**fields, "location": "https://hidden:private@git.example.test/o/game"})
        self.assertNotIn("hidden:private", body)
        body, _ = git_projects.action(self.state, "", fields.copy())
        self.assertIn("Steam App 101 · Depot 102 · playtest", body)
        self.assertIn("Steam App 101 · Depot 102 · default", body)
        token = re.search(r'name="revision" value="([^"]+)"', body)[1]
        _, location = git_projects.action(self.state, "", {**fields, "step": "save", "revision": token})
        self.assertIn("/publishing/release?", location)
        with self.publisher.store.transaction() as db:
            tracks = self.publisher.store.records(db, "publishing_tracks")
            self.assertEqual(len(tracks), 2)
            self.assertEqual(tracks[0]["steam"], tracks[1]["steam"])

    def test_quick_setup_recovers_private_archive_selections_without_saving(self):
        group = import_github_group(self.publisher, "Studio/Game", 123, True)
        before = self.publisher.status(include_tools=False)["projects"]
        values = {"group": group["id"], "tag": "v1.2.3", "role_windows": "game-windows.zip",
                  "itch_live": "studio/game", "itch_test": "studio/game-test", "step": "quick-review"}
        with patch.object(github_projects.quick_setup, "release_catalog", side_effect=GitHubSignInRequired("Sign in again")):
            body, location = github_projects.action(self.state, panel._PAGE_STYLE, values)
        self.assertEqual(location, "")
        self.assertIn("Open GitHub sign-in (new tab)", body)
        self.assertIn("Retry release lookup", body)
        self.assertIn('name="itch_test" value="studio/game-test"', body)
        self.assertIn('name="role_windows" value="game-windows.zip"', body)
        self.assertNotIn("Save and open releases", body)
        with patch.object(github_projects.quick_setup, "release_catalog", return_value=[release_fixture()]) as lookup:
            body, _ = github_projects.action(self.state, panel._PAGE_STYLE, {**values, "step": "quick-edit"})
        lookup.assert_called_once_with(self.state.publishing, group["id"], "v1.2.3")
        self.assertIn('value="game-windows.zip" selected', body)
        self.assertIn('value="studio/game-test"', body)
        self.assertEqual(self.publisher.status(include_tools=False)["projects"], before)

    def test_beta_lookup_excludes_default_and_preserves_git_and_github_forms(self):
        from common.service_tools import web_panel_publishing_git as git
        from lib.publishing_steam import testing_branches

        group = import_github_group(self.publisher, "Studio/Game", 123, True)
        branches = {"betas": {"public": {"buildid": 12}, "release": {"buildid": 12, "isdefault": True},
                              "friends": {"buildid": 13, "reqpassword": True}}}
        with patch("lib.publishing_steam.request", return_value=branches) as lookup:
            self.assertEqual(testing_branches(self.publisher, "100"), [("friends", "friends · password required")])
            with self.assertRaises(ValueError):
                testing_branches(self.publisher, "invalid")
            lookup.assert_called_once()
            with patch.object(github_projects.quick_setup, "release_catalog", return_value=[release_fixture()]):
                html, _ = github_projects.action(self.state, "", {"group": group["id"], "step": "quick-branches-full",
                    "steam_full": "100", "itch_live": "studio/game", "role_windows": "game-windows.zip"})
            self.assertIn('list="quick-branches-full"', html)
            self.assertIn('value="studio/game"', html)
            html, _ = git.action(self.state, "", {"step": "branches", "app": "100", "title": "Demo"})
            self.assertIn('list="git-betas"', html)
            self.assertIn('value="Demo"', html)

    def test_completed_build_and_github_notification_share_one_link_per_version(self):
        from common.service_tools.web_panel_publishing_dashboard import available

        info = {"completed": "v2", "watch": {"tag": "v2", "prerelease": "v3-rc"}}
        links = available("example", info)
        self.assertEqual(links.count("<a "), 2)
        self.assertIn("Completed build · v2", links)
        self.assertIn("Prerelease · v3-rc", links)

    def test_release_notification_posts_do_not_prepare_or_query_github_in_the_request(self):
        from lib.publishing_discovery import discover

        self.enterContext(patch.object(panel.WebPanelHandler, "_trusted_panel_proxy", return_value=True))
        group = import_github_group(self.publisher, "Studio/Game", 123, True)
        with patch.object(self.state.publishing, "start_worker") as worker, patch(
                "lib.publishing_discovery.release_catalog", return_value=[release_fixture()]) as lookup:
            fields = {"csrf": self.state.csrf_token, "group": group["id"], "revision": digest(group), "mode": "enable"}
            request = self.handler("/actions/publishing/group-releases", fields)
            request.do_POST()
            worker.assert_called_once_with(queue="discovery")
            lookup.assert_not_called()
            discover(self.publisher)
            page = view.render_publishing(self.state, "", view="project", group_id=group["id"])
            self.assertIn("Release available · v1.2.3", page)
            self.assertIn("Turn off checks", page)
            status = self.handler(view.WORKFLOW_STATUS_PATH + "?group=" + group["id"])
            status.do_GET()
            self.assertIn("Release available · v1.2.3", status._send.call_args.args[1])
            self.assertNotIn("<form", status._send.call_args.args[1])
            self.assertIn("Release available · v1.2.3", view.render_publishing(self.state, ""))
            lookup.assert_called_once()
            self.assertFalse(self.publisher.status(include_tools=False)["preparations"])

    def test_preflight_links_to_sign_in_storage_and_missing_archive_fixes(self):
        from common.service_tools.web_panel_publishing_readiness import readiness
        from lib.publishing_github import ReleaseArchives

        project = {**self.project, "github_storage": "/missing"}
        proposal = {"entries": {"live": [{"rows": [{"project": project, "size": 123}]}]}, "blocked": False}
        with patch.object(self.publisher, "_tools", return_value=[{"provider": "butler", "local_session": "absent"}]), \
                patch("common.service_tools.web_panel_publishing_readiness.archive_mount_directory", side_effect=OSError):
            checks = readiness(self.publisher, proposal)
        self.assertIn("Check the storage mount", checks)
        self.assertIn("accounts#account-butler", checks)
        assets = ReleaseArchives({"windows.zip": {}})
        assets.published_at = 1704067200
        picker = panel.publishing_workflow._catalog("example", [("v1", True, assets)], "all", "v1", [])
        self.assertIn("2024-01-01", picker)
        self.assertIn("Prerelease", picker)
        self.assertIn("Windows", picker)

    def test_release_picker_retry_keeps_the_requested_tag_without_falling_back(self):
        group = import_github_group(self.publisher, "Studio/Game", 123, True)
        workflow = panel.publishing_workflow
        for result in ([], GitHubSignInRequired("Sign in again")):
            with patch.object(workflow, "release_catalog", side_effect=[[release_fixture()], result]):
                body = workflow.render_picker(self.state, panel._PAGE_STYLE, group["id"], tag="older")
            self.assertIn('href="' + html.escape(workflow.href(group["id"], tag="older")) + '">Retry release lookup', body)
            self.assertNotIn('name="step" value="prepare"', body)
            self.assertIn('name="tag" type="text" value="older"', body)

    def test_navigation_has_one_home_for_each_tool_and_one_link_per_project(self):
        group = import_github_group(self.publisher, "Studio/Game", 123, True)
        index = view.render_publishing(self.state, "")
        self.assertEqual(index.count(f'href="/publishing?group={group["id"]}"'), 1)
        self.assertEqual(index.count('href="/publishing?destination=game"'), 1)
        self.assertIn(f'view=project-settings&amp;group={group["id"]}', index)
        tools = view.render_publishing(self.state, "", view="tools")
        activity = view.render_publishing(self.state, "", view="activity")
        for key in ("jobs", "writing"):
            self.assertIn(f'href="/publishing?view={key}"', tools)
            self.assertNotIn(f'href="/publishing?view={key}"', activity)
        for key in ("build-jobs", "release-overview"):
            self.assertNotIn(f'href="/publishing?view={key}"', tools)
            self.assertIn(f'href="/publishing?view={key}"', activity)

    def test_standalone_destinations_offer_search_and_direct_links_without_groups(self):
        self.assertNotIn("data-publishing-project-search", view.render_publishing(self.state, panel._PAGE_STYLE))
        self.publisher.save_project("steam", str(self.repo), "steamcmd", "123", depot="124", username="publisher")
        body = view.render_publishing(self.state, panel._PAGE_STYLE, read_only=True)
        self.assertIn("Search destinations", body)
        self.assertIn("data-publishing-project-search hidden", body)
        self.assertIn("itch.io · owner/game:linux", body)
        self.assertIn("Steam · 123 / depot 124", body)
        for key in ("game", "steam"):
            self.assertIn(f'href="/publishing?destination={key}"', body)

    def destination_action(self, action, **changes):
        fields = {"csrf": self.state.csrf_token, "id": "game", "revision": digest(self.project), **changes}
        handler = self.handler("/actions/publishing/destination-" + action, fields)
        handler.do_POST()
        return handler

    def test_archive_and_restore_keep_prepared_destination_valid(self):
        self.publisher.prepare("game")
        self.destination_action("archive").send_header.assert_any_call("Location", "/publishing")
        page = view.render_publishing(self.state, panel._PAGE_STYLE)
        self.assertIn("Archived destinations (1)", page)
        self.assertNotIn("Standalone destinations", page)
        self.assertIn("Restore destination", page)
        archived = {**self.project, "archived": True}
        self.assertEqual(project_revision(archived), project_revision(self.project))
        group = save_group(self.publisher, "Example")
        with self.assertRaisesRegex(ValueError, "Restore"):
            save_track(self.publisher, group["id"], "Testing", "", "", ["game"])
        self.destination_action("restore", revision=digest(archived)).send_header.assert_any_call(
            "Location", "/publishing?destination=game#project-game")
        page = view.render_publishing(self.state, panel._PAGE_STYLE)
        self.assertIn("Standalone destinations", page)
        self.assertNotIn("Archived destinations (1)", page)
        self.assertIn(">Manage</a>", page)

    def test_remove_unused_destination_requires_confirmation_and_current_settings(self):
        selection = {"view": "destination-settings", "destination_id": "game"}
        with patch.object(self.state, "features", return_value=PanelFeatures(tools=frozenset({"steamcmd"}))):
            page = view.render_publishing(self.state, panel._PAGE_STYLE, **selection)
            self.assertIn("Remove destination", page)
            self.assertIn("Install Butler", page)
            readonly = view.render_publishing(self.state, panel._PAGE_STYLE, read_only=True, **selection)
            self.assertNotIn("Remove destination", readonly)
            self.assertNotIn("Archive destination", readonly)
        self.assertIn("Confirm permanent", self.destination_action("remove")._send.call_args.args[1])
        stale = self.destination_action("remove", confirmation="yes", revision="outdated")
        self.assertEqual(stale._send.call_args.args[0], 422)
        self.assertIn("destination changed", stale._send.call_args.args[1])
        self.destination_action("remove", confirmation="yes").send_header.assert_any_call("Location", "/publishing")
        fields = {"csrf": self.state.csrf_token, "id": "game", "settings_revision": digest(self.project),
                  "target": self.project["target"], "provider": "butler", "repository": str(self.repo)}
        handler = self.handler("/actions/publishing/project", fields)
        handler.do_POST()
        self.assertIn("changed or was removed", handler._send.call_args.args[1])
        self.assertEqual(self.publisher.status(include_tools=False)["projects"], [])
        self.assertTrue(self.repo.is_dir())

    def test_destination_removal_rechecks_activity_and_track_links(self):
        selection = {"view": "destination-settings", "destination_id": "game"}
        self.assertIn("Remove destination", view.render_publishing(self.state, panel._PAGE_STYLE, **selection))
        self.publisher.prepare("game")
        blocked = self.destination_action("remove", confirmation="yes")._send.call_args.args[1]
        self.assertIn("destination has activity", blocked)
        self.assertNotIn("Remove destination", blocked)
        self.assertIn("Archive destination", blocked)
        group = save_group(self.publisher, "Game")
        save_track(self.publisher, group["id"], "Testing", "", "", ["game"])
        for action, options in (("archive", {}), ("remove", {"confirmation": "yes"})):
            blocked = self.destination_action(action, **options)._send.call_args.args[1]
            self.assertIn("Unlink this destination", blocked)
            self.assertNotIn("Archive destination", blocked)
            self.assertIn("view=track-settings", blocked)

    def test_management_includes_destinations_beyond_recent_activity(self):
        with self.publisher.store.transaction() as db:
            for index in range(200):
                self.publisher.store.put(db, "projects", {**self.project, "id": f"other-{index}", "repository": "",
                                                          "github_repository": "owner/game", "target": f"owner/game:test-{index}"})
        self.assertEqual(len(self.publisher.store.snapshot()["projects"]), 200)
        page = view.render_publishing(self.state, panel._PAGE_STYLE)
        self.assertIn('href="/publishing?view=destination-settings&amp;destination=game"', page)
        settings = view.render_publishing(self.state, panel._PAGE_STYLE, view="destination-settings", destination_id="game")
        self.assertIn("Remove destination", settings)

    def test_archived_destination_schedule_stays_visible_and_can_be_paused(self):
        job = self.publisher.schedule("game", 60)
        self.destination_action("archive")
        settings = view.render_publishing(self.state, panel._PAGE_STYLE, view="destination-settings", destination_id="game")
        self.assertIn("Automatic checks continue while archived", settings)
        self.assertIn("Manage preparation schedule", settings)
        self.assertNotIn("Remove destination", settings)
        jobs = view.render_publishing(self.state, panel._PAGE_STYLE, view="jobs")
        self.assertIn("Archived destination", jobs)
        self.assertIn("Pause schedule", jobs)
        self.assertIn('href="/publishing?destination=game"', jobs)
        self.publisher.job_action(job["id"], "pause")
        settings = view.render_publishing(self.state, panel._PAGE_STYLE, view="destination-settings", destination_id="game")
        self.assertIn("Automatic checks are paused", settings)
        self.publisher.job_action(job["id"], "remove")
        blocked = self.destination_action("remove", revision=digest({**self.project, "archived": True}), confirmation="yes")
        self.assertIn("destination has activity", blocked._send.call_args.args[1])

    def test_manual_destinations_suggest_ids_without_replacing_targets(self):
        fields = {"create": "yes", "id": "", "provider": "butler", "target": "owner/game:web",
                  "github_repository": "owner/game", "record": ""}
        self.assertEqual(view.publishing_action(self.state, "project", fields), {"fragment": "project-game-web"})
        with self.assertRaisesRegex(ValueError, "already configured"):
            view.publishing_action(self.state, "project", fields)
        steam = {**fields, "provider": "steamcmd", "target": "650", "depot": "651", "username": "publisher"}
        self.assertEqual(view.publishing_action(self.state, "project", steam), {"fragment": "project-steam-650"})

    def test_empty_projects_offer_only_available_setup_routes(self):
        group = save_group(self.publisher, "Sample project", "")
        fields = {"view": "project", "group_id": group["id"]}
        with patch.object(self.state, "features", return_value=PanelFeatures(tools=frozenset({"butler", "git", "gh"}))):
            body = view.render_publishing(self.state, panel._PAGE_STYLE, **fields)
            self.assertIn('href="/publishing/github-project?group=' + group["id"] + '"', body)
            self.assertIn("Add a standalone destination", body)
            readonly = view.render_publishing(self.state, panel._PAGE_STYLE, read_only=True, **fields)
            self.assertIn("No release tracks", readonly)
            self.assertNotIn("Link a GitHub repository", readonly)
        self.assertNotIn("Link a GitHub repository", view.render_publishing(self.state, panel._PAGE_STYLE, **fields))

    def test_github_import_requires_proxy_csrf_and_single_value_fields(self):
        self.enterContext(patch.object(self.state, "features", return_value=PanelFeatures(
            tools=frozenset({"butler", "gh"}))))
        fields = {"csrf": self.state.csrf_token, "step": "import", "github_repository": "studio/snake"}
        with patch.object(self.state.git_settings, "github_repository_info") as lookup:
            for trusted, changes, expected in (
                (False, {}, panel.HTTPStatus.FORBIDDEN),
                (True, {"csrf": "wrong"}, panel.HTTPStatus.FORBIDDEN),
                (True, {"github_repository": ["studio/snake", "studio/other"]}, panel.HTTPStatus.BAD_REQUEST),
            ):
                with self.subTest(trusted=trusted, changes=changes), patch.object(
                    panel.WebPanelHandler, "_trusted_panel_proxy", return_value=trusted
                ):
                    handler = self.handler(github_projects.ACTION, {**fields, **changes})
                    handler.do_POST()
                    self.assertEqual(handler._send.call_args.args[0], expected)
            lookup.assert_not_called()

    def test_get_has_no_native_or_network_side_effects(self):
        artifact = self.publisher.prepare("game")
        with patch("subprocess.Popen", side_effect=AssertionError("GET process")), patch("http.client.HTTPSConnection", side_effect=AssertionError("GET network")):
            handler = self.handler("/publishing?build=" + artifact["id"])
            handler.do_GET()
            accounts = self.handler("/publishing?view=accounts")
            accounts.do_GET()
        status, page = handler._send.call_args.args[:2]
        self.assertEqual(status, panel.HTTPStatus.OK)
        self.assertIn(artifact["digest"], page)
        self.assertIn('href="/publishing?view=builds" aria-current="page">Prepared builds</a>', page)
        self.assertIn('name="key" type="password" value=""', accounts._send.call_args.args[1])
        self.state.publishing_auth.begin.assert_not_called()

    def test_archive_restore_and_remove_only_reviewed_empty_projects(self):
        group = save_group(self.publisher, "Old game")
        key = group["id"]

        def post(action, **extra):
            fields = {"csrf": self.state.csrf_token, "group": key, "revision": digest(group), **extra}
            handler = self.handler("/actions/publishing/group-" + action, fields)
            handler.do_POST()
            return handler

        def groups():
            with self.publisher.store.transaction() as db:
                return self.publisher.store.records(db, "publishing_groups")

        post("archive")
        self.assertTrue(groups()[0]["archived"])
        page = self.handler("/publishing")
        page.do_GET()
        body = page._send.call_args.args[1]
        self.assertIn("Archived projects (1)", body)
        self.assertNotIn('data-publishing-project="Old game', body)
        self.assertIn("project changed", post("remove", confirmation="yes")._send.call_args.args[1])
        group = groups()[0]
        post("restore")
        group = groups()[0]
        self.assertNotIn("archived", group)
        self.assertIn("Confirm permanent", post("remove")._send.call_args.args[1])
        self.publisher.save_project("beta", str(self.repo), "butler", "owner/game:beta")
        save_track(self.publisher, key, "Testing", "", "", ["beta"])
        stale = post("remove", confirmation="yes")._send.call_args.args[1]
        self.assertIn("project changed", stale)
        self.assertIn("Remove unused project", stale)
        self.assertIn("owner/game:beta", stale)
        revision = re.search(r'group-remove[^>]*>.*?name="revision" value="([^"]+)"', stale, re.S)[1]
        post("remove", confirmation="yes", revision=revision)
        with self.publisher.store.transaction() as db:
            self.assertFalse(self.publisher.store.records(db, "publishing_tracks"))
            self.assertEqual([p["id"] for p in self.publisher.store.records(db, "projects")], ["game"])
        self.assertEqual(groups(), [])

    def test_project_removal_rechecks_activity_at_submission(self):
        from lib.publishing_rollouts import removal_review, remove_group

        group = save_group(self.publisher, "In progress")
        save_track(self.publisher, group["id"], "Testing", "", "", ["game"])
        preview = removal_review(self.publisher, group["id"])
        self.publisher.prepare("game")
        self.assertIsNone(removal_review(self.publisher, group["id"]))
        with self.assertRaisesRegex(ValueError, "Archive"):
            remove_group(self.publisher, group["id"], preview["revision"])
        self.assertEqual(len(self.publisher.status(include_tools=False)["artifacts"]), 1)

    def test_project_and_track_errors_restore_only_the_current_revision(self):
        csrf = self.state.csrf_token
        title = "A" * 101
        create = self.handler("/actions/publishing/group-save", {"csrf": csrf, "title": title})
        create.do_POST()
        page = create._send.call_args.args[1]
        self.assertIn("up to 100 characters", page)
        self.assertIn('name="title" type="text" value="' + title + '"', page)
        self.assertIn("Create project", page)

        group = save_group(self.publisher, "Example")
        self.publisher.save_project("beta", str(self.repo), "butler", "owner/game:beta")
        self.publisher.save_project("steam", str(self.repo), "steamcmd", "123", depot="124", username="publisher")
        track = save_track(self.publisher, group["id"], "Testing", "", "", ["beta"])
        fields = {"csrf": csrf, "group": group["id"], "track": track["id"], "name": "Draft",
                  "edition": "demo", "steam": "steam", "branch": "", "revision": digest(track)}
        edit = self.handler("/actions/publishing/track-save", fields)
        edit.do_POST()
        page = edit._send.call_args.args[1]
        self.assertIn("enter its branch", page)
        self.assertIn('value="Draft"', page)
        self.assertIn('value="demo" selected', page)
        self.assertIn('value="steam" selected', page)
        self.assertNotIn('name="itch" value="beta" checked', page)

        current = save_track(self.publisher, group["id"], "Changed elsewhere", "", "", ["beta"],
                             track_id=track["id"], expected=digest(track))
        stale = self.handler("/actions/publishing/track-save", {**fields, "branch": "beta"})
        stale.do_POST()
        page = stale._send.call_args.args[1]
        self.assertIn("This track changed", page)
        self.assertNotIn('value="Draft"', page)
        self.assertIn('value="Changed elsewhere"', page)
        self.assertIn('name="itch" value="beta" checked', page)
        self.assertIn('name="revision" value="' + digest(current) + '"', page)

    def test_links_multiple_channels_and_opens_the_authenticated_rollout(self):
        group = save_group(self.publisher, "Example game")
        for key in ("beta-web", "beta-linux"):
            self.publisher.save_project(key, str(self.repo), "butler", "owner/game:" + key)
        setup = self.handler("/actions/publishing/track-save", {
            "csrf": self.state.csrf_token, "group": group["id"], "name": "Testing",
            "itch": ["beta-web", "beta-linux"],
        })
        setup.do_POST()
        setup.send_response.assert_called_once_with(panel.HTTPStatus.SEE_OTHER)
        with self.publisher.store.transaction() as db:
            track, = self.publisher.store.records(db, "publishing_tracks")
        values = {"csrf": self.state.csrf_token, "track": track["id"], "revision": digest(track), "version": "v1"}
        with patch.object(self.state.publishing, "start_worker") as worker:
            handler = self.handler("/actions/publishing/rollout-start", values)
            handler.do_POST()
            worker.assert_called_once_with(queue="preparation")
        handler.send_response.assert_called_once_with(panel.HTTPStatus.SEE_OTHER)
        url = next(value for header, value in (call.args for call in handler.send_header.call_args_list) if header == "Location")
        self.assertTrue(url.startswith("/publishing/rollout?id="))
        denied = self.handler(url, proto="http")
        denied.do_GET()
        self.assertEqual(denied._send.call_args.args[0], panel.HTTPStatus.FORBIDDEN)
        allowed = self.handler(url)
        allowed.do_GET()
        status, page = allowed._send.call_args.args[:2]
        self.assertEqual(status, panel.HTTPStatus.OK)
        self.assertIn("Testing rollout · v1", page)
        self.assertIn("owner/game:beta-linux", page)
        self.assertNotIn("Approve uploads", page)

        self.publisher.save_project("steam", str(self.repo), "steamcmd", "123", depot="124", username="publisher")
        with_steam = save_track(self.publisher, group["id"], "Testing", "steam", "beta", track["destinations"],
                                track_id=track["id"], expected=digest(track))
        edit = self.handler("/actions/publishing/track-save", {
            "csrf": self.state.csrf_token, "group": group["id"], "name": "Testing", "track": track["id"],
            "revision": digest(with_steam), "itch": track["destinations"], "steam": "", "branch": "beta",
        })
        edit.do_POST()
        edit.send_response.assert_called_once_with(panel.HTTPStatus.SEE_OTHER)
        with self.publisher.store.transaction() as db:
            current = self.publisher.store.get(db, "publishing_tracks", track["id"])
        self.assertEqual((current["steam"], current["branch"], current["destinations"]), ("", "", track["destinations"]))

    def test_prepared_build_link_works_beyond_recent_history(self):
        artifact = self.publisher.prepare("game")
        with self.publisher.store.transaction() as db:
            for position in range(200):
                self.publisher.store.put(db, "artifacts", {**artifact, "id": f"newer-{position}"})
        self.assertNotIn(artifact["id"], {record["id"] for record in self.publisher.status()["artifacts"]})
        for path in ("/publishing", view.WORKFLOW_STATUS_PATH):
            handler = self.handler(path + "?build=" + artifact["id"])
            handler.do_GET()
            status, page = handler._send.call_args.args[:2]
            self.assertEqual(status, panel.HTTPStatus.OK)
            self.assertIn(f'id="build-{artifact["id"]}"', page)
            self.assertIn(f'{view.WORKFLOW_STATUS_PATH}?build={artifact["id"]}', page)

    def test_itch_track_can_choose_a_github_archive_without_a_saved_pattern(self):
        group = save_group(self.publisher, "Example game")
        self.publisher.save_project("github", "", "butler", "owner/game:test", github_repository="owner/game")
        track = save_track(self.publisher, group["id"], "Testing", "", "", ["github"])
        selection = {"view": "project", "track_id": track["id"]}
        page = view.render_publishing(self.state, panel._PAGE_STYLE, **selection)
        self.assertIn('action="/actions/publishing/browse-releases"', page)
        self.assertIn("Choose GitHub release", page)
        self.assertNotIn("Save track", page)
        fields = {"csrf": self.state.csrf_token, "project": "github", "track": track["id"]}
        metadata = release(archive_bytes("Fixture build"), tag="v2", asset="game.zip")
        with patch("lib.publishing_github._release_token", return_value=""), patch(
            "lib.publishing_github._metadata", return_value=[metadata]
        ):
            picker = self.handler("/actions/publishing/browse-releases", fields)
            picker.do_POST()
        status, picker_page = picker._send.call_args.args[:2]
        self.assertEqual(status, panel.HTTPStatus.OK)
        revision = re.search(r'name="revision" value="([a-f0-9]+)"', picker_page).group(1)
        choice = html.unescape(re.search(r'<option value="([a-f0-9]+\|[^"]+)"', picker_page).group(1))
        self.publisher.save_project("other", "", "butler", "owner/game:test-linux", github_repository="owner/game")
        save_track(self.publisher, group["id"], "Testing", "", "", ["github", "other"],
                   track_id=track["id"], expected=digest(track))
        stale = self.handler("/actions/publishing/prepare", {**fields, "tag": "v2", "archive": choice, "revision": revision})
        with patch.object(self.state.publishing, "start_worker") as start:
            stale.do_POST()
            start.assert_not_called()
        status, warning = stale._send.call_args.args[:2]
        self.assertEqual(status, panel.HTTPStatus.UNPROCESSABLE_ENTITY)
        self.assertRegex(warning, r'role="alert"[^>]*>[^<]*track changed')
        self.assertIn("owner/game:test-linux", warning)
        self.assertEqual(self.publisher.status()["preparations"], [])
        self.publisher.save_project("github", "", "butler", "owner/game:test", github_repository="owner/game",
                                    github_asset="game-{tag}.zip")
        self.publisher.save_project("other", "", "butler", "owner/game:test-linux", github_repository="owner/game",
                                    github_asset="game-linux-{tag}.tar.gz")
        page = view.render_publishing(self.state, panel._PAGE_STYLE, **selection)
        self.assertIn('action="/actions/publishing/browse-track-releases"', page)
        self.assertIn("Choose GitHub release", page)
        with patch.object(self.state, "features", return_value=PanelFeatures(tools=frozenset({"steamcmd", "gh"}))):
            page = view.render_publishing(self.state, panel._PAGE_STYLE, **selection)
        self.assertRegex(page, r'class="status">[^<]*Butler')
        self.assertNotIn('action="/actions/publishing/browse-track-releases"', page)
        self.assertNotIn("Prepare rollout", page)

    def test_track_release_picker_checks_itch_and_steam_archives_before_preparation(self):
        group = save_group(self.publisher, "Example game")

        def save_itch(pattern):
            self.publisher.save_project("github", "", "butler", "owner/game:test", github_repository="owner/game",
                                        github_asset=pattern)

        save_itch("web-{tag}.zip")
        self.publisher.save_project("steam", "", "steamcmd", "123", depot="124", username="publisher",
                                    extra_depots="125", github_repository="owner/game",
                                    github_depot_assets="124=win-{tag}.zip\n125=linux-{tag}.tar.gz")
        track = save_track(self.publisher, group["id"], "Testing", "steam", "testing", ["github"])
        browse = panel.publishing_rollouts.RELEASES_ACTION
        fields = {"csrf": self.state.csrf_token, "track": track["id"]}
        payload = archive_bytes("fixture")
        ready = release(payload, asset="web-v1.0.zip", tag="v1.0")
        ready["assets"] += release(payload, asset="win-v1.0.zip", asset_id=43)["assets"]
        ready["assets"] += release(payload, asset="linux-v1.0.tar.gz", asset_id=44)["assets"]
        incomplete = release(payload, asset="web-v2.0.zip", tag="v2.0", prerelease=True)
        pending = release(payload, asset="win-v2.0.zip", asset_id=43)["assets"][0]
        incomplete["assets"].append({**pending, "state": "starter"})

        with patch("lib.publishing_github._release_token", return_value=""), patch(
            "lib.publishing_github._metadata", return_value=[release(payload, tag="draft", draft=True), incomplete, ready]
        ) as metadata:
            insecure = self.handler(browse, fields, proto="http")
            insecure.do_POST()
            self.assertEqual(insecure._send.call_args.args[0], panel.HTTPStatus.FORBIDDEN)
            repeated = self.handler(browse, {**fields, "tag": ["v1.0", "v2.0"]})
            repeated.do_POST()
            self.assertEqual(repeated._send.call_args.args[0], panel.HTTPStatus.BAD_REQUEST)
            metadata.assert_not_called()
            response = self.handler(browse, fields)
            response.do_POST()
            status, page = response._send.call_args.args[:2]
            self.assertEqual(status, panel.HTTPStatus.OK)
            metadata.assert_called_once_with("/repos/owner/game/releases?per_page=15", "", timeout=7)
            self.assertIn("Stable release", page)
            self.assertIn("Prerelease", page)
            self.assertLess(page.index("Stable release"), page.index("Prerelease"))
            self.assertIn("Steam beta · testing", page)
            self.assertIn("Archives available", page)
            self.assertNotIn("/tag/draft", page)
            self.assertIn("itch.io · owner/game:test", page)
            self.assertIn("Steam App 123 · depot 125", page)
            self.assertIn("<code>win-v2.0.zip</code> · Archive unavailable", page)
            self.assertIn("<code>linux-v2.0.tar.gz</code> · Archive unavailable", page)
            self.assertIn("Prepare v1.0", page)
            self.assertNotIn("Prepare v2.0", page)
            self.assertNotIn("Approve uploads", page)

            metadata.reset_mock()
            metadata.return_value = ready
            exact = self.handler(browse, {**fields, "tag": "v1.0"})
            exact.do_POST()
            self.assertIn("Prepare v1.0", exact._send.call_args.args[1])
            metadata.assert_called_once_with("/repos/owner/game/releases/tags/v1.0", token="", timeout=7)
            metadata.side_effect = TimeoutError
            unavailable = self.handler(browse, {**fields, "tag": "v1.0"})
            unavailable.do_POST()
            error_page = unavailable._send.call_args.args[1]
            self.assertIn("Could not read GitHub releases", error_page)
            self.assertRegex(error_page, r'name="tag"[^>]*value="v1.0"')
            self.assertNotIn("Prepare v1.0", error_page)

        preparation = {**fields, "revision": digest(track), "version": "v1.0",
                       "source_revision": re.search(r'name="source_revision" value="([a-f0-9]+)"', page).group(1)}
        self.assertEqual(self.publisher.status()["preparations"], [])
        save_itch("client-{tag}.zip")
        with patch.object(self.state.publishing, "start_worker") as worker, patch("lib.publishing_github._metadata") as metadata:
            stale = self.handler("/actions/publishing/rollout-start", preparation)
            stale.do_POST()
            status, page = stale._send.call_args.args[:2]
            self.assertEqual(status, panel.HTTPStatus.UNPROCESSABLE_ENTITY)
            self.assertIn("A build source changed.", page)
            self.assertRegex(page, r'name="tag"[^>]*value="v1.0"')
            self.assertIn("Check release archives", page)
            self.assertNotIn('action="/actions/publishing/rollout-start"', page)
            worker.assert_not_called()
            metadata.assert_not_called()

            save_itch("web-{tag}.zip")
            fresh = self.handler("/actions/publishing/rollout-start", preparation)
            fresh.do_POST()
            fresh.send_response.assert_called_once_with(panel.HTTPStatus.SEE_OTHER)
            worker.assert_called_once_with(queue="preparation")
            metadata.assert_not_called()
        snapshot = self.publisher.status()
        self.assertEqual(len(snapshot["preparations"]), 2)
        self.assertEqual(snapshot["runs"], [])

    def test_manual_track_preparation_preserves_the_entered_tag_on_error(self):
        group = save_group(self.publisher, "Example game")
        self.publisher.save_project("github", "", "butler", "owner/game:test",
                                    github_repository="owner/game", github_asset="game-{tag}.zip")
        track = save_track(self.publisher, group["id"], "Testing", "", "", ["github"])
        handler = self.handler("/actions/publishing/rollout-start", {
            "csrf": self.state.csrf_token, "track": track["id"], "revision": digest(track), "version": "bad/tag",
        })
        handler.do_POST()
        status, page = handler._send.call_args.args[:2]
        self.assertEqual(status, panel.HTTPStatus.UNPROCESSABLE_ENTITY)
        self.assertIn("Enter the exact GitHub release tag", page)
        self.assertRegex(page, r'name="version"[^>]*value="bad/tag"')
        self.assertNotIn('name="source_revision"', page)

    def test_cross_platform_picker_pins_each_itch_channel_and_steam_depot(self):
        group = import_github_group(self.publisher, "owner/game", 42, False)
        platforms = ("web", "windows", "linux")
        for platform in platforms:
            repository = "Owner/Game" if platform == "linux" else "owner/game"
            self.publisher.save_project(platform, "", "butler", f"owner/game:{platform}-testing", github_repository=repository)
        self.publisher.save_project("steam", "", "steamcmd", "123", depot="124", username="publisher",
                                    extra_depots="125", github_repository="owner/game")
        track = save_track(self.publisher, group["id"], "Testing", "steam", "testing", list(platforms))
        csrf = {"csrf": self.state.csrf_token, "track": track["id"]}
        payload = archive_bytes("fixture")
        assets = [release(payload, asset=platform + ".zip", asset_id=index, tag="v1")
                  for index, platform in enumerate(platforms, 42)]
        release_v1 = {**assets[0], "assets": [item["assets"][0] for item in assets]}

        def browse(tag=""):
            response = self.handler(panel.publishing_rollouts.RELEASES_ACTION, {**csrf, **({"tag": tag} if tag else {})})
            response.do_POST()
            status, page = response._send.call_args.args[:2]
            self.assertEqual(status, panel.HTTPStatus.OK)
            return page

        with patch("lib.publishing_github._release_token", return_value=""), patch(
            "lib.publishing_github._metadata", side_effect=lambda path, *args, **kwargs: release_v1 if "/tags/" in path else [release_v1]
        ):
            page = browse()
            self.assertNotIn("Choose archives for v1", page)
            self.assertIn("import a repository publishing plan", page)
            selections = {"archive." + platform: platform + ".zip" for platform in platforms}
            selections.update({"archive.steam.124": "windows.zip", "archive.steam.125": "linux.zip"})
            selected = {}
            for field, filename in selections.items():
                options = re.search(rf'<select name="{re.escape(field)}" required>(.*?)</select>', page).group(1)
                option = re.search(rf'<option value="([a-f0-9]{{64}}\|{re.escape(filename)})"( selected)?>', options)
                selected[field] = option.group(1)
                self.assertEqual(bool(option.group(2)), field.startswith("archive.") and ".steam." not in field)
            self.assertNotEqual(selected["archive.linux"], selected["archive.steam.125"])
            fields = {**csrf, "version": "v1", "revision": digest(track),
                      "source_revision": re.search(r'name="source_revision" value="([a-f0-9]+)"', page).group(1)}
            with patch.object(self.state.publishing, "start_worker") as worker:
                for bad, message in (({}, "every unmapped channel or depot"),
                                     ({**selected, "archive.steam.125": selected["archive.steam.124"]}, "different GitHub archive"),
                                     ({**selected, "archive.unrelated": selected["archive.steam.124"]}, "A build source changed")):
                    rejected = self.handler("/actions/publishing/rollout-start", {**fields, **bad})
                    rejected.do_POST()
                    self.assertEqual(rejected._send.call_args.args[0], panel.HTTPStatus.UNPROCESSABLE_ENTITY)
                    self.assertIn(message, rejected._send.call_args.args[1])
                    if bad:
                        self.assertIn('value="' + selected["archive.web"] + '" selected', rejected._send.call_args.args[1])
                worker.assert_not_called()
                self.assertEqual(self.publisher.status()["preparations"], [])
                urls = []
                for _ in range(2):
                    submitted = self.handler("/actions/publishing/rollout-start", {**fields, **selected})
                    submitted.do_POST()
                    submitted.send_response.assert_called_once_with(panel.HTTPStatus.SEE_OTHER)
                    urls.extend(value for header, value in (call.args for call in submitted.send_header.call_args_list) if header == "Location")
                self.assertEqual(urls[0], urls[1])
            self.assertIn("Open rollout for v1", browse())
            self.assertIn("Change archive choices for v1", browse())
            self.assertIn("Prepare v1", browse("v1"))

        requests = {item["project"]: item["source"] for item in self.publisher.status()["preparations"]}
        for platform in platforms:
            pin, _, filename = selected["archive." + platform].partition("|")
            repository = "Owner/Game" if platform == "linux" else "owner/game"
            self.assertEqual(requests[platform], {"kind": "github", "repository": repository, "tag": "v1",
                                                  "asset": filename, "archive_pin": pin})
        self.assertEqual({depot: item["asset"] for depot, item in requests["steam"]["depots"].items()},
                         {"124": "windows.zip", "125": "linux.zip"})
        self.assertEqual(self.publisher.status()["runs"], [])

    def test_replaces_missing_mapping_and_remembers_a_verified_version_pattern(self):
        group = import_github_group(self.publisher, "owner/game", 42, False)
        self.publisher.save_project("web", "", "butler", "owner/game:web-test", github_repository="owner/game", github_asset="old.zip")
        track = save_track(self.publisher, group["id"], "Testing", "", "", ["web"])
        tools = self.state.features().tools
        payload = archive_bytes("fixture")
        metadata = release(payload, asset="game-web-v1.2.zip", tag="v1.2")
        metadata["assets"] += release(payload, asset="game-linux-v1.2.zip", asset_id=43)["assets"]
        browse_path = panel.publishing_rollouts.RELEASES_ACTION
        csrf = {"csrf": self.state.csrf_token, "track": track["id"]}
        with patch("lib.publishing_github._release_token", return_value=""), patch(
            "lib.publishing_github._metadata", side_effect=lambda path, *args, **kwargs: metadata if "/tags/" in path else [metadata]
        ), patch.object(self.state.publishing, "start_worker") as worker:
            browse = self.handler(browse_path, csrf)
            browse.do_POST()
            page = browse._send.call_args.args[1]
            self.assertIn("<code>old.zip</code> · Archive unavailable", page)
            selection = re.search(r'value="([a-f0-9]{64}\|game-web-v1\.2\.zip)" selected', page).group(1)
            context = panel.publishing_rollouts.track_release_context(self.publisher, track["id"], tools)
            values = {**csrf, "revision": digest(track), "source_revision": context["source_revision"], "version": "v1.2", "remember": "yes"}
            stale = self.handler("/actions/publishing/rollout-start", {**values, "archive.web": "a" * 64 + "|game-web-v1.2.zip"})
            stale.do_POST()
            self.assertIn("A selected archive changed on GitHub", stale._send.call_args.args[1])
            with self.publisher.store.transaction() as db:
                self.assertEqual(self.publisher.store.get(db, "projects", "web")["github_asset"], "old.zip")
            worker.assert_not_called()
            accepted = self.handler("/actions/publishing/rollout-start", {**values, "archive.web": selection})
            accepted.do_POST()
            accepted.send_response.assert_called_once_with(panel.HTTPStatus.SEE_OTHER)
            worker.assert_called_once_with(queue="preparation")
            exact = self.handler(browse_path, {**csrf, "tag": "v1.2"})
            exact.do_POST()
            self.assertIn("Open rollout for v1.2", exact._send.call_args.args[1])
            metadata["assets"].pop(0)
            recent = self.handler(browse_path, csrf)
            recent.do_POST()
            self.assertIn('name="recheck" value="yes"', recent._send.call_args.args[1])
            recheck = self.handler(browse_path, {**csrf, "tag": "v1.2", "recheck": "yes"})
            recheck.do_POST()
            retry_page = recheck._send.call_args.args[1]
            self.assertIn("Open rollout for v1.2", retry_page)
            self.assertIn("Prepare v1.2", retry_page)
            self.assertIn('name="archive.web"', retry_page)
        with self.publisher.store.transaction() as db:
            self.assertEqual(self.publisher.store.get(db, "projects", "web")["github_asset"], "game-web-{tag}.zip")
            request, = self.publisher.store.records(db, "preparations")
            self.assertEqual(request["source"]["asset"], "game-web-v1.2.zip")
            self.assertEqual(request["source"]["archive_pin"], selection.partition("|")[0])
        self.assertEqual(self.publisher.status()["runs"], [])

    def test_adds_multiple_itch_channels_to_a_track_in_one_save(self):
        group = import_github_group(self.publisher, "owner/game", 42, False)
        self.publisher.save_project("first", "", "butler", "owner/game:testing", github_repository="owner/game")
        self.publisher.save_project("preview", "", "butler", "owner/game-demo:web", github_repository="owner/game")
        track = save_track(self.publisher, group["id"], "Testing", "", "", ["first"])
        save_track(self.publisher, group["id"], "Demo", "", "", ["preview"], edition="demo")
        fields = {"csrf": self.state.csrf_token, "group": group["id"], "track_id": track["id"], "revision": digest(track),
                  "step": "create", "provider": "butler", "game": "owner/game"}
        with patch.object(panel.WebPanelHandler, "_trusted_panel_proxy", return_value=True):
            setup = self.handler(github_projects.project_href(group["id"], "butler", track["id"]))
            setup.do_GET()
            self.assertIn('name="game" type="text" value="owner/game"', setup._send.call_args.args[1])
            invalid = self.handler(github_projects.ACTION, {**fields, "channel": "web-testing, testing"})
            invalid.do_POST()
            self.assertIn("already has a saved destination", invalid._send.call_args.args[1])
            with self.publisher.store.transaction() as db:
                self.assertNotIn("owner/game:web-testing", {item["target"] for item in self.publisher.store.records(db, "projects")})
                self.assertEqual(self.publisher.store.get(db, "publishing_tracks", track["id"]), track)
            added = self.handler(github_projects.ACTION, {**fields, "channel": "web-testing, windows-testing, linux-testing"})
            added.do_POST()
            self.assertEqual(added._send.call_args.args[0], panel.HTTPStatus.SEE_OTHER)
        with self.publisher.store.transaction() as db:
            saved = self.publisher.store.get(db, "publishing_tracks", track["id"])
            targets = {self.publisher.store.get(db, "projects", key)["target"] for key in saved["destinations"]}
            self.assertEqual(targets, {"owner/game:testing", "owner/game:web-testing", "owner/game:windows-testing", "owner/game:linux-testing"})

    def test_browser_artifact_check_on_single_build_and_rollout_reviews(self):
        group = save_group(self.publisher, "Example game")
        for project, entries in (("web", "index.html"), ("demo-web", "nested/index.html")):
            self.publisher.save_project(project, "", "butler", "owner/game:" + project,
                                        github_repository="owner/game", github_asset=project + ".zip")
            track = save_track(self.publisher, group["id"], project, "", "", [project], edition="demo" if project.startswith("demo") else "full")
            rollout = start_rollout(self.publisher, track["id"], digest(track), "v1", self.state.features().tools)
            data = BytesIO()
            with ZipFile(data, "w") as archive:
                archive.writestr(entries, "game output")
                archive.writestr("readme.txt", "fixture")
            payload = data.getvalue()
            metadata = release(payload, tag="v1", asset=project + ".zip")
            with patch("lib.publishing_github._release_token", return_value=""), patch(
                "lib.publishing_github._metadata", return_value=metadata
            ), patch("lib.publishing_preparation.download_release", side_effect=lambda source, token, output: output.write_bytes(payload)):
                work_preparations(self.publisher)
            details = rollout_details(self.publisher, rollout["id"])
            member, = details["members"]
            self.assertTrue(member["same_build"])
            self.assertEqual(bool(member["web_entry"]), project == "web")
            expected = "found at the build root" if project == "web" else "Browser play needs a lowercase"
            self.assertIn(expected, panel.publishing_rollouts.render_status(self.state, details, secure=True))
            handler = self.handler("/publishing?build=" + member["artifact"]["id"])
            handler.do_GET()
            self.assertIn(expected, handler._send.call_args.args[1])

    def test_demo_uses_the_same_tag_without_waiting_for_full_release_approval(self):
        group = import_github_group(self.publisher, "owner/game", 42, False)
        self.publisher.save_project("full", "", "butler", "owner/game:windows", github_repository="owner/game", github_asset="game-win.zip")
        self.publisher.save_project("demo", "", "butler", "owner/game:demo-windows", github_repository="owner/game")
        full = save_track(self.publisher, group["id"], "Default", "", "", ["full"])
        demo = save_track(self.publisher, group["id"], "Preview", "", "", ["demo"], edition="demo")
        tools = self.state.features().tools
        current = start_rollout(self.publisher, full["id"], digest(full), "v1", tools)

        def full_rollout():
            return panel.publishing_rollouts.render_status(self.state, rollout_details(self.publisher, current["id"]), secure=True)

        page = full_rollout()
        self.assertIn("Check Preview · Demo archives", page)
        self.assertIn(f'name="track" value="{demo["id"]}"', page)
        self.assertIn('name="tag" value="v1"', page)
        payload = archive_bytes("fixture")
        metadata = release(payload, asset="game-win.zip", tag="v1")
        metadata["assets"] += release(payload, asset="game-demo-win.zip", asset_id=43)["assets"]
        with patch("lib.publishing_github._release_token", return_value=""), patch("lib.publishing_github._metadata", return_value=metadata):
            page = panel.publishing_rollouts.render_track_releases(self.state, "", demo["id"], tag="v1")
        choice = re.search(r'value="([a-f0-9]{64}\|game-demo-win\.zip)" selected', page).group(1)
        context = panel.publishing_rollouts.track_release_context(self.publisher, demo["id"], tools)
        prepared = start_rollout(self.publisher, demo["id"], digest(demo), "v1", tools,
                                 source_revision=context["source_revision"], archives={"archive.demo": choice})
        self.assertIn(f'href="{panel.publishing_rollouts.rollout_href(prepared["id"])}">Open Preview · Demo rollout', full_rollout())
        self.assertEqual(self.publisher.status()["runs"], [])

    def test_accepts_a_picker_submission_with_every_supported_channel_and_depot(self):
        group = save_group(self.publisher, "Game")
        channels = [f"platform-{index}" for index in range(6)]
        for channel in channels:
            self.publisher.save_project(channel, "", "butler", "owner/game:" + channel, github_repository="owner/game")
        depots = [str(index) for index in range(101, 109)]
        self.publisher.save_project("steam", "", "steamcmd", "100", depot=depots[0], username="gamebuilder",
                                    extra_depots=",".join(depots[1:]), github_repository="owner/game")
        track = save_track(self.publisher, group["id"], "Testing", "steam", "testing", channels)
        context = panel.publishing_rollouts.track_release_context(self.publisher, track["id"], self.state.features().tools)
        fields = {"csrf": self.state.csrf_token, "track": track["id"], "version": "v1", "revision": digest(track),
                  "source_revision": context["source_revision"], **{f"archive.{channel}": "a" * 64 + "|game.zip" for channel in channels},
                  **{f"archive.steam.{depot}": "a" * 64 + f"|game-{depot}.zip" for depot in depots}}
        with patch.object(self.state.publishing, "start_worker"):
            handler = self.handler("/actions/publishing/rollout-start", fields)
            handler.do_POST()
        handler.send_response.assert_called_once_with(panel.HTTPStatus.SEE_OTHER)
        self.assertEqual(len(self.publisher.status()["preparations"]), 7)

    def test_repository_plan_requires_https_operator_and_the_current_review(self):
        group = import_github_group(self.publisher, "owner/game", 42, False)
        url = github_projects.plan_href(group["id"])
        fields = {"csrf": self.state.csrf_token, "group": group["id"]}
        spec = {"version": 1, "tracks": [{"name": "Demo", "edition": "demo", "itch": [
            {"target": "owner/game:demo-linux", "archive": "demo.zip", "hidden": False}]}]}

        def post(step, **extra):
            handler = self.handler(github_projects.ACTION, {**fields, "step": step, **extra})
            handler.do_POST()
            return handler._send.call_args

        with patch.object(panel.WebPanelHandler, "_trusted_panel_proxy", return_value=True), patch(
            "lib.publishing_plan.repository_publishing_plan", side_effect=lambda *args, **kwargs: json.dumps(spec).encode()
        ) as fetch:
            denied = self.handler(url, proto="http")
            denied.do_GET()
            self.assertEqual(denied._send.call_args.args[0], panel.HTTPStatus.FORBIDDEN)
            allowed = self.handler(url)
            allowed.do_GET()
            self.assertIn("Load publishing plan", allowed._send.call_args.args[1])
            fetch.assert_not_called()
            reviewed = post("plan-review").args[1]
            self.assertIn("Demo · Demo", reviewed)
            self.assertIn("Standard visibility for new channel", reviewed)
            review = re.search(r'name="plan_review" value="([a-f0-9]+)"', reviewed).group(1)
            spec["tracks"][0]["itch"][0]["archive"] = "changed.zip"
            stale = post("plan-apply", plan_review=review).args[1]
            self.assertIn("The repository plan or VM settings changed", stale)
            self.assertNotIn("owner/game:demo-linux", {item["target"] for item in self.publisher.status()["projects"]})
            new_review = re.search(r'name="plan_review" value="([a-f0-9]+)"', post("plan-review").args[1]).group(1)
            applied = post("plan-apply", plan_review=new_review)
            self.assertEqual(applied.args[0], panel.HTTPStatus.SEE_OTHER)
            self.assertEqual(applied.kwargs["headers"]["Location"], github_projects.project_href(group["id"]))
            from_setup = post("quick-open").args[1]
            self.assertIn("Save publishing plan", from_setup)
            self.assertIn('name="quick_setup" value="yes"', from_setup)
            setup_review = re.search(r'name="plan_review" value="([a-f0-9]+)"', from_setup).group(1)
            applied = post("plan-apply", plan_review=setup_review, quick_setup="yes")
            self.assertEqual(applied.kwargs["headers"]["Location"], panel.publishing_workflow.href(group["id"]))
        demo = next(item for item in self.publisher.status()["projects"] if item["target"] == "owner/game:demo-linux")
        self.assertEqual(demo["github_asset"], "changed.zip")
        self.assertEqual(self.publisher.status()["preparations"], [])

    def test_completed_github_rollout_hands_off_the_same_tag_to_default(self):
        group = save_group(self.publisher, "Example game")
        source = {"github_repository": "owner/game"}
        self.publisher.save_project("steam", "", "steamcmd", "123", depot="124", username="publisher",
                                    github_asset="game-{tag}.zip", **source)
        for key in ("test", "web"):
            self.publisher.save_project(key, "", "butler", "owner/game:" + key, github_asset="game-{tag}.zip", **source)
        testing = save_track(self.publisher, group["id"], "Testing", "steam", "testing", ["test"])
        default = save_track(self.publisher, group["id"], "Default", "steam", "public", ["web"])
        other_group = save_group(self.publisher, "Other project")
        self.publisher.save_project("another", "", "butler", "owner/other:web", github_asset="game-{tag}.zip", **source)
        save_track(self.publisher, other_group["id"], "Unrelated", "", "", ["another"])

        tools = self.state.features().tools
        rollout = start_rollout(self.publisher, testing["id"], digest(testing), "v2", tools)
        payload = archive_bytes("fixture")
        metadata = release(payload, asset="game-v2.zip", tag="v2")
        details = rollout_details(self.publisher, rollout["id"])
        self.assertIn("Check Default archives", panel.publishing_rollouts.render_status(self.state, details, secure=True))
        with patch("lib.publishing_github._release_token", return_value=""), \
                patch("lib.publishing_github._metadata", return_value=metadata), \
                patch("lib.publishing_preparation.download_release", side_effect=lambda source, token, output: output.write_bytes(payload)):
            work_preparations(self.publisher)
        details = rollout_details(self.publisher, rollout["id"])
        approved = approve_rollout(self.publisher, rollout["id"], review_token(details), "operator", tools)
        with self.publisher.store.transaction() as db:
            for member in approved["members"]:
                run = self.publisher.store.get(db, "runs", member["run"])
                self.publisher.store.put(db, "runs", {**run, "state": "uploaded", "receipt": "456"})
        details = rollout_details(self.publisher, rollout["id"])
        self.assertIn("Check Default archives", panel.publishing_rollouts.render_status(self.state, details, secure=True))
        confirm_steam(self.publisher, rollout["id"], "456", "operator")
        handler = self.handler(panel.publishing_rollouts.rollout_href(rollout["id"]))
        handler.do_GET()
        page = handler._send.call_args.args[1]
        handoff = page.partition("Continue to another track")[2]
        self.assertIn("Check Default archives", handoff)
        self.assertNotIn("Check Unrelated archives", handoff)
        self.assertIn(f'name="track" value="{default["id"]}"', handoff)
        self.assertIn('name="tag" value="v2"', handoff)

        browse = panel.publishing_rollouts.RELEASES_ACTION
        fields = {"csrf": self.state.csrf_token, "track": default["id"]}
        with patch("lib.publishing_github._release_token", return_value=""), patch(
            "lib.publishing_github._metadata", return_value=metadata
        ) as lookup:
            picker = self.handler(browse, {**fields, "tag": "v2"})
            picker.do_POST()
            lookup.assert_called_once_with("/repos/owner/game/releases/tags/v2", token="", timeout=7)
        self.assertIn("Prepare v2", picker._send.call_args.args[1])
        self.assertEqual(len(self.publisher.status()["runs"]), 2)
        with self.publisher.store.transaction() as db:
            self.assertEqual(len(self.publisher.store.records(db, "rollouts")), 1)

        next_rollout = start_rollout(self.publisher, default["id"], digest(default), "v2", tools)
        next_url = panel.publishing_rollouts.rollout_href(next_rollout["id"])
        handler = self.handler(panel.publishing_rollouts.rollout_href(rollout["id"]))
        handler.do_GET()
        handoff = handler._send.call_args.args[1].partition("Continue to another track")[2]
        self.assertIn(f'href="{next_url}">Open Default rollout', handoff)
        self.assertNotIn("Check Default archives", handoff)
        with patch("lib.publishing_github._metadata") as lookup:
            picker = self.handler(browse, {**fields, "tag": "v2"})
            picker.do_POST()
            lookup.assert_not_called()
        page = picker._send.call_args.args[1]
        self.assertIn(f'href="{next_url}">Open rollout for v2', page)
        self.assertNotIn("Prepare v2", page)
        with patch("lib.publishing_github._release_token", return_value=""), patch(
            "lib.publishing_github._metadata", return_value=[metadata]
        ):
            picker = self.handler(browse, fields)
            picker.do_POST()
        self.assertIn(f'href="{next_url}">Open rollout for v2', picker._send.call_args.args[1])
        self.assertEqual(len(self.publisher.status()["runs"]), 2)

        self.publisher.save_project("web", "", "butler", "owner/game:web", github_asset="other-{tag}.zip", **source)
        with patch("lib.publishing_github._release_token", return_value=""), patch(
            "lib.publishing_github._metadata", return_value=metadata
        ) as lookup:
            picker = self.handler(browse, {**fields, "tag": "v2"})
            picker.do_POST()
            lookup.assert_called_once()
        self.assertIn("<code>other-v2.zip</code> · Archive unavailable", picker._send.call_args.args[1])
        self.assertNotIn("Open rollout for v2", picker._send.call_args.args[1])

    def test_rollout_checks_itch_processing_without_leaving_the_rollout(self):
        group = save_group(self.publisher, "Example game")
        self.publisher.save_project("steam", str(self.repo), "steamcmd", "123", depot="124", username="publisher")
        track = save_track(self.publisher, group["id"], "Testing", "steam", "testing", ["game"])
        tools = self.state.features().tools
        rollout = start_rollout(self.publisher, track["id"], digest(track), "internal-1", tools)
        work_preparations(self.publisher)
        details = rollout_details(self.publisher, rollout["id"])
        approved = approve_rollout(self.publisher, rollout["id"], review_token(details), "operator", tools)
        with self.publisher.store.transaction() as db:
            for member in approved["members"]:
                run = self.publisher.store.get(db, "runs", member["run"])
                run.update(state="uploaded", receipt="456")
                if member["provider"] == "butler":
                    run.update(itch_check={"state": "observed", "automatic_ended": True},
                               itch_observation={"result": "processing", "head_build_id": "455"})
                self.publisher.store.put(db, "runs", run)
        url = panel.publishing_rollouts.rollout_href(rollout["id"])

        def get_rollout():
            handler = self.handler(url)
            handler.do_GET()
            self.assertEqual(handler._send.call_args.args[0], panel.HTTPStatus.OK)
            return handler._send.call_args.args[1]

        page = get_rollout()
        self.assertIn("itch.io processing is still pending at last check", page)
        self.assertIn("Check itch.io again", page)
        self.assertIn("Record Steam switch", page)
        action = "/actions/publishing/rollout-itch-check"
        fields = {"csrf": self.state.csrf_token, "rollout": rollout["id"]}
        with patch.object(self.state.publishing, "start_worker") as worker:
            invalid = self.handler(action, {**fields, "destination": "steam"})
            invalid.do_POST()
            self.assertEqual(invalid._send.call_args.args[0], panel.HTTPStatus.UNPROCESSABLE_ENTITY)
            worker.assert_not_called()
            valid = self.handler(action, {**fields, "destination": "game"})
            valid.do_POST()
            valid.send_response.assert_called_once_with(panel.HTTPStatus.SEE_OTHER)
            valid.send_header.assert_any_call("Location", url)
            worker.assert_called_once_with(queue="preparation")
        self.assertIn("Checking itch.io processing", get_rollout())
        with patch("lib.publishing_itch._observe", return_value={"state": "observed", "result": "current", "head_build_id": "456"}):
            self.assertTrue(work_check(self.publisher))
        page = get_rollout()
        self.assertIn("Current at last itch.io check", page)
        self.assertIn("Record Steam switch", page)
        self.assertNotIn("Verify the current build on any unconfirmed itch.io channels", page)
        self.assertEqual(len(self.publisher.status()["runs"]), 2)

    def test_rollout_links_the_earlier_upload_that_blocks_approval(self):
        previous = self.publisher.upload(self.publisher.prepare("game")["id"], principal="operator")
        with self.publisher.store.transaction() as db:
            self.publisher.store.put(db, "runs", {**previous, "state": "unknown"})
        complete_record(str(self.repo), "build", "v2", self.project["record"])
        group = save_group(self.publisher, "Example game")
        track = save_track(self.publisher, group["id"], "Default", "", "", ["game"])
        tools = self.state.features().tools
        rollout = start_rollout(self.publisher, track["id"], digest(track), "v2", tools)
        work_preparations(self.publisher)
        handler = self.handler(panel.publishing_rollouts.rollout_href(rollout["id"]))
        handler.do_GET()
        page = handler._send.call_args.args[1]
        self.assertIn(f'href="/publishing?run={previous["id"]}#run-{previous["id"]}"', page)
        self.assertIn("Open upload to reconcile", page)
        self.assertIn('data-watch-recovery="true"', page)
        self.assertNotIn("Approve uploads", page)
        self.publisher.reconcile_from_panel(previous["id"], "not-submitted", "Checked itch.io", "operator")
        handler.do_GET()
        page = handler._send.call_args.args[1]
        self.assertIn('data-watch-recovery="false"', page)
        self.assertIn("Approve uploads", page)

    def test_rollout_clears_failed_itch_processing_then_approves_only_the_retry(self):
        group = save_group(self.publisher, "Example game")
        self.publisher.save_project("steam", str(self.repo), "steamcmd", "123", depot="124", username="publisher")
        track = save_track(self.publisher, group["id"], "Testing", "steam", "testing", ["game"])
        tools = self.state.features().tools
        rollout = start_rollout(self.publisher, track["id"], digest(track), "internal-1", tools)
        work_preparations(self.publisher)
        details = rollout_details(self.publisher, rollout["id"])
        approved = approve_rollout(self.publisher, rollout["id"], review_token(details), "operator", tools)
        steam, itch = (member["run"] for member in approved["members"])
        with self.publisher.store.transaction() as db:
            for run_id, receipt in ((steam, "123"), (itch, "456")):
                run = self.publisher.store.get(db, "runs", run_id)
                self.publisher.store.put(db, "runs", {**run, "state": "uploaded", "receipt": receipt})
        queue_check(self.publisher, itch)
        with patch("lib.publishing_itch._observe", return_value={"state": "observed", "result": "failed", "head_build_id": "455"}):
            self.assertTrue(work_check(self.publisher))
        with self.publisher.store.transaction() as db:
            failed = self.publisher.store.get(db, "runs", itch)
        url = panel.publishing_rollouts.rollout_href(rollout["id"])
        page = self.handler(url)
        page.do_GET()
        self.assertIn("Record failed processing and allow retry", page._send.call_args.args[1])
        self.assertNotIn("Approve uploads", page._send.call_args.args[1])
        self.assertIn("Record Steam switch", page._send.call_args.args[1])
        fields = {"csrf": self.state.csrf_token, "rollout": rollout["id"], "run": itch,
                  "observed_at": str(failed["itch_observation"]["at"])}
        path = "/actions/publishing/rollout-itch-allow-retry"
        previous_review = review_token(rollout_details(self.publisher, rollout["id"]))
        with patch.object(self.state.publishing, "start_worker") as worker:
            for invalid in ({"csrf": "invalid"}, {"run": steam}, {"observed_at": "0"}):
                handler = self.handler(path, {**fields, **invalid})
                handler.do_POST()
                expected = panel.HTTPStatus.FORBIDDEN if "csrf" in invalid else panel.HTTPStatus.UNPROCESSABLE_ENTITY
                self.assertEqual(handler._send.call_args.args[0], expected)
            with file_lock(self.publisher.store.root / "butler.lock"):
                busy = self.handler(path, fields)
                busy.do_POST()
                self.assertIn("Wait for the current Butler operation", busy._send.call_args.args[1])
            handler = self.handler(path, fields)
            handler.do_POST()
            handler.send_response.assert_called_once_with(panel.HTTPStatus.SEE_OTHER)
            handler.send_header.assert_any_call("Location", url)
            worker.assert_not_called()
            self.assertEqual({run["id"]: run["state"] for run in self.publisher.status()["runs"]},
                             {steam: "uploaded", itch: "processing-failed"})
            page.do_GET()
            self.assertIn("Review and approve the remaining uploads", page._send.call_args.args[1])
            path = "/actions/publishing/rollout-approve"
            fields = {"csrf": self.state.csrf_token, "rollout": rollout["id"], "confirmation": "yes"}
            stale = self.handler(path, {**fields, "revision": previous_review})
            stale.do_POST()
            self.assertEqual(stale._send.call_args.args[0], panel.HTTPStatus.UNPROCESSABLE_ENTITY)
            worker.assert_not_called()
            current = review_token(rollout_details(self.publisher, rollout["id"]))
            handler = self.handler(path, {**fields, "revision": current})
            handler.do_POST()
            handler.send_response.assert_called_once_with(panel.HTTPStatus.SEE_OTHER)
            worker.assert_called_once_with()
        runs = [run for run in self.publisher.status()["runs"] if run["id"] not in {steam, itch}]
        retry, = runs
        self.assertEqual((retry["project"], retry["state"]), ("game", "queued"))

    def test_steam_branch_picker_and_live_check_keep_review_and_default_handoff(self):
        self.publisher.save_project("steam", str(self.repo), "steamcmd", "123", depot="124", username="publisher")
        upload = self.publisher.upload(self.publisher.prepare("steam")["id"])
        with self.publisher.store.transaction() as db:
            self.publisher.store.put(db, "runs", {**upload, "state": "uploaded", "receipt": "456"})
        manual = self.publisher.create_release(upload["id"])
        set_api_key_from_panel(self.publisher, "a" * 32)

        def post(action, **values):
            handler = self.handler("/actions/publishing/" + action, {"csrf": self.state.csrf_token, **values})
            handler.do_POST()
            handler.send_response.assert_called_once_with(panel.HTTPStatus.SEE_OTHER)
            return handler.send_header.call_args_list[0].args[1]

        beta = {"betas": {"public": {"buildid": 100}, "qa": {"buildid": 200, "reqpassword": True},
                          "primary": {"buildid": 100, "isdefault": True}}}
        with patch("lib.publishing_steam.request", return_value=beta) as request:
            denied = self.handler("/actions/publishing/steam-branches", {"csrf": self.state.csrf_token, "run": upload["id"]})
            denied.headers.replace_header("X-Basaltwater-User", "other")
            denied.do_POST()
            self.assertEqual(denied._send.call_args.args[0], panel.HTTPStatus.FORBIDDEN)
            request.assert_not_called()
            self.assertEqual(post("steam-branches", run=upload["id"]), f'/publishing?run={upload["id"]}#run-{upload["id"]}')
            request.assert_called_once_with(self.state.publishing, "GetAppBetas", {"appid": "123"})
        handler = self.handler("/publishing?run=" + upload["id"])
        with patch("lib.publishing_steam.request", side_effect=AssertionError("GET network")):
            handler.do_GET()
        page = handler._send.call_args.args[1]
        picker = re.search(r'<select name="branch"[^>]*>(.*?)</select>', page).group(1)
        self.assertIn('<option value="qa">qa · BuildID 200 · Password required</option>', picker)
        self.assertNotIn('value="public"', picker)
        self.assertNotIn('value="primary"', picker)
        self.assertNotIn("a" * 32, page)

        with self.publisher.store.transaction() as db:
            self.publisher.store.put(db, "runs", {**upload, "id": "next-upload", "state": "uploaded", "receipt": "457"})
        with patch("lib.publishing_steam.request", side_effect=AssertionError("GET network")):
            page = view.render_publishing(self.state, panel._PAGE_STYLE, run_id="next-upload")
        next_upload = page.partition('id="run-next-upload"')[2].partition('Manual Steamworks handoff')[0]
        self.assertIn('name="run" value="next-upload"', next_upload)
        self.assertIn('<option value="qa">qa · BuildID 200 · Password required</option>', next_upload)
        self.assertNotIn('value="public"', next_upload)

        with patch("lib.publishing_steam.request", side_effect=[{"builds": [{"buildid": 456}]}, beta]):
            release_id = post("beta-prepare", run=upload["id"], branch="qa").removeprefix("/publishing?view=releases#release-")
        page = view.render_publishing(self.state, panel._PAGE_STYLE, run_id=upload["id"])
        self.assertIn(f'href="/publishing?view=releases#release-{release_id}">Open beta review · qa', page)
        missing_approval = self.handler("/actions/publishing/beta-promote", {"csrf": self.state.csrf_token, "release": release_id})
        missing_approval.do_POST()
        self.assertEqual(missing_approval._send.call_args.args[0], panel.HTTPStatus.UNPROCESSABLE_ENTITY)
        with patch.object(self.state.publishing, "start_worker"):
            post("beta-promote", release=release_id, confirmation="yes")
        page = view.render_publishing(self.state, panel._PAGE_STYLE, run_id=upload["id"])
        self.assertIn(f'href="/publishing?view=releases#release-{release_id}">View beta promotion status · qa', page)
        releases = view.render_publishing(self.state, panel._PAGE_STYLE, view="releases")
        self.assertIn('>View promotion progress</a>', releases)
        with patch("lib.publishing_steam.request", side_effect=[{"builds": [{"buildid": 456}]}, beta]):
            followup_id = post("beta-prepare", run=upload["id"], branch="qa").removeprefix("/publishing?view=releases#release-")
        with self.publisher.store.transaction() as db:
            promote = next(item for item in self.publisher.store.records(db, "runs") if item["operation"] == "promote-beta")
            self.publisher.store.put(db, "runs", {**promote, "state": "unknown"})
            release = self.publisher.store.get(db, "releases", release_id)
            self.publisher.store.put(db, "releases", {**release, "state": "unknown"})
        page = view.render_publishing(self.state, panel._PAGE_STYLE, run_id=upload["id"])
        self.assertIn(f'href="/publishing?view=releases#release-{release_id}">Reconcile beta promotion · qa', page)
        page = view.render_publishing(self.state, panel._PAGE_STYLE, view="releases")
        followup = page.partition(f'id="release-{followup_id}"')[2].partition('</details>')[0]
        self.assertIn(f'href="#release-{release_id}">Reconcile the previous Steam promotion', followup)
        self.assertNotIn("Promote to Steam beta", followup)
        unresolved = page.partition(f'id="release-{release_id}"')[2].partition('</details>')[0]
        self.assertIn("Check live BuildID on Steam", unresolved)
        self.assertIn(f'href="/publishing?run={promote["id"]}#run-{promote["id"]}">Record the outcome manually', unresolved)

        post("reconcile", run=promote["id"], outcome="not-submitted", receipt="Verified in Steamworks")
        page = view.render_publishing(self.state, panel._PAGE_STYLE, view="releases")
        not_applied = page.partition(f'id="release-{release_id}"')[2].partition('</details>')[0]
        self.assertIn("Check branch again", not_applied)
        self.assertNotIn("Promote to Steam beta", not_applied)
        with patch.object(self.state.publishing, "start_worker"):
            post("beta-promote", release=followup_id, confirmation="yes")
        with self.publisher.store.transaction() as db:
            promote = next(item for item in self.publisher.store.records(db, "runs") if item.get("release") == followup_id)
            self.publisher.store.put(db, "runs", {**promote, "state": "unknown"})
            followup = self.publisher.store.get(db, "releases", followup_id)
            self.publisher.store.put(db, "releases", {**followup, "state": "unknown"})

        self.publisher.save_project("steam", str(self.repo), "steamcmd", "123", depot="124", username="publisher",
                                    github_repository="example/game", github_asset="windows.zip")
        release_id = followup_id
        page = view.render_publishing(self.state, panel._PAGE_STYLE, run_id=upload["id"])
        self.assertIn(f'href="/publishing?view=releases#release-{release_id}">Reconcile beta promotion · qa', page)
        page = view.render_publishing(self.state, panel._PAGE_STYLE, view="releases")
        unresolved = page.partition(f'id="release-{release_id}"')[2].partition('</details>')[0]
        self.assertIn(f'href="/publishing?run={promote["id"]}#run-{promote["id"]}">Record the outcome manually', unresolved)

        with patch("lib.publishing_steam.request", side_effect=TimeoutError):
            failed = self.handler("/actions/publishing/steam-beta-check", {"csrf": self.state.csrf_token, "release": release_id})
            failed.do_POST()
        status, page = failed._send.call_args.args[:2]
        self.assertEqual(status, panel.HTTPStatus.UNPROCESSABLE_ENTITY)
        self.assertIn(f'data-publishing-card="release-{release_id}" open', page)

        beta["betas"]["qa"]["buildid"] = 456
        with patch("lib.publishing_steam.request", return_value=beta) as request:
            self.assertEqual(post("steam-beta-check", release=release_id), "/publishing?view=releases#release-" + release_id)
            request.assert_called_once_with(self.state.publishing, "GetAppBetas", {"appid": "123"})
        with self.publisher.store.transaction() as db:
            self.assertEqual(self.publisher.store.get(db, "releases", release_id)["state"], "verified")
            self.assertEqual(self.publisher.store.get(db, "releases", manual["id"])["state"], "awaiting-steamworks")

    def test_expired_steam_beta_review_refreshes_the_same_branch_without_approval(self):
        self.publisher.save_project("steam", str(self.repo), "steamcmd", "123", depot="124", username="publisher")
        upload = self.publisher.upload(self.publisher.prepare("steam")["id"])
        with self.publisher.store.transaction() as db:
            self.publisher.store.put(db, "runs", {**upload, "state": "uploaded", "receipt": "456"})
        set_api_key_from_panel(self.publisher, "a" * 32)
        from lib.publishing_steam import prepare_beta

        betas = {"betas": {"public": {"buildid": 100}, "qa": {"buildid": 200, "reqpassword": True}}}
        builds = {"builds": [{"buildid": 456}]}
        with patch("lib.publishing_steam.request", side_effect=[builds, betas]), patch("lib.publishing_steam.now", return_value=1):
            expired = prepare_beta(self.publisher, upload["id"], "qa")
        self.state.publishing_auth.views = lambda: []
        page = view.render_publishing(self.state, panel._PAGE_STYLE, view="releases")
        self.assertIn("Branch check expired", page)
        self.assertIn("Check branch again", page)
        self.assertNotIn("Approve BuildID 456 for qa", page)
        approve = self.handler("/actions/publishing/beta-promote", {"csrf": self.state.csrf_token,
                               "release": expired["id"], "confirmation": "yes"})
        with patch("lib.publishing_steam.request") as request:
            approve.do_POST()
            request.assert_not_called()
        self.assertEqual(approve._send.call_args.args[0], panel.HTTPStatus.UNPROCESSABLE_ENTITY)
        error_page = approve._send.call_args.args[1]
        self.assertIn(f'data-publishing-card="release-{expired["id"]}" open', error_page)
        review = error_page.split(f'data-publishing-card="release-{expired["id"]}"', 1)[1].split("</details>", 1)[0]
        self.assertRegex(review, r'role="alert">[^<]*expired')
        self.assertIn('action="/actions/publishing/beta-prepare', review)
        self.assertNotIn('action="/actions/publishing/beta-promote', review)

        betas["betas"]["qa"]["buildid"] = 300
        refresh = self.handler("/actions/publishing/beta-prepare", {"csrf": self.state.csrf_token,
                               "run": upload["id"], "branch": "qa"})
        with patch("lib.publishing_steam.request", side_effect=[builds, betas]) as request:
            refresh.do_POST()
        refresh.send_response.assert_called_once_with(panel.HTTPStatus.SEE_OTHER)
        self.assertEqual([call.args[1] for call in request.call_args_list], ["GetAppBuilds", "GetAppBetas"])
        snapshot = self.publisher.status()
        updated = snapshot["releases"][0]
        self.assertEqual((updated["branch"], updated["build_id"], updated["previous_build"]), ("qa", "456", "300"))
        self.assertNotEqual(updated["id"], expired["id"])
        self.assertEqual(len(snapshot["runs"]), 1)
        page = view.render_publishing(self.state, panel._PAGE_STYLE, view="releases")
        self.assertIn("Approve BuildID 456 for qa", page)
        with self.publisher.store.transaction() as db:
            self.publisher.store.put(db, "releases", {**updated, "state": "preflight-failed"})
        page = view.render_publishing(self.state, panel._PAGE_STYLE, view="releases")
        release_card = page.partition(f'id="release-{updated["id"]}"')[2].partition('</details>')[0]
        self.assertIn("Check branch again", release_card)
        self.assertIn(f'name="run" value="{upload["id"]}"', release_card)
        self.assertIn('name="branch" value="qa"', release_card)
        self.assertNotIn("Promote to Steam beta", release_card)

    def test_build_status_is_proxy_only_and_renders_independent_observations(self):
        project = self.publisher.save_project("ci", "", "butler", "owner/game:web",
                                              github_repository="owner/game", github_asset="game.zip")
        shared = self.publisher.save_project("shared", "", "butler", "owner/game:linux",
                                              archive_root=str(self.home / "releases" / "game"))
        now = time.time()
        monitor = self.state.publishing_build_status
        sources = [project_build_sources(item)[0] for item in (project, shared)]
        observations = {
            sources[0]: {"checked": now, "observed": now, "error": "",
                         "data": {"runs": [{"name": "<Build>", "ref": "v2", "number": 42, "state": "in_progress",
                                            "updated": now, "url": "https://github.com/owner/game/actions/runs/12"}]}},
            sources[1]: {"checked": now, "observed": now, "error": "", "data": {"version": "v1",
                         "job": {"state": "building", "job": "1" * 32, "version": "v2", "updated": now - 500}}},
        }
        with patch.object(monitor, "request") as refresh, patch.object(monitor, "readings", return_value=observations):
            handler = self.handler(view.BUILD_STATUS_PATH)
            handler.headers.replace_header("X-Basaltwater-User", "other")
            handler.do_GET()
            self.assertEqual(handler._send.call_args.args[0], panel.HTTPStatus.FORBIDDEN)
            refresh.assert_not_called()
            handler = self.handler(view.BUILD_STATUS_PATH)
            handler.do_GET()
        refresh.assert_called_once()
        status, fragment, _ = handler._send.call_args.args
        self.assertEqual(status, panel.HTTPStatus.OK)
        self.assertIn("Build status stale", fragment)
        self.assertIn("Latest received ZIP <code>v1</code>", fragment)
        self.assertIn('href="https://github.com/owner/game/actions/runs/12"', fragment)
        self.assertIn("&lt;Build&gt;", fragment)
        self.assertIn(">Running<", fragment)
        self.assertNotIn("Approve upload", fragment)

    def test_account_status_is_https_only_and_does_not_read_builds(self):
        session = {"provider": "butler", "state": "running", "id": "fixture-session", "challenge": "redirect",
                   "message": "Authorize Butler.", "link": "https://itch.io/user/oauth?client_id=butler"}
        self.state.publishing_auth.views = Mock(return_value=[session])
        with patch.object(self.state.publishing.store, "snapshot", side_effect=AssertionError("loaded builds")), \
                patch("subprocess.Popen", side_effect=AssertionError("GET process")), \
                patch("http.client.HTTPSConnection", side_effect=AssertionError("GET network")):
            handler = self.handler(view.ACCOUNT_STATUS_PATH)
            handler.do_GET()
        status, fragment, _ = handler._send.call_args.args
        self.assertEqual(status, panel.HTTPStatus.OK)
        self.assertIn('data-state="running"', fragment)
        self.assertIn('name="challenge" value="redirect"', fragment)
        self.assertIn(session["link"], fragment)
        self.assertNotIn('id="builds"', fragment)
        self.assertNotIn('id="writing"', fragment)
        self.state.publishing_auth.views.reset_mock()
        for proto, identity, query, status in (
            ("http", "operator", "", 403), ("https", "", "", 403), ("https", "other", "", 403),
            ("https", "operator", "?extra=1", 400),
        ):
            handler = self.handler(view.ACCOUNT_STATUS_PATH + query, proto=proto)
            handler.headers.replace_header("X-Basaltwater-User", identity)
            handler.do_GET()
            self.assertEqual(handler._send.call_args.args[0], status)
            self.assertNotIn(session["link"], handler._send.call_args.args[1])
        with patch.object(self.state, "features", return_value=PanelFeatures()):
            handler = self.handler(view.ACCOUNT_STATUS_PATH)
            handler.do_GET()
            self.assertEqual(handler._send.call_args.args[0], panel.HTTPStatus.NOT_FOUND)
        handler = self.handler("/publishing", proto="http")
        handler.do_GET()
        self.assertIn("Read-only access", handler._send.call_args.args[1])
        self.assertNotIn(session["link"], handler._send.call_args.args[1])
        self.state.publishing_auth.views.assert_not_called()

    def test_workflow_status_shows_the_final_prepared_build_without_account_data(self):
        from lib.publishing_preparation import queue_preparation

        request = queue_preparation(self.publisher, "game")
        self.state.publishing_auth.views = Mock(side_effect=AssertionError("loaded interactive sessions"))
        for expected in ("true", "false"):
            handler = self.handler(view.WORKFLOW_STATUS_PATH + "?preparation=" + request["id"])
            handler.do_GET()
            status, fragment, _ = handler._send.call_args.args
            self.assertEqual(status, panel.HTTPStatus.OK)
            self.assertIn(f'data-active="{expected}"', fragment)
            self.assertNotIn('id="accounts"', fragment)
            self.assertNotIn('id="writing"', fragment)
            if expected == "true":
                self.assertIn("Build preparations in progress", fragment)
                self.assertIn(f'href="/publishing?preparation={request["id"]}">View preparation progress', fragment)
                work_preparations(self.publisher)
            else:
                with self.publisher.store.transaction() as db:
                    artifact = self.publisher.store.get(db, "preparations", request["id"])["artifact"]
                prepared, = self.publisher.status()["artifacts"]
                self.assertEqual(prepared["file_count"], 1)
                self.assertNotIn("entries", prepared)
                self.assertIn(f'id="build-{artifact}"', fragment)
                self.assertNotIn(f'id="preparation-{request["id"]}"', fragment)
                self.assertIn(f'href="/publishing?build={artifact}#build-{artifact}">Review prepared build internal-1', fragment)
                self.assertIn("Approve upload", fragment)

    def test_shared_zip_can_be_configured_prepared_and_reviewed_in_panel(self):
        share = self.home / "build-share"
        share.mkdir()
        with ZipFile(share / "game-v1.zip", "w") as archive:
            archive.writestr("index.html", "Completed web game")
        record = complete_archive(str(share), "game-v1.zip", "v1")
        handler = self.handler("/actions/publishing/project", {"csrf": self.state.csrf_token,
            "id": "shared", "provider": "butler", "target": "owner/game:web", "archive_root": str(share),
            "record": ".basaltwater/publishing-complete.json"})
        handler.do_POST()
        self.assertEqual(handler.send_response.call_args.args[0], panel.HTTPStatus.SEE_OTHER)
        with patch.object(self.state.publishing, "start_worker") as worker:
            handler = self.handler("/actions/publishing/prepare", {"csrf": self.state.csrf_token, "project": "shared"})
            handler.do_POST()
            self.assertEqual(handler.send_response.call_args.args[0], panel.HTTPStatus.SEE_OTHER)
        worker.assert_called_once_with(queue="preparation")
        work_preparations(self.publisher)
        status = self.publisher.status()
        page = view.render_publishing(self.state, panel._PAGE_STYLE, artifact_id=status["artifacts"][0]["id"])
        for label in ("game-v1.zip", "ZIP SHA-256", record["sha256"], "Approve v1 for owner/game:web"):
            self.assertIn(label, page)
        destination = view.render_publishing(self.state, panel._PAGE_STYLE, view="destination", destination_id="shared")
        self.assertIn("Prepare latest shared ZIP", destination)
        self.assertIn("Schedule build preparation", destination)
        self.assertEqual(status["runs"], [])
        handler = self.handler("/actions/publishing/upload", {"csrf": self.state.csrf_token,
            "artifact": status["artifacts"][0]["id"]})
        handler.do_POST()
        self.assertEqual(handler._send.call_args.args[0], panel.HTTPStatus.UNPROCESSABLE_ENTITY)
        self.assertEqual(self.publisher.status()["runs"], [])

    def test_preparation_retry_keeps_the_resolved_archive_when_latest_changes(self):
        payload = archive_bytes("Fixture game")
        original = release(payload, tag="v1", asset="game-v1.zip")
        newer = release(payload, tag="v2", asset="game-v2.zip", asset_id=43)
        self.publisher.save_project("github", "", "butler", "owner/game:web", github_repository="example/game",
                                    github_asset="game-{tag}.zip")
        requests = []

        @contextmanager
        def response(path, accept, token, *, download=False, timeout=30):
            requests.append(path)
            if download:
                if requests.count(path) == 1:
                    raise OSError("Fixture download interruption")
                yield BytesIO(payload)
            else:
                metadata = newer if path.endswith("/latest") and requests.count(path) > 1 else original
                yield BytesIO(json.dumps(metadata).encode())

        with patch("lib.publishing_github._response", side_effect=response), \
                patch.object(self.state.publishing, "start_worker") as worker:
            post = self.handler("/actions/publishing/prepare", {"csrf": self.state.csrf_token,
                                "project": "github", "latest": "yes"})
            post.do_POST()
            work_preparations(self.publisher)
            failed, = self.publisher.status()["preparations"]
            self.assertEqual(failed["source"]["tag"], "v1")
            self.assertIn("Retry this archive selection", view.render_publishing(self.state, panel._PAGE_STYLE, view="builds"))
            self.assertEqual(self.publisher.status()["runs"], [])
            fields = {"csrf": self.state.csrf_token, "preparation": failed["id"]}
            with patch("lib.publishing_preparation.retry_preparation", side_effect=ValueError):
                retry = self.handler("/actions/publishing/prepare-retry", fields)
                retry.do_POST()
                status, body = retry._send.call_args.args[:2]
                self.assertEqual(status, panel.HTTPStatus.UNPROCESSABLE_ENTITY)
                self.assertIn("Could not retry the selected archive", body)
                self.assertIn("Retry this archive selection", body)
                self.assertIn(failed["id"], body)
            locations = []
            for _ in range(2):
                retry = self.handler("/actions/publishing/prepare-retry", fields)
                retry.do_POST()
                retry.send_response.assert_called_once_with(panel.HTTPStatus.SEE_OTHER)
                locations.append(retry.send_header.call_args_list[0].args[1])
            self.assertEqual(locations[0], locations[1])
            self.assertTrue(locations[0].startswith("/publishing?preparation="))
            worker.assert_called_with(queue="preparation")
            page = view.render_publishing(self.state, panel._PAGE_STYLE, workflow_only=True)
            self.assertIn(f'href="{locations[0].split("#")[0]}">View current preparation', page)
            self.assertNotIn("Retry this archive selection", page)
            work_preparations(self.publisher)

        snapshot = self.publisher.status()
        self.assertEqual([item["state"] for item in snapshot["preparations"]], ["prepared", "failed"])
        self.assertEqual(snapshot["artifacts"][0]["build_id"], "v1")
        self.assertEqual(snapshot["runs"], [])
        self.assertEqual([path.rsplit("/", 1)[-1] for path in requests], ["latest", "42", "v1", "42"])
        self.publisher.save_project("github", "", "butler", "owner/game:other", github_repository="example/game",
                                    github_asset="game-{tag}.zip")
        self.assertNotIn("Retry this archive selection", view.render_publishing(self.state, panel._PAGE_STYLE, view="builds"))
        retry = self.handler("/actions/publishing/prepare-retry", fields)
        retry.do_POST()
        self.assertEqual(retry._send.call_args.args[0], panel.HTTPStatus.UNPROCESSABLE_ENTITY)

    def test_shared_zip_notes_can_be_reviewed_after_repreparing_an_older_build(self):
        share = self.home / "build-share"
        share.mkdir()
        notes = "Exact notes from the builder\n"
        with ZipFile(share / "game.zip", "w") as archive:
            archive.writestr("index.html", "Web game")
            archive.writestr("patch-notes.txt", notes)
        complete_archive(str(share), "game.zip", "v1")
        self.publisher.save_project("shared", "", "butler", "owner/game:web", archive_root=str(share))
        artifact = self.publisher.prepare("shared")
        self.assertEqual(artifact["bundled_text"], {"patch-notes.txt": notes})
        with self.publisher.store.transaction() as db:
            artifact.pop("bundled_text")
            self.publisher.store.put(db, "artifacts", artifact)
        self.assertEqual(self.publisher.prepare("shared")["id"], artifact["id"])
        self.assertFalse((self.publisher.store.root / "archive-work/preparation").exists())
        handler = self.handler("/actions/publishing/artifact-draft", {"csrf": self.state.csrf_token,
            "artifact": artifact["id"], "path": "patch-notes.txt"})
        handler.do_POST()
        handler.send_response.assert_called_once_with(panel.HTTPStatus.SEE_OTHER)
        draft, = self.publisher.status()["drafts"]
        self.assertEqual(draft["body"], notes)
        with self.assertRaisesRegex(ValueError, "Human review is required"):
            self.publisher.upload(artifact["id"])
        self.approve(draft)
        self.assertEqual(self.publisher.upload(artifact["id"])["state"], "queued")

    def test_review_exact_hash_and_translation_text_is_escaped(self):
        en = self.publisher.draft("game", "en", "Update <one>", "Hello <script>alert(1)</script>")
        es = self.publisher.draft("game", "es", "Actualización", "¡Hola, mundo!", source=en["id"])
        page = view.render_publishing(self.state, panel._PAGE_STYLE, view="writing")
        self.assertIn("&lt;script&gt;", page)
        self.assertNotIn("<script>", page)
        self.assertIn("¡Hola, mundo!", page)
        for revision, expected in (("wrong", 422), (es["hash"], 303)):
            handler = self.handler("/actions/publishing/review", {"csrf": self.state.csrf_token, "draft": es["id"], "hash": revision, "decision": "approve"})
            handler.do_POST()
            response = handler._send if expected == 422 else handler.send_response
            self.assertEqual(response.call_args.args[0].value, expected)
        self.assertEqual(self.publisher.export(es["id"])["body"], "¡Hola, mundo!")
        with self.assertRaises(ValueError):
            self.publisher.export(en["id"])

    def test_rejected_translation_keeps_text_and_links_for_correction_without_approval(self):
        source = self.publisher.draft("game", "en", "Source", "Original")
        body = "¡Hola! </textarea><script>alert(1)</script>\n" + "Texto " * 1200
        fields = {"project": "game", "language": "es", "source": source["id"], "title": "Una <prueba>",
                  "body": body, "late_minutes": "30", "csrf": self.state.csrf_token}
        for stamp in ("2027-03-12T16:00:00", "0001-01-01T00:00:00+01:00"):
            with self.subTest(stamp=stamp):
                handler = self.handler("/actions/publishing/draft", {**fields, "publish_at": stamp})
                handler.do_POST()
                status, page = handler._send.call_args.args[:2]
                self.assertEqual(status, panel.HTTPStatus.UNPROCESSABLE_ENTITY)
                self.assertIn("Include a time zone", page)
                self.assertIn("open><summary>Import a draft or translation", page)
                self.assertIn(f'value="{source["id"]}" selected', page)
                self.assertIn('value="Una &lt;prueba&gt;"', page)
                self.assertIn('value="es"', page)
                self.assertIn('value="30"', page)
                self.assertIn(html.escape(body) + "</textarea>", page)
                self.assertNotIn("<script>alert", page)
                self.assertEqual(len(self.publisher.status()["drafts"]), 1)
        handler = self.handler("/actions/publishing/draft", {**fields, "publish_at": "2027-03-12T16:00:00Z"})
        handler.do_POST()
        handler.send_response.assert_called_once_with(panel.HTTPStatus.SEE_OTHER)
        saved = self.publisher.status()["drafts"][0]
        self.assertEqual(saved["body"], body)
        self.assertEqual(saved["state"], "needs-review")
        self.assertIsNone(saved["review"])

    def test_failed_writing_task_preserves_instructions_without_echoing_credentials(self):
        fields = {"csrf": self.state.csrf_token, "project": "game", "language": "es",
                  "instructions": "Translate this update. token=fixture-private-value"}
        handler = self.handler("/actions/publishing/writing-task", fields)
        handler.do_POST()
        status, body = handler._send.call_args.args[:2]
        self.assertEqual(status, panel.HTTPStatus.UNPROCESSABLE_ENTITY)
        self.assertIn("open><summary>Draft with an agent", body)
        self.assertIn("Translate this update.", body)
        self.assertIn("Possible credentials were redacted", body)
        self.assertNotIn("fixture-private-value", body)

    def test_spanish_draft_within_text_limit_survives_form_encoding(self):
        source = self.publisher.draft("game", "en", "Source", "Translate this revision")
        body = "¡sí! " * 8000
        self.assertLess(len(body.encode()), 64 * 1024)
        handler = self.handler("/actions/publishing/draft", {"csrf": self.state.csrf_token,
            "project": "game", "language": "es", "title": "Actualización", "body": body,
            "source": source["id"], "late_minutes": "60"})
        self.assertGreater(int(handler.headers["Content-Length"]), 128 * 1024)
        handler.do_POST()
        handler._send.assert_not_called()
        self.assertEqual(handler.send_response.call_args.args[0], panel.HTTPStatus.SEE_OTHER)
        translated = next(row for row in self.publisher.status()["drafts"] if row["language"] == "es")
        self.assertEqual(translated["body"], body)
        self.assertEqual(translated["state"], "needs-review")
        self.assertIsNone(translated["review"])
        oversized = self.handler("/actions/publishing/draft", {"csrf": self.state.csrf_token, "body": body * 2})
        self.assertGreater(int(oversized.headers["Content-Length"]), 256 * 1024)
        oversized.do_POST()
        self.assertEqual(oversized._send.call_args.args[0], panel.HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
        self.assertEqual(len(self.publisher.status()["drafts"]), 2)

    def test_csrf_duplicate_unknown_query_and_http_never_authenticate(self):
        valid = {"csrf": self.state.csrf_token, "provider": "butler"}
        for values, query, proto, expected in (({**valid, "csrf": "bad"}, "", "https", 403),
                ({**valid, "provider": ["butler", "steamcmd"]}, "", "https", 400),
                ({**valid, "approved": "true"}, "", "https", 400), (valid, "?key=secret", "https", 400),
                (valid, "", "http", 403)):
            with self.subTest(values=values):
                handler = self.handler("/actions/publishing/login" + query, values, proto)
                handler.do_POST()
                self.assertEqual(handler._send.call_args.args[0].value, expected)
        self.state.publishing_auth.begin.assert_not_called()

    def test_errors_never_echo_native_credentials(self):
        self.state.publishing_auth.begin.side_effect = RuntimeError("SECRET vendor response")
        handler = self.handler("/actions/publishing/login", {"csrf": self.state.csrf_token, "provider": "butler"})
        handler.do_POST()
        self.assertEqual(handler._send.call_args.args[0], panel.HTTPStatus.UNPROCESSABLE_ENTITY)
        self.assertNotIn("SECRET", handler._send.call_args.args[1])

    def test_failed_account_actions_open_only_the_relevant_form_without_echoing_secrets(self):
        providers = [{"provider": service, "installed": True, "local_session": "present-unverified"}
                     for service in ("steamcmd", "butler")]
        self.state.publishing_auth.save_butler_key = Mock(side_effect=ValueError("SECRET"))
        self.state.publishing_auth.respond = Mock(side_effect=ValueError("SECRET"))
        with patch.object(self.state.publishing, "_tools", return_value=providers):
            for action, fields, opened in (
                ("itch-key", {"api_key": "SECRET"}, ["Replace with an itch.io API key"]),
                ("steam-api", {"key": "SECRET"}, ["Steamworks API · Setup available"]),
                ("login-input", {"id": "missing", "challenge": "guard", "response": "SECRET"}, []),
                ("logout", {"provider": "steamcmd", "confirmation": "SECRET"}, ["Remove saved session"]),
            ):
                with self.subTest(action=action):
                    handler = self.handler("/actions/publishing/" + action, {"csrf": self.state.csrf_token, **fields})
                    handler.do_POST()
                    status, body = handler._send.call_args.args[:2]
                    self.assertEqual(status, panel.HTTPStatus.UNPROCESSABLE_ENTITY)
                    self.assertIn('role="alert" tabindex="-1" autofocus', body)
                    self.assertNotIn("SECRET", body)
                    self.assertEqual(re.findall(r'<details class="publishing-disclosure" open><summary>([^<]+)', body), opened)
                    if action == "logout":
                        self.assertIn("Steam sign-in and any saved Steamworks API key", body)
                        self.assertIn("GitHub release schedules continue", body)

    def test_steam_key_alone_can_be_removed_without_a_native_session(self):
        providers = [{"provider": service, "installed": True, "local_session": "absent"}
                     for service in ("steamcmd", "butler")]
        with patch.object(self.state.publishing, "_tools", return_value=providers):
            body = view.render_publishing(self.state, panel._PAGE_STYLE, view="accounts")
            self.assertNotIn("Remove saved session", body)
            with patch("lib.publishing_steam._api_key", return_value="fixture"):
                for body in (view.render_publishing(self.state, panel._PAGE_STYLE, view="accounts"),
                             view.render_publishing_account_status(self.state)):
                    self.assertEqual(body.count("Remove saved session"), 1)
                    self.assertIn("Steam sign-in and any saved Steamworks API key", body)

    def test_itch_key_is_checked_and_stored_as_a_private_butler_identity(self):
        self.state.publishing_auth = PublishingAuth(self.publisher)
        home = self.publisher.home
        saved = home / ".config/itch/butler_creds"
        launcher = home / ".local/bin/butler"
        launcher.parent.mkdir(parents=True)
        launcher.write_text("#!/bin/sh\nexit 1\n")
        launcher.chmod(0o700)
        path = "/actions/publishing/itch-key"
        key = "fixture-itch-api-key"
        params = {"csrf": self.state.csrf_token, "api_key": key}
        page = view.render_publishing(self.state, panel._PAGE_STYLE, view="accounts")
        self.assertIn('href="https://itch.io/user/settings/api-keys" target="_blank"', page)
        self.assertIn('name="api_key" type="password" value=""', page)

        def verify(command, **options):
            self.assertEqual(command, ["/fixture/butler", "--json", "login"])
            self.assertEqual(options["env"]["BUTLER_API_KEY"], key)
            self.assertNotIn(key, str(command))
            self.assertEqual(options["env"]["CI"], "1")
            return subprocess.CompletedProcess(command, returncode, output)

        with patch("lib.publishing_auth.executable", return_value="/fixture/butler"), \
                patch("lib.publishing_auth.run_captured", side_effect=verify) as launch:
            for fields, proto in (({**params, "csrf": "wrong"}, "https"), (params, "http")):
                handler = self.handler(path, fields, proto)
                handler.do_POST()
                self.assertEqual(handler._send.call_args.args[0], panel.HTTPStatus.FORBIDDEN)
            launch.assert_not_called()

            for accepted, returncode, output in ((True, 0, '{"time":0,"type":"result","value":{"status":"success"}}\n'),
                                                 (False, 1, key), (False, 0, '{"type":"log","message":"no receipt"}\n')):
                with self.subTest(returncode=returncode, output=output):
                    handler = self.handler(path, params)
                    handler.do_POST()
                    if accepted:
                        self.assertEqual(handler.send_response.call_args.args[0], panel.HTTPStatus.SEE_OTHER)
                        handler.send_header.assert_any_call("Location", "/publishing?view=accounts")
                        self.assertEqual(saved.read_text(), key)
                        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
                        saved.write_text("previous-identified-session")
                    else:
                        status, response = handler._send.call_args.args[:2]
                        self.assertEqual(status, panel.HTTPStatus.UNPROCESSABLE_ENTITY)
                        self.assertIn("Could not verify and save the itch.io key", response)
                        self.assertNotIn(key, response)
                        self.assertEqual(saved.read_text(), "previous-identified-session")
                    self.assertEqual(list(saved.parent.iterdir()), [saved])
        snapshot = self.publisher.status()
        self.assertEqual(snapshot["accounts"][0]["state"], "present-unverified")
        self.assertNotIn(key, str(snapshot))
        self.state.publishing_auth.logout("butler")
        self.assertFalse(saved.exists())

    def test_butler_browser_authorization_keeps_the_panel_open_for_the_callback(self):
        self.state.publishing_auth.views = Mock(return_value=[{"provider": "butler", "state": "running",
            "id": "fixture-session", "message": "Authorize Butler.", "challenge": "redirect",
            "link": "https://itch.io/user/oauth?client_id=butler"}])
        page = view.render_publishing(self.state, panel._PAGE_STYLE, view="accounts")
        self.assertIn('href="https://itch.io/user/oauth?client_id=butler" target="_blank" rel="noopener noreferrer"', page)
        self.assertIn("Copy the full address", page)
        self.assertIn('name="response" type="password" value=""', page)
        self.assertIn("Finish itch.io sign-in", page)
        self.assertNotIn('name="api_key"', page)

    def test_corrupt_database_renders_recovery_guidance_for_get_and_post(self):
        path = self.publisher.store.root / "state.sqlite3"
        original = b"SECRET corrupted publishing state"
        path.write_bytes(original)
        handler = self.handler("/publishing")
        handler.do_GET()
        self.assertEqual(handler._send.call_args.args[0], panel.HTTPStatus.OK)
        self.assertIn("Publishing state is unavailable", handler._send.call_args.args[1])
        self.assertNotIn("SECRET", handler._send.call_args.args[1])
        handler = self.handler("/actions/publishing/prepare", {"csrf": self.state.csrf_token, "project": "game"})
        handler.do_POST()
        self.assertEqual(handler._send.call_args.args[0], panel.HTTPStatus.UNPROCESSABLE_ENTITY)
        self.assertNotIn("SECRET", handler._send.call_args.args[1])
        self.assertEqual(path.read_bytes(), original)

    def test_history_limit_keeps_pending_runs_project_and_translation_source(self):
        en = self.publisher.draft("game", "en", "Published source", "Exact original source text")
        self.approve(en)
        self.publisher.export(en["id"], dispatch=True)
        self.publisher.confirm_post_from_panel(en["id"], "https://owner.itch.io/game/devlog/1", "operator")
        artifact = self.publisher.prepare("game")
        run = self.publisher.upload(artifact["id"])
        with self.publisher.store.transaction() as db:
            run["state"] = "unknown"
            self.publisher.store.put(db, "runs", run)
            en = self.publisher.store.get(db, "drafts", en["id"])
            for index in range(210):
                self.publisher.store.put(db, "projects", {**self.project, "id": f"new-project-{index}"})
                self.publisher.store.put(db, "drafts", {**en, "id": f"archived-draft-{index}"})
                self.publisher.store.put(db, "runs", {**run, "id": f"finished-run-{index}", "state": "uploaded"})
        es = self.publisher.draft("game", "es", "Traducción", "Texto traducido", source=en["id"])
        handoff = self.publisher.draft("game", "en", "Pending editor", "Review this post")
        self.approve(handoff)
        self.publisher.export(handoff["id"], dispatch=True)
        snapshot = self.publisher.status()
        self.assertEqual(snapshot["runs"][0]["id"], run["id"])
        self.assertIn("game", {project["id"] for project in snapshot["projects"]})
        self.assertIn(en["id"], {draft["id"] for draft in snapshot["drafts"]})
        handler = self.handler("/publishing?view=writing")
        handler.do_GET()
        self.assertEqual(handler._send.call_args.args[0], panel.HTTPStatus.OK)
        page = handler._send.call_args.args[1]
        history = view.render_publishing(self.state, panel._PAGE_STYLE, run_id=run["id"])
        self.assertIn(run["id"], history)
        self.assertIn("Exact original source text", page)
        self.assertIn(es["id"], page)
        self.assertIn("Record published post", page)

    def test_insecure_page_has_no_secret_input_or_mutation_forms(self):
        self.state.manifest["panel_url"] = "http://vm.example.test/"
        self.state.publishing_auth.views = Mock(return_value=[{"provider": "butler", "state": "running",
            "id": "fixture-session", "message": "Begin provider sign-in.", "challenge": "redirect",
            "link": "https://itch.io/fixture"}])
        page = view.render_publishing(self.state, panel._PAGE_STYLE, view="accounts")
        self.assertNotIn('type="password"', page)
        self.assertNotIn('method="post"', page)
        self.assertNotIn("https://itch.io/fixture", page)
        self.assertIn('Read-only access', page)

    def test_butler_only_page_omits_steam_and_agent_interfaces(self):
        with patch.object(self.state, "features", return_value=PanelFeatures(tools=frozenset({"butler"}))):
            page = view.render_publishing(self.state, panel._PAGE_STYLE, view="new-destination")
            for text in ('name="depot"', 'name="key"', 'id="releases"', 'href="#releases"',
                         '/actions/publishing/writing-task', 'Add Steam destination'):
                self.assertNotIn(text, page)
            self.assertIn('Add from itch.io', page)
            for action in ("steam-api", "writing-task"):
                handler = self.handler("/actions/publishing/" + action, {"csrf": self.state.csrf_token})
                handler.do_POST()
                self.assertEqual(handler._send.call_args.args[0], panel.HTTPStatus.NOT_FOUND)

    def test_schedule_failure_returns_to_the_destination_with_the_source_selected(self):
        self.publisher.save_project("mixed", str(self.repo), "butler", "owner/game:test",
                                    github_repository="owner/game", github_asset="game-{tag}.zip")
        handler = self.handler("/actions/publishing/schedule", {"csrf": self.state.csrf_token, "project": "mixed",
                                                                "interval": "4", "source": "completed"})
        handler.do_POST()
        status, body = handler._send.call_args.args[:2]
        self.assertEqual(status, panel.HTTPStatus.UNPROCESSABLE_ENTITY)
        self.assertIn("Could not save the schedule", body)
        self.assertIn('open><summary>Schedule build preparation', body)
        self.assertIn('value="completed" selected', body)
        self.assertIn('min="5" max="43200"', body)
        self.assertEqual(self.publisher.status()["jobs"], [])

    def test_schedule_controls_edit_remove_and_reject_invalid_intervals(self):
        job = self.publisher.schedule("game", 60)
        self.publisher.tick()
        self.assertEqual(self.publisher.status()["runs"], [])
        page = view.render_publishing(self.state, panel._PAGE_STYLE, view="jobs")
        self.assertIn('id="job-' + job["id"] + '"', page)
        self.assertIn("Save interval", page)
        self.assertNotIn("Schedule build preparation", page)
        for interval, status in (("4", 422), ("not-a-number", 422), ("30", 303)):
            handler = self.handler("/actions/publishing/job-edit", {"csrf": self.state.csrf_token, "job": job["id"], "interval": interval})
            handler.do_POST()
            response = handler._send if status == 422 else handler.send_response
            self.assertEqual(response.call_args.args[0].value, status)
        self.assertEqual(self.publisher.status()["runs"], [])
        handler = self.handler("/actions/publishing/job", {"csrf": self.state.csrf_token, "job": job["id"], "action": "remove"})
        handler.do_POST()
        self.assertEqual(handler.send_response.call_args.args[0].value, 303)
        page = view.render_publishing(self.state, panel._PAGE_STYLE, view="destination", destination_id="game")
        self.assertIn("Schedule build preparation", page)
        self.assertNotIn("Save interval", page)
        self.assertIn("Schedule removed. Prior upload history is retained",
                      view.render_publishing(self.state, panel._PAGE_STYLE, view="jobs"))

    def test_removed_history_cannot_hide_an_active_schedule(self):
        job = self.publisher.schedule("game", 60)
        with self.publisher.store.transaction() as db:
            for index in range(210):
                self.publisher.store.put(db, "jobs", {**job, "id": f"removed-{index}", "state": "removed"})
        snapshot = self.publisher.status()
        self.assertEqual(len(snapshot["jobs"]), 200)
        self.assertEqual(snapshot["jobs"][0]["id"], job["id"])
        page = view.render_publishing(self.state, panel._PAGE_STYLE, view="jobs")
        self.assertIn('id="job-' + job["id"] + '"', page)
        self.assertIn("Save interval", page)
        self.assertNotIn("Schedule build preparation", page)

    def test_panel_publish_requires_confirmation_and_retains_version_after_cleanup(self):
        artifact = self.publisher.prepare("game")
        params = {"csrf": self.state.csrf_token, "artifact": artifact["id"]}
        with patch.object(self.state.publishing, "start_worker") as start:
            handler = self.handler("/actions/publishing/upload", params)
            handler.do_POST()
            self.assertEqual(handler._send.call_args.args[0].value, 422)
            self.assertEqual(self.publisher.status()["runs"], [])
            start.assert_not_called()
            handler = self.handler("/actions/publishing/upload", {**params, "confirmation": "yes"})
            handler.headers.replace_header("X-Basaltwater-User", "another-user")
            handler.do_POST()
            self.assertEqual(handler._send.call_args.args[0], panel.HTTPStatus.FORBIDDEN)
            self.assertEqual(self.publisher.status()["runs"], [])
            start.assert_not_called()
            handler = self.handler("/actions/publishing/upload", {**params, "confirmation": "yes"})
            handler.do_POST()
            self.assertEqual(handler.send_response.call_args.args[0].value, 303)
            start.assert_called_once_with()
        run = self.publisher.status()["runs"][0]
        handler.send_header.assert_any_call("Location", f'/publishing?run={run["id"]}#run-{run["id"]}')
        self.assertEqual(run["approved_by"], "operator")
        self.publisher.cancel(run["id"])
        self.publisher.remove_artifact(artifact["id"])
        page = view.render_publishing(self.state, panel._PAGE_STYLE, view="history")
        self.assertIn("<strong>internal-1</strong><span>game · owner/game:linux</span>", page)
        self.assertIn('class="publishing-status neutral">Cancelled</span>', page)

    def test_upload_opens_the_exact_existing_run_outside_the_history_limit(self):
        artifact = self.publisher.prepare("game")
        run = self.publisher.upload(artifact["id"], principal="operator")
        with self.publisher.store.transaction() as db:
            self.publisher.store.put(db, "runs", {**run, "state": "uploaded", "receipt": "42"})
            for index in range(200):
                self.publisher.store.put(db, "runs", {**run, "id": f"newer-{index}", "state": "cancelled",
                                                       "created": run["created"] + index + 1})
        self.assertNotIn(run["id"], [item["id"] for item in self.publisher.status()["runs"]])
        handler = self.handler("/actions/publishing/upload", {"csrf": self.state.csrf_token,
            "artifact": artifact["id"], "confirmation": "yes"})
        with patch.object(self.state.publishing, "start_worker") as start:
            handler.do_POST()
        start.assert_not_called()
        page, fragment = (f"{path}?run={run['id']}" for path in ("/publishing", view.WORKFLOW_STATUS_PATH))
        handler.send_header.assert_any_call("Location", page + "#run-" + run["id"])
        for path in (page, fragment):
            with self.subTest(path=path):
                handler = self.handler(path)
                handler.do_GET()
                status, content = handler._send.call_args.args[:2]
                self.assertEqual(status, panel.HTTPStatus.OK)
                self.assertIn(f'id="run-{run["id"]}"', content)
                self.assertIn(f'data-publishing-workflow="{fragment}"', content)
        self.assertEqual(len(self.publisher.status()["runs"]), 200)

    def test_reconciliation_waits_for_the_provider_lease_on_older_unknown_runs(self):
        artifact = self.publisher.prepare("game")
        run = self.publisher.upload(artifact["id"], principal="operator")
        with self.publisher.store.transaction() as db:
            self.publisher.store.put(db, "runs", {**run, "state": "unknown"})
        values = {"csrf": self.state.csrf_token, "run": run["id"], "outcome": "not-submitted", "receipt": "Dashboard checked"}
        with file_lock(self.publisher.store.root / "butler.lock"):
            busy = self.handler("/actions/publishing/reconcile", values)
            busy.do_POST()
            self.assertEqual(busy._send.call_args.args[0], panel.HTTPStatus.CONFLICT)
            self.assertIn("Check the storefront again", busy._send.call_args.args[1])
            self.assertEqual(self.publisher.upload(artifact["id"])["id"], run["id"])
        ready = self.handler("/actions/publishing/reconcile", values)
        ready.do_POST()
        ready.send_header.assert_any_call("Location", f'/publishing?run={run["id"]}#run-{run["id"]}')
        self.assertNotEqual(self.publisher.upload(artifact["id"])["id"], run["id"])

    def test_destination_forms_only_require_fields_for_the_selected_storefront(self):
        forms = []
        for provider in ("butler", "steamcmd"):
            page = view.render_publishing(self.state, panel._PAGE_STYLE, view="new-destination", storefront=provider)
            form, = re.findall(r'<form [^>]+action="/actions/publishing/project">(.*?)</form>', page, re.DOTALL)
            self.assertIn('name="create" value="yes"', form)
            forms.append(form)
        itch, steam = forms
        self.assertIn('name="provider" value="butler"', itch)
        self.assertIn('name="hidden"', itch)
        self.assertNotIn('name="depot"', itch)
        self.assertIn('name="provider" value="steamcmd"', steam)
        self.assertIn('name="depot" type="text" value="" required', steam)
        self.assertNotIn('name="hidden"', steam)

    def test_github_destination_and_import_are_available_entirely_from_panel(self):
        csrf = self.state.csrf_token
        handler = self.handler("/actions/publishing/project", {"csrf": csrf, "id": "web", "provider": "butler",
            "target": "owner/game:web", "record": "build.json", "github_repository": "example/game", "github_private": "yes"})
        handler.do_POST()
        self.assertEqual(handler.send_response.call_args.args[0].value, 303)
        handler.send_header.assert_any_call("Location", "/publishing?view=destination-settings&destination=web#destination-settings-web")
        with patch.object(self.state.publishing, "start_worker") as start:
            handler = self.handler("/actions/publishing/prepare", {"csrf": csrf, "project": "web", "tag": "v1.2.3", "asset": "web.zip"})
            handler.do_POST()
            self.assertEqual(handler.send_response.call_args.args[0].value, 303)
            start.assert_called_once_with(queue="preparation")
        page = view.render_publishing(self.state, panel._PAGE_STYLE, view="builds")
        self.assertIn("example/game / v1.2.3 / web.zip", page)
        destination = view.render_publishing(self.state, panel._PAGE_STYLE, view="destination", destination_id="web")
        self.assertIn('href="https://github.com/example/game/releases"', destination)
        self.assertEqual(self.publisher.status()["runs"], [])

    def test_release_browser_checks_proxy_and_queues_a_pinned_steam_archive(self):
        self.publisher.save_project("steam", "", "steamcmd", "123", depot="124", username="publisher",
                                    github_repository="example/game", github_asset="windows-{tag}.zip", github_private=True)
        csrf = self.state.csrf_token
        values = {"csrf": csrf, "project": "steam"}
        path = "/actions/publishing/browse-releases"
        payload = archive_bytes("Fixture build")
        metadata = release(payload, tag="v2", asset="windows-v2.zip")
        with patch("lib.publishing_github._github_token", return_value="fixture-token"), \
                patch("lib.publishing_github._metadata", return_value=[metadata, release(payload, tag="draft", draft=True)]) as fetch:
            denied = self.handler(path, values, proto="http")
            denied.do_POST()
            self.assertEqual(denied._send.call_args.args[0], panel.HTTPStatus.FORBIDDEN)
            fetch.assert_not_called()
            handler = self.handler(path, values)
            handler.do_POST()
            self.assertEqual(handler._send.call_args.args[0], panel.HTTPStatus.OK)
            page = handler._send.call_args.args[1]
            fetch.assert_called_once_with("/repos/example/game/releases?per_page=15", "fixture-token", timeout=7)
        self.assertIn("windows-v2.zip", page)
        self.assertIn("Matches destination", page)
        self.assertNotIn("fixture-token", page)
        self.assertNotIn("/releases/tag/draft", page)
        revision = re.search(r'name="revision" value="([a-f0-9]+)"', page).group(1)
        choice = html.unescape(re.search(r'<option value="([a-f0-9]+\|[^"]+)"', page).group(1))
        submit = {**values, "tag": "v2", "archive": choice, "revision": revision}
        with patch.object(self.state.publishing, "start_worker") as start:
            handler = self.handler("/actions/publishing/prepare", submit)
            handler.do_POST()
            start.assert_called_once_with(queue="preparation")
        status = self.publisher.status()
        request = status["preparations"][0]
        self.assertEqual(request["source"]["archive_pin"], choice.partition("|")[0])
        handler.send_header.assert_any_call("Location", f'/publishing?preparation={request["id"]}')
        self.assertIn(f'id="preparation-{request["id"]}"', view.render_publishing(self.state, panel._PAGE_STYLE, preparation_id=request["id"]))
        self.assertEqual(status["runs"], [])
        submit["remember"] = "exact"
        with patch.object(self.state.publishing, "start_worker") as start:
            handler = self.handler("/actions/publishing/prepare", submit)
            handler.do_POST()
            start.assert_not_called()
        self.assertEqual(handler._send.call_args.args[0], panel.HTTPStatus.UNPROCESSABLE_ENTITY)
        self.assertEqual(self.publisher.status()["projects"][0]["github_asset"], "windows-{tag}.zip")
        self.publisher.save_project("steam", "", "steamcmd", "555", depot="556", username="publisher", github_repository="example/game")
        handler = self.handler("/actions/publishing/prepare", submit)
        handler.do_POST()
        self.assertEqual(handler._send.call_args.args[0], panel.HTTPStatus.UNPROCESSABLE_ENTITY)

    def test_exact_release_lookup_offers_all_depot_archives_and_preserves_the_tag_on_error(self):
        self.publisher.save_project("steam", "", "steamcmd", "123", depot="124", username="publisher",
                                    extra_depots="125", github_repository="example/game")
        values = {"csrf": self.state.csrf_token, "project": "steam"}
        path = "/actions/publishing/browse-releases"
        payload = archive_bytes("Fixture build")
        assets = [f"extra-{index:02d}.zip" for index in range(20)] + ["windows.zip", "linux.tar.gz"]
        metadata = release(payload, tag="v1.0-rc1", prerelease=True)
        metadata["assets"] = [release(payload, asset=name, asset_id=index)["assets"][0] for index, name in enumerate(assets, 1)]

        with patch("lib.publishing_github._metadata", return_value=[metadata]):
            handler = self.handler(path, values)
            handler.do_POST()
        recent = handler._send.call_args.args[1]
        self.assertIn("Show all archives for v1.0-rc1", recent)
        self.assertNotIn("windows.zip", recent)

        lookup = {**values, "tag": "v1.0-rc1"}
        with patch("lib.publishing_github._metadata", return_value=metadata) as fetch:
            denied = self.handler(path, lookup, proto="http")
            denied.do_POST()
            self.assertEqual(denied._send.call_args.args[0], panel.HTTPStatus.FORBIDDEN)
            fetch.assert_not_called()
            handler = self.handler(path, lookup)
            handler.do_POST()
            fetch.assert_called_once_with("/repos/example/game/releases/tags/v1.0-rc1", token="", timeout=7)
        self.assertEqual(handler._send.call_args.args[0], panel.HTTPStatus.OK)
        exact = handler._send.call_args.args[1]
        self.assertIn(">Prerelease<", exact)
        self.assertIn("Show recent releases", exact)
        revision = re.search(r'name="revision" value="([a-f0-9]+)"', exact).group(1)
        selection = {f"depot_{depot}": re.search(r'value="([a-f0-9]+\|' + re.escape(name) + ')"', exact).group(1)
                     for depot, name in (("124", "windows.zip"), ("125", "linux.tar.gz"))}
        with patch.object(self.state.publishing, "start_worker") as worker:
            handler = self.handler("/actions/publishing/prepare-depots", {**lookup, **selection, "revision": revision})
            handler.do_POST()
        worker.assert_called_once_with(queue="preparation")
        handler.send_response.assert_called_once_with(panel.HTTPStatus.SEE_OTHER)
        snapshot = self.publisher.status()
        source = snapshot["preparations"][0]["source"]
        self.assertEqual({depot: archive["asset"] for depot, archive in source["depots"].items()},
                         {"124": "windows.zip", "125": "linux.tar.gz"})
        self.assertEqual(snapshot["runs"], [])

        with patch("lib.publishing_github._metadata", return_value={**metadata, "draft": True}):
            handler = self.handler(path, lookup)
            handler.do_POST()
        draft = handler._send.call_args.args[1]
        self.assertIn('name="tag" type="text" value="v1.0-rc1"', draft)
        self.assertRegex(draft, r'role="alert">[^<]*published')
        self.assertNotIn('action="/actions/publishing/prepare-depots', draft)

    def test_steam_catalog_populates_destination_form_without_saving_a_project(self):
        set_api_key_from_panel(self.publisher, "a" * 32)
        path = "/actions/publishing/steam-catalog"
        values = {"csrf": self.state.csrf_token}
        response = {"applist": {"apps": {"app": [{"appid": 650, "app_name": "Fixture & Friends", "app_type": "game"}]}}}
        with patch("lib.publishing_steam.http.client.HTTPSConnection") as connect:
            self.handler(path, values, proto="http").do_POST()
            connect.assert_not_called()
            connection = connect.return_value
            connection.getresponse.return_value = Mock(status=200, read=Mock(return_value=json.dumps(response).encode()))
            handler = self.handler(path, values)
            handler.do_POST()
            connect.assert_called_once_with("partner.steam-api.com", timeout=10)
            connection.request.assert_called_once_with("GET", "/ISteamApps/GetPartnerAppListForWebAPIKey/v2/",
                                                       headers={"x-webapi-key": "a" * 32, "Cache-Control": "no-cache"})
        self.assertEqual(handler._send.call_args.args[0], panel.HTTPStatus.OK)
        page = handler._send.call_args.args[1]
        self.assertIn('<option value="650">Fixture &amp; Friends · 650</option>', page)
        self.assertNotIn("a" * 32, page)
        duplicate = self.handler("/actions/publishing/project", values | {
            "id": "game", "provider": "steamcmd", "target": "650", "depot": "651", "username": "publisher",
            "record": ".basaltwater/publishing-complete.json", "create": "yes"})
        duplicate.do_POST()
        self.assertEqual(duplicate._send.call_args.args[0], panel.HTTPStatus.UNPROCESSABLE_ENTITY)
        self.assertEqual([project["id"] for project in self.publisher.status()["projects"]], ["game"])

    def test_failed_destination_creation_keeps_create_only_and_does_not_edit_a_duplicate(self):
        path = "/actions/publishing/project"
        fields = {"csrf": self.state.csrf_token, "create": "yes", "id": "game", "provider": "steamcmd",
                  "title": "A & B", "target": "650", "depot": "651", "extra_depots": "652", "username": "publisher",
                  "record": "build.json", "github_repository": "studio/example", "github_prerelease": "yes",
                  "github_depot_assets": "651=windows.zip\n652=linux.zip"}
        before = self.publisher.status()["projects"]
        handler = self.handler(path, fields)
        handler.do_POST()
        response, page, _ = handler._send.call_args.args
        self.assertEqual(response, panel.HTTPStatus.UNPROCESSABLE_ENTITY)
        self.assertIn("already in use", page)
        self.assertIn("Add Steam destination", page)
        self.assertIn('name="create" value="yes"', page)
        self.assertIn('name="id" type="text" value="game"', page)
        self.assertIn('value="A &amp; B"', page)
        self.assertIn('value="650"', page)
        self.assertIn('value="652"', page)
        self.assertIn(fields["github_depot_assets"], page)
        self.assertRegex(page, r'name="github_prerelease"[^>]+ checked')
        self.assertNotIn("Save changes", page)
        self.assertEqual(self.publisher.status()["projects"], before)
        retry = self.handler(path, {**fields, "id": "demo"})
        retry.do_POST()
        self.assertEqual(retry.send_response.call_args.args[0], panel.HTTPStatus.SEE_OTHER)
        self.assertEqual(len(self.publisher.status()["projects"]), len(before) + 1)
        self.assertFalse(self.publisher.status()["runs"])

    def test_destination_validation_preserves_unsaved_fields_and_discards_credentials(self):
        path = "/actions/publishing/project"
        fields = {"csrf": self.state.csrf_token, "create": "yes", "id": "web", "provider": "butler",
                  "target": "studio/example:web", "hidden": "yes", "record": "build.json",
                  "github_repository": "https://user:SECRET@github.com/studio/example",
                  "gogs_repository": "https://example.test/game/web?token=SECRET", "github_asset": "game-{tag}.zip"}
        before = self.publisher.status()["projects"]
        handler = self.handler(path, fields)
        handler.do_POST()
        response, page, _ = handler._send.call_args.args
        self.assertEqual(response, panel.HTTPStatus.UNPROCESSABLE_ENTITY)
        self.assertNotIn("Destination unavailable", page)
        self.assertIn("Use a GitHub repository URL", page)
        self.assertNotIn("SECRET", page)
        self.assertIn('value="game-{tag}.zip"', page)
        self.assertRegex(page, r'name="hidden"[^>]+ checked')
        self.assertEqual(self.publisher.status()["projects"], before)

        self.publisher.save_project("web", "", "butler", fields["target"], github_repository="studio/example", hidden=True)
        edit = self.handler(path, {"csrf": self.state.csrf_token, "id": "web", "provider": "butler",
                                  "target": "studio/example:bad channel", "title": "Revised", "record": "build.json",
                                  "github_repository": "studio/demo"})
        edit.do_POST()
        response, page, _ = edit._send.call_args.args
        self.assertEqual(response, panel.HTTPStatus.UNPROCESSABLE_ENTITY)
        self.assertIn("Save changes", page)
        self.assertIn('name="id" value="web"', page)
        self.assertIn('value="Revised"', page)
        self.assertIn('value="studio/demo"', page)
        self.assertNotRegex(page, r'name="hidden"[^>]+ checked')
        self.assertNotIn('name="create"', page)
        self.assertTrue(next(p for p in self.publisher.status()["projects"] if p["id"] == "web")["hidden"])

    def test_itch_channel_overview_and_preview_are_read_only(self):
        manager = self.state.publishing
        identity = credential_paths("butler", self.home)
        identity.write_text("fixture-key")
        identity.chmod(0o600)
        artifact = self.publisher.prepare("game")
        csrf = self.state.csrf_token
        overview = {"target": "owner/game", "channels": [
            {"name": "private-playtest", "head": {"id": 42, "state": "completed", "userVersion": "1.0"},
             "pending": {"id": 43, "state": "processing", "userVersion": "1.1"}}]}
        comparison = {"channel": "linux", "hasParent": True, "parentBuildId": 42,
                      "comparison": {"new": 1, "modified": 2, "deleted": 3, "same": 4},
                      "topChangedFiles": {"deleted": [{"path": "old <name>.bin"}]}}
        def native_preview(command, *, on_output, **options):
            on_output(json.dumps({"type": "log", "message": "result"}))
            on_output(json.dumps({"type": "result", "value": comparison}))
            return 0

        with patch("lib.publishing_itch.executable", return_value="/fixture/butler"), \
                patch("lib.publishing_itch.run_captured", return_value=subprocess.CompletedProcess(
                    [], 0, json.dumps({"type": "result", "value": overview}))), \
                patch("lib.publishing_itch.run_streamed", side_effect=native_preview) as native, \
                patch.object(manager, "start_worker"):
            handler = self.handler("/actions/publishing/itch-channels", {"csrf": csrf, "project": "game"})
            handler.do_POST()
            page = handler._send.call_args.args[1]
            self.assertIn("private-playtest", page)
            self.assertIn("1.0 · BuildID 42 · completed", page)
            self.assertIn("1.1 · BuildID 43 · processing", page)
            handler = self.handler("/actions/publishing/itch-preview", {"csrf": csrf, "artifact": artifact["id"]})
            handler.do_POST()
            handler.send_header.assert_any_call("Location", f'/publishing?build={artifact["id"]}#build-{artifact["id"]}')
            self.assertIn("file comparison in progress", view.render_publishing(self.state, panel._PAGE_STYLE, artifact_id=artifact["id"]))
            with file_lock(self.publisher.store.root / "butler.lock"):
                work_preparations(manager)
            native.assert_not_called()
            self.assertEqual(self.publisher.status()["artifacts"][0]["itch_preview"]["state"], "queued")
            work_preparations(manager)
        command = native.call_args.args[0]
        self.assertEqual(len(native.call_args.kwargs["pass_fds"]), 1)
        self.assertIn("push-preview", command)
        self.assertNotIn("push", command)
        page = view.render_publishing(self.state, panel._PAGE_STYLE, artifact_id=artifact["id"])
        self.assertIn("Compared with channel BuildID <code>42</code>", page)
        self.assertIn("old &lt;name&gt;.bin", page)
        self.assertEqual(self.publisher.status()["runs"], [])

    def test_steam_preview_requires_panel_auth_and_rejects_upload_receipts(self):
        manager = self.state.publishing
        self.publisher.save_project("steam", str(self.repo), "steamcmd", "123", depot="124", username="publisher")
        artifact = self.publisher.prepare("steam")
        artifact_id = artifact["id"]
        action = "/actions/publishing/steam-preview"
        values = {"csrf": self.state.csrf_token, "artifact": artifact_id}
        handler = self.handler(action, values)
        handler.headers.replace_header("X-Basaltwater-User", "other")
        handler.do_POST()
        self.assertEqual(handler._send.call_args.args[0], panel.HTTPStatus.FORBIDDEN)
        self.assertNotIn("steam_preview", self.publisher.status()["artifacts"][0])

        def preview(command, *, on_output, pass_fds, **options):
            self.assertEqual(command[:4], ["/fixture/steamcmd", "+login", "publisher", "+run_app_build"])
            self.assertEqual(command[-1], "+quit")
            self.assertEqual(len(pass_fds), 1)
            script = Path(command[4])
            vdf = script.read_text()
            self.assertIn('"Preview" "1"', vdf)
            self.assertNotIn("SetLive", vdf)
            self.assertIn(artifact["snapshot"], vdf)
            self.assertIn('"DepotID" "124"', (script.parent / "depot.vdf").read_text())
            for line in lines:
                on_output(line)
            (script.parent / "output/app_build_123.log").write_text(log)
            return 0

        timestamped = "[2026-01-02 03:04:05]: Successfully finished AppID 123 build preview."
        for lines, log, outcome in (
                ([timestamped], "", "passed"),
                ([], timestamped, "passed"),
                (["Successfully finished AppID 321 build preview."], "", "failed"),
                (["Could not read /content/Successfully finished AppID 123 build preview.txt"], "", "failed"),
                (["Successfully finished AppID 123 build preview.",
                  "Successfully finished AppID 123 build (BuildID 456)."], "", "failed"),
                ([timestamped], "[2026-01-02 03:04:05]: Successfully finished AppID 123 build (BuildID 456).", "failed")):
            with self.subTest(lines=lines, log=log), patch.object(manager, "start_worker") as start, \
                    patch("lib.publishing_steam_preview.executable", return_value="/fixture/steamcmd"), \
                    patch("lib.publishing_steam_preview.run_streamed", side_effect=preview):
                handler = self.handler(action, values)
                handler.do_POST()
                handler.send_header.assert_any_call("Location", f"/publishing?build={artifact_id}#build-{artifact_id}")
                start.assert_called_once_with(queue="preparation")
                self.assertIn("SteamPipe preview in progress", view.render_publishing(self.state, panel._PAGE_STYLE, artifact_id=artifact_id))
                with self.assertRaisesRegex(ValueError, "Wait for the SteamPipe preview"):
                    self.publisher.remove_artifact(artifact_id)
                work_preparations(manager)
                self.assertIn("SteamPipe preview " + outcome, view.render_publishing(self.state, panel._PAGE_STYLE, artifact_id=artifact_id))
                self.assertFalse((self.publisher.store.root / "archive-work/steam-preview").exists())
                self.assertEqual(self.publisher.status()["runs"], [])

        lock = self.publisher.store.root / "steamcmd.lock"
        lock.chmod(0o644)
        with patch.object(manager, "start_worker"), patch("lib.publishing_steam_preview.run_streamed") as native:
            self.handler(action, values).do_POST()
            work_preparations(manager)
            native.assert_not_called()
        self.assertIn("SteamPipe preview failed", view.render_publishing(self.state, panel._PAGE_STYLE, artifact_id=artifact_id))

    def test_workflow_filter_can_change_through_panel_without_changing_review_revision(self):
        project = self.publisher.save_project("ci", "", "butler", "owner/game:linux",
                                              github_repository="example/game", github_asset="game.zip")
        original = project_revision(project)
        fields = {"csrf": self.state.csrf_token, "id": "ci", "provider": "butler", "target": "owner/game:linux",
                  "record": project["record"], "github_repository": "example/game", "github_asset": "game.zip"}
        for selection in ("release.yml", ""):
            handler = self.handler("/actions/publishing/project", fields | {"github_workflow": selection})
            handler.do_POST()
            self.assertEqual(handler.send_response.call_args.args[0].value, 303)
            with self.publisher.store.transaction() as db:
                saved = self.publisher.store.get(db, "projects", "ci")
            self.assertEqual(project_build_sources(saved)[0].workflow, selection)
            self.assertEqual(project_revision(saved), original)

    def test_saved_github_asset_enables_one_click_preparation(self):
        csrf = self.state.csrf_token
        handler = self.handler("/actions/publishing/project", {"csrf": csrf, "id": "web", "provider": "butler",
            "target": "owner/game:web", "record": "build.json", "github_repository": "example/game", "github_asset": "web.zip"})
        handler.do_POST()
        self.assertEqual(handler.send_response.call_args.args[0], panel.HTTPStatus.SEE_OTHER)
        page = view.render_publishing(self.state, panel._PAGE_STYLE, destination_id="web", view="destination")
        for label in ('name="latest" value="yes"', "Import latest GitHub release", "Choose GitHub release"):
            self.assertIn(label, page)
        with patch.object(self.state.publishing, "start_worker") as start:
            handler = self.handler("/actions/publishing/prepare", {"csrf": csrf, "project": "web", "latest": "yes"})
            handler.do_POST()
            self.assertEqual(handler.send_response.call_args.args[0], panel.HTTPStatus.SEE_OTHER)
            start.assert_called_once_with(queue="preparation")
        page = view.render_publishing(self.state, panel._PAGE_STYLE, view="builds")
        self.assertIn("example/game / Latest release / web.zip", page)
        self.assertEqual(self.publisher.status()["runs"], [])

    def test_itch_release_picker_remembers_a_pattern_and_prepares_the_next_release(self):
        self.enterContext(patch.object(self.state.publishing, "start_worker"))
        project = self.publisher.save_project("web", "", "butler", "owner/game:web", github_repository="example/game")
        first, second = archive_bytes("First build"), archive_bytes("Second build")
        metadata = release(first, tag="v1.2.0", asset="game-1.2.0-web.zip")
        fields = {"csrf": self.state.csrf_token, "project": project["id"]}
        with patch("lib.publishing_github._metadata", return_value=[metadata]):
            picker = self.handler("/actions/publishing/browse-releases", fields)
            picker.do_POST()
        page = picker._send.call_args.args[1]
        self.assertIn("game-{version}-web.zip", page)
        exact_choice = html.unescape(re.search(r'<option value="([a-f0-9]+\|[^"]+)"', page).group(1))
        selection = {**fields, "tag": "v1.2.0", "archive": exact_choice, "remember": "versioned",
                     "revision": project_revision(project)}

        with patch("lib.publishing_github._metadata", return_value=metadata), \
                patch("lib.publishing_preparation.download_release", side_effect=lambda source, token, output: output.write_bytes(first)):
            handler = self.handler("/actions/publishing/prepare", selection)
            handler.do_POST()
            handler.send_response.assert_called_once_with(panel.HTTPStatus.SEE_OTHER)
            work_preparations(self.publisher)
        snapshot = self.publisher.status()
        saved = next(item for item in snapshot["projects"] if item["id"] == "web")
        self.assertEqual(saved["github_asset"], "game-{version}-web.zip")
        first_build, = snapshot["artifacts"]
        self.assertEqual(first_build["source"]["asset"], "game-1.2.0-web.zip")
        self.assertEqual(first_build["project_revision"], saved["revision"])
        self.assertEqual(snapshot["runs"], [])

        metadata = release(second, tag="v1.3.0", asset="game-1.3.0-web.zip", asset_id=43)
        with patch("lib.publishing_github._metadata", return_value=metadata), \
                patch("lib.publishing_preparation.download_release", side_effect=lambda source, token, output: output.write_bytes(second)):
            handler = self.handler("/actions/publishing/prepare", {**fields, "latest": "yes", "revision": saved["revision"]})
            handler.do_POST()
            handler.send_response.assert_called_once_with(panel.HTTPStatus.SEE_OTHER)
            work_preparations(self.publisher)

        builds = self.publisher.status()["artifacts"]
        self.assertEqual([item["source"]["asset"] for item in builds], ["game-1.3.0-web.zip", "game-1.2.0-web.zip"])
        self.assertEqual(self.publisher.status()["runs"], [])
        page = view.render_publishing(self.state, panel._PAGE_STYLE, artifact_id=builds[0]["id"])
        self.assertIn("Approve v1.3.0 for owner/game:web", page)

    def test_publishing_only_panel_saves_github_schedule_and_archive_options(self):
        csrf = self.state.csrf_token
        with patch.object(self.state, "features", return_value=PanelFeatures(tools=frozenset({"butler"}))):
            destination = self.handler("/actions/publishing/project", {"csrf": csrf, "id": "web", "provider": "butler",
                "target": "owner/game:web", "record": "build.json", "archive_root": str(self.home / "shared"),
                "github_repository": "example/game", "github_asset": "web-{tag}.zip", "github_prerelease": "yes",
                "github_unwrap": "yes", "github_storage": str(self.home / "mount")})
            destination.do_POST()
            self.assertEqual(destination.send_response.call_args.args[0], panel.HTTPStatus.SEE_OTHER)
            page = view.render_publishing(self.state, panel._PAGE_STYLE, view="destination", destination_id="web")
            for label in ("Import latest GitHub prerelease", 'name="source"'):
                self.assertIn(label, page)
            settings = view.render_publishing(self.state, panel._PAGE_STYLE, view="destination-settings", destination_id="web")
            self.assertIn('value="web-{tag}.zip"', settings)
            self.assertIn(str(self.home / "mount"), settings)
            handler = self.handler("/actions/publishing/schedule", {"csrf": csrf, "project": "web", "interval": "30", "source": "github"})
            handler.do_POST()
            self.assertEqual(handler.send_response.call_args.args[0], panel.HTTPStatus.SEE_OTHER)
            page = view.render_publishing(self.state, panel._PAGE_STYLE, view="jobs")
            self.assertIn(">GitHub prereleases<", page)
        status = self.publisher.status()
        self.assertEqual(status["jobs"][0]["source"], "github")
        self.assertTrue(next(project for project in status["projects"] if project["id"] == "web")["github_unwrap"])
        self.assertEqual(status["runs"], [])

    def test_panel_prefills_the_setup_disk_for_new_github_destinations(self):
        self.publisher.save_project("existing", "", "butler", "owner/game:existing", github_repository="example/game")
        mount = "/srv/release-data"
        with self.publisher.store.transaction() as db:
            self.publisher.store.put(db, "settings", {"id": "github-archive-default", "mount": mount})
        page = view.render_publishing(self.state, panel._PAGE_STYLE, view="new-destination", storefront="butler")
        self.assertIn('name="github_storage" type="text" value="' + mount + '"', page)
        self.assertIn("Prefilled from VM setup", page)
        settings = view.render_publishing(self.state, panel._PAGE_STYLE, view="destination-settings", destination_id="existing")
        self.assertIn('name="github_storage" type="text" value=""', settings)

        fields = {"csrf": self.state.csrf_token, "provider": "butler", "target": "owner/game:web", "record": "build.json"}
        for destination, repository, storage, build_root in (
            ("web", "example/game", mount, ""),
            ("ssd", "example/game", "", ""),
            ("local", "", mount, str(self.repo)),
        ):
            with self.subTest(destination=destination):
                handler = self.handler("/actions/publishing/project", {
                    **fields, "id": destination, "github_repository": repository, "github_storage": storage,
                    "build_root": build_root,
                })
                handler.do_POST()
                self.assertEqual(handler.send_response.call_args.args[0], panel.HTTPStatus.SEE_OTHER)
        projects = {project["id"]: project for project in self.publisher.status()["projects"]}
        self.assertEqual(projects["web"]["github_storage"], mount)
        for destination in ("existing", "ssd", "local"):
            self.assertNotIn("github_storage", projects[destination])

    def test_github_bundle_notes_are_reviewed_from_the_artifact_without_retyping(self):
        self.publisher.save_project("web", "", "butler", "owner/game:web", github_repository="example/game", github_asset="game.zip")
        body = "# Changes\r\n<exact text>\r\n"
        output = BytesIO()
        with ZipFile(output, "w") as archive:
            archive.writestr("index.html", "Game")
            archive.writestr("changelog.md", body)
        payload = output.getvalue()
        response = {"tag_name": "v1", "draft": False, "prerelease": False, "assets": [
            {"name": "game.zip", "state": "uploaded", "id": 1, "size": len(payload),
             "digest": "sha256:" + hashlib.sha256(payload).hexdigest()}]}
        request = self.handler("/actions/publishing/prepare", {"csrf": self.state.csrf_token, "project": "web", "latest": "yes"})
        with patch.object(self.state.publishing, "start_worker"):
            request.do_POST()
        @contextmanager
        def fetch(path, accept, token, *, download=False):
            yield BytesIO(payload if download else json.dumps(response).encode())

        with patch("lib.publishing_github._response", side_effect=fetch):
            work_preparations(self.publisher)
        artifact, = self.publisher.status()["artifacts"]
        page = view.render_publishing(self.state, panel._PAGE_STYLE, artifact_id=artifact["id"])
        self.assertIn("Prepare bundled text for review", page)
        self.assertNotIn('action="/actions/publishing/upload', page)
        for _ in range(2):
            handler = self.handler("/actions/publishing/artifact-draft", {"csrf": self.state.csrf_token,
                "artifact": artifact["id"], "path": "changelog.md"})
            handler.do_POST()
            self.assertEqual(handler.send_response.call_args.args[0], panel.HTTPStatus.SEE_OTHER)
        draft, = self.publisher.status()["drafts"]
        self.assertEqual(draft["body"], body)
        # The attached review must remain reachable after the recent draft
        # list and the status query have both advanced past it.
        with self.publisher.store.transaction() as db:
            for index in range(200):
                self.publisher.store.put(db, "drafts", {**draft, "id": f"another-{index}", "project": "game"})
        page = view.render_publishing(self.state, panel._PAGE_STYLE, artifact_id=artifact["id"])
        self.assertIn(f'href="/publishing?view=writing#draft-{draft["id"]}">Review the bundled text', page)
        writing = view.render_publishing(self.state, panel._PAGE_STYLE, view="writing")
        self.assertIn(f'id="draft-{draft["id"]}"', writing)
        self.assertNotIn('action="/actions/publishing/upload', view.render_publishing(self.state, panel._PAGE_STYLE, artifact_id=artifact["id"]))
        handler = self.handler("/actions/publishing/review", {"csrf": self.state.csrf_token, "draft": draft["id"],
            "hash": draft["hash"], "decision": "approve"})
        handler.do_POST()
        self.assertEqual(handler.send_response.call_args.args[0], panel.HTTPStatus.SEE_OTHER)
        page = view.render_publishing(self.state, panel._PAGE_STYLE, artifact_id=artifact["id"])
        self.assertIn("&lt;exact text&gt;", writing)
        self.assertIn('action="/actions/publishing/upload', page)
        self.assertNotIn("Begin storefront editor handoff", page)
        self.assertEqual(self.publisher.status()["runs"], [])

    def test_missing_github_archive_can_be_restored_through_the_panel(self):
        mount = self.home / "mount"
        mount.mkdir()
        self.publisher.save_project("web", "", "butler", "owner/game:web", github_repository="example/game",
                                    github_asset="game.zip", github_storage=str(mount))
        csrf = self.state.csrf_token
        with patch.object(self.state.publishing, "start_worker"):
            handler = self.handler("/actions/publishing/prepare", {"csrf": csrf, "project": "web", "latest": "yes"})
            handler.do_POST()
            self.assertEqual(handler.send_response.call_args.args[0], panel.HTTPStatus.SEE_OTHER)
        payload = archive_bytes("Reviewed web build")

        @contextmanager
        def fetch(path, accept, token, *, download=False):
            yield BytesIO(payload if download else json.dumps(release(payload)).encode())

        def mount_id(fd):
            return int(Path(os.readlink(f"/proc/self/fd/{fd}")).is_relative_to(mount))

        with patch("lib.publishing_handoff.mount_id", side_effect=mount_id), \
                patch("lib.publishing_github._response", side_effect=fetch):
            work_preparations(self.publisher)
            artifact, = self.publisher.status()["artifacts"]
            archive, = (mount / ".basaltwater-github-archives").iterdir()
            archive.unlink()
            run = self.publisher.upload(artifact["id"], principal="operator")
            with patch("lib.publishing_worker.upload_command") as upload:
                work(self.publisher, queue="dispatch")
            upload.assert_not_called()
            page = view.render_publishing(self.state, panel._PAGE_STYLE, artifact_id=artifact["id"])
            self.assertIn("Archive needs restoration", page)
            history = view.render_publishing(self.state, panel._PAGE_STYLE, run_id=run["id"])
            self.assertIn(f'href="/publishing?build={artifact["id"]}">Return to the prepared build', history)
            path = "/actions/publishing/artifact-restore"
            self.assertIn(f'action="{path}#build-preparations"', page)
            with patch.object(self.state.publishing, "start_worker") as start:
                handler = self.handler(path, {"csrf": "invalid", "artifact": artifact["id"]})
                handler.do_POST()
                self.assertEqual(handler._send.call_args.args[0], panel.HTTPStatus.FORBIDDEN)
                handler = self.handler(path, {"csrf": csrf, "artifact": artifact["id"]})
                handler.do_POST()
                self.assertEqual(handler.send_response.call_args.args[0], panel.HTTPStatus.SEE_OTHER)
                start.assert_called_once_with(queue="preparation")
            restore, = (item for item in self.publisher.status()["preparations"]
                        if item.get("restore_archive") == artifact["id"])
            self.assertEqual(restore["state"], "queued")

            def restore_card():
                page = view.render_publishing(self.state, panel._PAGE_STYLE, view="builds")
                _, marker, content = page.partition(f'id="preparation-{restore["id"]}"')
                self.assertTrue(marker, "Missing archive restore request")
                return content.partition("</li>")[0]

            self.assertIn('class="publishing-status active"', restore_card())
            work_preparations(self.publisher)
        self.assertEqual(archive.read_bytes(), payload)
        self.assertIn('class="publishing-status success"', restore_card())
        self.assertEqual([run["state"] for run in self.publisher.status()["runs"]], ["preflight-failed"])

    def test_rollout_restores_its_reviewed_archive_and_reports_restore_failures(self):
        mount = self.home / "mount"
        mount.mkdir()
        self.publisher.save_project("web", "", "butler", "owner/game:web", github_repository="example/game",
                                    github_asset="game.zip", github_storage=str(mount))
        group = save_group(self.publisher, "Example game")
        track = save_track(self.publisher, group["id"], "Default", "", "", ["web"])
        tools = self.state.features().tools
        payload = archive_bytes("Reviewed web build")
        downloads_available = True

        @contextmanager
        def fetch(path, accept, token, *, download=False):
            if download and not downloads_available:
                raise OSError("Download is unavailable")
            yield BytesIO(payload if download else json.dumps(release(payload, tag="v2.1")).encode())

        def mount_id(fd):
            return int(Path(os.readlink(f"/proc/self/fd/{fd}")).is_relative_to(mount))

        with patch("lib.publishing_handoff.mount_id", side_effect=mount_id), \
                patch("lib.publishing_github._response", side_effect=fetch), \
                patch.object(self.state.publishing, "start_worker") as worker:
            rollout = start_rollout(self.publisher, track["id"], digest(track), "v2.1", tools)
            work_preparations(self.publisher)
            details = rollout_details(self.publisher, rollout["id"])
            artifact = details["members"][0]["artifact"]
            approve_rollout(self.publisher, rollout["id"], review_token(details), "operator", tools)
            archive, = (mount / ".basaltwater-github-archives").iterdir()
            archive.unlink()
            with patch("lib.publishing_worker.upload_command") as upload:
                work(self.publisher, queue="dispatch")
            upload.assert_not_called()
            url = panel.publishing_rollouts.rollout_href(rollout["id"])
            page = self.handler(url)
            page.do_GET()
            self.assertIn("Restore reviewed archive from GitHub", page._send.call_args.args[1])
            self.assertNotIn("Approve uploads", page._send.call_args.args[1])
            path = "/actions/publishing/rollout-restore"
            fields = {"csrf": self.state.csrf_token, "rollout": rollout["id"], "artifact": artifact["id"]}
            unrelated = self.handler(path, {**fields, "artifact": self.publisher.prepare("game")["id"]})
            unrelated.do_POST()
            self.assertEqual(unrelated._send.call_args.args[0], panel.HTTPStatus.UNPROCESSABLE_ENTITY)
            worker.assert_not_called()
            for downloads_available in (False, True):
                handler = self.handler(path, fields)
                handler.do_POST()
                handler.send_response.assert_called_once_with(panel.HTTPStatus.SEE_OTHER)
                handler.send_header.assert_any_call("Location", url)
                page.do_GET()
                self.assertIn("Archive restore queued", page._send.call_args.args[1])
                self.assertIn('data-active="true"', page._send.call_args.args[1])
                self.assertNotIn("Approve uploads", page._send.call_args.args[1])
                work_preparations(self.publisher)
                page.do_GET()
                if not downloads_available:
                    self.assertIn("Could not prepare the build", page._send.call_args.args[1])
                    self.assertIn("Restore reviewed archive from GitHub", page._send.call_args.args[1])
                    self.assertNotIn("Approve uploads", page._send.call_args.args[1])
            self.assertEqual(worker.call_count, 2)
            self.assertTrue(all(call.kwargs == {"queue": "preparation"} for call in worker.call_args_list))
        self.assertEqual(archive.read_bytes(), payload)
        self.assertIn("Approve uploads", page._send.call_args.args[1])
        details = rollout_details(self.publisher, rollout["id"])
        self.assertEqual(details["members"][0]["artifact"]["id"], artifact["id"])
        self.assertEqual([run["state"] for run in self.publisher.status()["runs"]], ["preflight-failed"])

    def web_upload(self, key="web", page="owner/game", channel="web", version="v1"):
        self.publisher.save_project(key, str(self.repo), "butler", page + ":" + channel)
        (self.output / "index.html").write_text("<p>Game</p>")
        complete_record(str(self.repo), "build", version, self.project["record"])
        run = self.publisher.upload(self.publisher.prepare(key)["id"], principal="operator")
        run.update(state="uploaded", receipt="42", itch_observation={"result": "current", "at": 1})
        with self.publisher.store.transaction() as db:
            self.publisher.store.put(db, "runs", run)
        return run

    def test_browser_confirmation_is_local_scoped_to_the_embed_and_requires_an_active_upload(self):
        path = "/actions/publishing/itch-browser-play"
        run = self.web_upload()
        fields = {"csrf": self.state.csrf_token, "run": run["id"], "confirmation": "yes"}

        def post(expected, *, proto="https", **changes):
            request = self.handler(path, {**fields, **changes}, proto=proto)
            request.do_POST()
            if expected == 303:
                request.send_response.assert_called_once_with(303)
            else:
                self.assertEqual(request._send.call_args.args[0], expected)

        def history(selected):
            return view.render_publishing(self.state, "", run_id=selected["id"])

        with patch.object(self.state.publishing, "start_worker") as worker, patch(
                "lib.publishing_browser_play.list_itch_games") as catalog:
            self.assertIn(f'#browser-{run["id"]}">Finish browser setup', view.render_publishing(self.state, ""))
            self.assertIn("This file will be played in the browser", history(run))
            self.assertNotIn(path, view.render_publishing(self.state, "", read_only=True, run_id=run["id"]))
            post(403, proto="http")
            post(403, csrf="wrong")
            post(400, confirmation=["yes", "yes"])
            post(422, confirmation="no")
            post(422, rollout="missing")
            for outcome in ("processing", "failed", "not-reported"):
                with self.publisher.store.transaction() as db:
                    self.publisher.store.put(db, "runs", {**run, "itch_observation": {"result": outcome, "head_build_id": "456", "at": 2}})
                self.assertNotIn(path, history(run))
                post(422)
            with self.publisher.store.transaction() as db:
                self.publisher.store.put(db, "runs", run)
            post(303)
            post(303)
            with self.publisher.store.transaction() as db:
                saved, = self.publisher.store.records(db, "browser_play")
                self.assertEqual((saved["by"], saved["run"], saved["target"]), ("operator", run["id"], "owner/game:web"))
                self.assertEqual(self.publisher.store.get(db, "runs", run["id"]), run)
            newer = self.web_upload(version="v2")
            self.assertIn("Browser setup confirmed", history(newer))
            self.assertIn("Confirm this build", history(newer))
            post(422)
            testing = self.web_upload("testing", "owner/game-test")
            self.assertIn("Confirm browser play", history(testing))
            post(303, run=testing["id"])
            self.assertNotIn("Confirm browser play", history(newer))
            alternate = self.web_upload("alternate", channel="demo-web")
            post(303, run=alternate["id"])
            with self.publisher.store.transaction() as db:
                self.assertEqual({item["target"] for item in self.publisher.store.records(db, "browser_play")},
                                 {"owner/game-test:web", "owner/game:demo-web"})
            worker.assert_not_called()
            catalog.assert_not_called()

    def test_browser_editor_resolves_the_exact_game_or_falls_back_to_the_dashboard(self):
        self.enterContext(patch.object(panel.WebPanelHandler, "_trusted_panel_proxy", return_value=True))
        web = self.web_upload()
        path = "/publishing/itch-editor?run=" + web["id"]
        key = credential_paths("butler", self.home)
        key.parent.mkdir(parents=True, exist_ok=True)
        key.write_text("fixture-itch-key\n")
        key.chmod(0o600)
        with patch("lib.publishing_project_import.http.client.HTTPSConnection") as connection:
            for url, proto, expected in [(path, "http", 403), (path + "&run=extra", "https", 400),
                                         ("/publishing/itch-editor?run=missing", "https", 400)]:
                request = self.handler(url, proto=proto)
                request.do_GET()
                self.assertEqual(request._send.call_args.args[0], expected)
            connection.assert_not_called()
            for game_id, destination in [(123, "game/edit/123"), (True, "dashboard"), ("bad", "dashboard")]:
                response = BytesIO(json.dumps({"games": [
                    {"url": "https://owner.itch.io/game-test", "id": 555},
                    {"url": "https://owner.itch.io/game", "id": game_id}]}).encode())
                response.status = 200
                connection.return_value.getresponse.return_value = response
                request = self.handler(path)
                request.do_GET()
                request._send.assert_called_once_with(303, "", "text/plain", headers={"Location": "https://itch.io/" + destination})
            connection.return_value.getresponse.side_effect = OSError("private diagnostic")
            request = self.handler(path)
            request.do_GET()
            request._send.assert_called_once_with(303, "", "text/plain", headers={"Location": "https://itch.io/dashboard"})

    def test_refresh_all_checks_only_this_stages_itch_uploads_and_surfaces_failed_refresh(self):
        from tests.test_publishing_release_workflow import ReleaseWorkflowTests

        fixture = ReleaseWorkflowTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.state.publishing = fixture.manager
        workflow = panel.publishing_workflow
        preview = fixture.preview()
        group = fixture.group["id"]
        release = workflow.start_release(fixture.manager, preview, preview["id"], fixture.tools)
        fixture.prepare(release)
        fixture.approve(release)
        fixture.finish(release)
        review = workflow.render_status(self.state, fixture.read(release))
        self.assertIn("2 of 2 itch.io uploads verified", review)
        revision = re.search(r'name="step" value="check-stage".*?name="revision" value="([^"]+)"', review, re.S)[1]
        fields = {"step": "check-stage", "group": group, "id": release["id"], "stage": "testing", "revision": revision,
                  "csrf": self.state.csrf_token}
        self.enterContext(patch.object(panel.WebPanelHandler, "_trusted_panel_proxy", return_value=True))
        with patch.object(fixture.manager, "start_worker") as start:
            invalid = self.handler(workflow.ACTION, {**fields, "csrf": "invalid"})
            invalid.do_POST()
            self.assertEqual(invalid._send.call_args.args[0], 403)
            stale = self.handler(workflow.ACTION, {**fields, "revision": "old"})
            stale.do_POST()
            self.assertIn("The uploads changed", stale._send.call_args.args[1])
            start.assert_not_called()
            request = self.handler(workflow.ACTION, fields)
            request.do_POST()
            request._send.assert_called_once_with(303, "", "text/plain", headers={"Location": workflow.href(group, release["id"], stage="testing")})
            start.assert_called_once_with(queue="preparation")
        runs = fixture.records("runs")
        self.assertEqual(len(runs), 4)
        for run in runs:
            self.assertEqual(run.get("itch_check", {}).get("state") == "queued", run["project_config"]["provider"] == "butler")
        pending = workflow.render_status(self.state, fixture.read(release))
        self.assertIn('data-active="true"', pending)
        self.assertNotIn("Check all itch.io uploads", pending)
        self.assertIn("Prepare for Default", pending)
        self.assertNotIn("Suggested next", pending)
        with patch("lib.publishing_itch._observe", side_effect=[
            {"state": "failed", "message": "Check <account>."},
            {"state": "observed", "result": "current", "head_build_id": "123"},
        ]):
            self.assertTrue(work_check(fixture.manager))
            self.assertTrue(work_check(fixture.manager))
            self.assertFalse(work_check(fixture.manager))
        review = workflow.render_status(self.state, fixture.read(release))
        self.assertIn("1 of 2 itch.io uploads verified", review)
        self.assertIn("Check &lt;account&gt;.", review)
        self.assertIn("Check itch.io sign-in", review)
        self.assertIn("Check the version on itch.io", review)
        self.assertIn('data-publishing-card="receipts" open', review)
        tracks = workflow.dashboard(fixture.manager)[group]["history"][0]["tracks"]
        channels = [target for track in tracks for target in track["targets"] if target["provider"] == "butler"]
        self.assertCountEqual([channel["status"] for channel in channels], ["Recorded", "Verified"])
        for channel in channels:
            run = next(row for row in fixture.records("runs") if row["project_config"]["target"] == channel["target"])
            self.assertEqual(channel["when"], run["created"])
            self.assertEqual(channel["checked"], run["itch_check"]["finished"] if channel["status"] == "Verified" else None)

    def test_browser_setup_returns_to_the_shared_review_and_default_has_its_own_checklist(self):
        from tests.test_publishing_release_workflow import ReleaseWorkflowTests

        fixture = ReleaseWorkflowTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.state.publishing = fixture.manager
        workflow = panel.publishing_workflow
        preview = fixture.preview()
        group = fixture.group["id"]
        release = workflow.start_release(fixture.manager, preview, preview["id"], fixture.tools)
        for stage in ("testing", "live"):
            fixture.publish(release, stage)
            current = fixture.read(release, stage)
            review = workflow.render_status(self.state, current)
            self.assertIn("Finish browser setup", review)
            self.assertNotIn("Release complete", review)
            self.assertIn("Browser setup pending", view.render_publishing(self.state, ""))
            rollout = current["current"][1]["rollout"]
            run = next(item["run"] for item in rollout["members"] if item["provider"] == "butler")
            fields = {"csrf": self.state.csrf_token, "run": run, "rollout": rollout["id"], "confirmation": "yes"}
            request = self.handler("/actions/publishing/itch-browser-play", fields)
            request.do_POST()
            request.send_header.assert_any_call("Location", workflow.href(group, release["id"]))
            reviewed = workflow.render_status(self.state, fixture.read(release, stage))
            self.assertIn("Browser setup confirmed", reviewed)
            self.assertNotIn("Finish browser setup", reviewed)
            self.assertIn("Release complete" if stage == "live" else "Prepare for Default", reviewed)
        self.assertEqual(len(fixture.records("browser_play")), 2)

    def test_history_checks_exact_itch_receipt_and_shows_pending_and_observed_status(self):
        artifact = self.publisher.prepare("game")
        run = self.publisher.upload(artifact["id"], principal="operator")
        run.update(state="uploaded", receipt="42")
        with self.publisher.store.transaction() as db:
            self.publisher.store.put(db, "runs", run)
        page = view.render_publishing(self.state, panel._PAGE_STYLE, run_id=run["id"])
        self.assertIn("Check this BuildID on itch.io", page)
        self.assertIn('id="run-' + run["id"] + '"', page)
        self.assertIn('action="/actions/publishing/itch-status#run-' + run["id"] + '"', page)
        path = "/actions/publishing/itch-status"
        with patch.object(self.state.publishing, "start_worker") as start, \
                patch("lib.publishing_itch.run_captured", side_effect=AssertionError("request ran Butler")):
            handler = self.handler(path, {"csrf": "invalid", "run": run["id"]})
            handler.do_POST()
            self.assertEqual(handler._send.call_args.args[0].value, 403)
            handler = self.handler(path, {"csrf": self.state.csrf_token, "run": run["id"]})
            handler.do_POST()
            self.assertEqual(handler.send_response.call_args.args[0].value, 303)
            start.assert_called_once_with(queue="preparation")
            page = view.render_publishing(self.state, panel._PAGE_STYLE, run_id=run["id"])
            self.assertIn(f'href="/publishing?run={run["id"]}#run-{run["id"]}"', page)
            self.assertIn("itch.io check queued", page)
        with self.publisher.store.transaction() as db:
            run = self.publisher.store.get(db, "runs", run["id"])
            run.update(itch_check={"state": "observed"}, itch_observation={"result": "current", "head_build_id": "42", "at": 1})
            self.publisher.store.put(db, "runs", run)
        page = view.render_publishing(self.state, panel._PAGE_STYLE, run_id=run["id"])
        self.assertIn("Processed at last itch.io check", page)
        self.assertIn("current processed build", page)
        self.assertIn('href="https://itch.io/dashboard" target="_blank"', page)
        self.assertIn('href="https://owner.itch.io/game"', page)

        with self.publisher.store.transaction() as db:
            run["itch_check"] = {"state": "failed", "message": "Check sign-in.", "finished": 2}
            self.publisher.store.put(db, "runs", run)
        page = view.render_publishing(self.state, panel._PAGE_STYLE, run_id=run["id"])
        self.assertIn('class="publishing-status attention">itch.io check failed', page)
        self.assertIn("was current at the last successful check", page)
        self.assertNotIn("This is the current processed build", page)
        with self.publisher.store.transaction() as db:
            run["itch_check"] = {"state": "observed", "automatic_ended": True}
            run["itch_observation"]["result"] = "processing"
            self.publisher.store.put(db, "runs", run)
        page = view.render_publishing(self.state, panel._PAGE_STYLE, run_id=run["id"])
        self.assertIn('class="publishing-status neutral">Processing at last check', page)
        self.assertIn("Automatic checks ended", page)
        self.assertIn("Check this BuildID on itch.io", page)

    def test_stale_build_points_to_repreparation_instead_of_approval(self):
        artifact = self.publisher.prepare("game")
        self.publisher.save_project("game", str(self.repo), "butler", "owner/game:changed")
        page = view.render_publishing(self.state, panel._PAGE_STYLE, artifact_id=artifact["id"])
        self.assertIn("Reprepare for current destination", page)
        self.assertIn('href="/publishing?destination=game">Prepare the build again', page)
        destination = view.render_publishing(self.state, panel._PAGE_STYLE, view="destination", destination_id="game")
        self.assertNotIn(f'#build-{artifact["id"]}', destination)
        self.assertIn(artifact["digest"], page)
        self.assertNotIn('action="/actions/publishing/upload', page)

    def test_sign_in_failure_links_to_the_account_and_the_exact_build_for_fresh_approval(self):
        artifact = self.publisher.prepare("game")
        run = self.publisher.upload(artifact["id"], principal="operator")
        with patch("lib.publishing_worker.executable", return_value="/fake/butler"), \
                patch("lib.publishing.shutil.which", return_value="/fake/tool"):
            work(self.publisher, queue="dispatch")
            page = view.render_publishing(self.state, panel._PAGE_STYLE, run_id=run["id"])
            accounts = view.render_publishing(self.state, panel._PAGE_STYLE, view="accounts")
        self.assertIn('href="/publishing?view=accounts#account-butler">Check itch.io sign-in', page)
        self.assertIn(f'href="/publishing?build={artifact["id"]}">Return to the prepared build', page)
        self.assertIn("approve a new upload", page)
        self.assertIn('id="account-butler"', accounts)
        build = view.render_publishing(self.state, panel._PAGE_STYLE, artifact_id=artifact["id"])
        self.assertIn('type="checkbox" name="confirmation" value="yes" required >', build)

    def test_itch_upload_matches_legacy_history_by_version_even_after_artifact_cleanup(self):
        first = self.publisher.prepare("game")
        run = self.publisher.upload(first["id"], principal="operator")
        with self.publisher.store.transaction() as db:
            identity = upload_identity(self.project, first["digest"])
            db.execute("UPDATE dispatches SET identity=? WHERE run=?", (identity, run["id"]))
            legacy = {**run, "identity": identity, "state": "uploaded", "receipt": "42"}
            legacy.pop("build_id")
            legacy.pop("artifact_digest")
            self.publisher.store.put(db, "runs", legacy)
            for index in range(200):
                self.publisher.store.put(db, "runs", {**run, "id": f"prior-{index}", "state": "preflight-failed"})
        link = f'/publishing?run={run["id"]}#run-{run["id"]}'
        for retained in (True, False):
            with self.subTest(retained=retained):
                if not retained:
                    self.publisher.remove_artifact(first["id"])
                repeated = self.publisher.prepare("game")
                self.assertEqual(self.publisher.upload(repeated["id"])["id"], run["id"])
                page = view.render_publishing(self.state, panel._PAGE_STYLE, artifact_id=repeated["id"])
                self.assertIn(f'href="{link}">View upload status', page)
                self.assertNotIn('action="/actions/publishing/upload', page)
        destination = view.render_publishing(self.state, panel._PAGE_STYLE, view="destination", destination_id="game")
        self.assertIn(f'href="{link}">View upload status', destination)
        handler = self.handler(link.split("#")[0])
        handler.do_GET()
        self.assertIn(f'id="run-{run["id"]}"', handler._send.call_args.args[1])

        complete_record(str(self.repo), "build", "internal-2", self.project["record"])
        next_build = self.publisher.prepare("game")
        self.assertEqual(next_build["digest"], first["digest"])
        page = view.render_publishing(self.state, panel._PAGE_STYLE, artifact_id=next_build["id"])
        self.assertIn("Approve internal-2 for owner/game:linux", page)
        self.assertNotIn(f'href="{link}">View upload status', page)
        with patch.object(self.state.publishing, "start_worker") as start:
            fields = {"csrf": self.state.csrf_token, "artifact": next_build["id"]}
            self.handler("/actions/publishing/upload", fields).do_POST()
            start.assert_not_called()
            for _ in range(2):
                handler = self.handler("/actions/publishing/upload", {**fields, "confirmation": "yes"})
                handler.do_POST()
                handler.send_response.assert_called_once_with(panel.HTTPStatus.SEE_OTHER)
            updated = self.publisher.status()["runs"][0]
            self.assertNotEqual(updated["id"], run["id"])
            self.assertEqual(updated["build_id"], "internal-2")
            handler.send_header.assert_any_call("Location", f'/publishing?run={updated["id"]}#run-{updated["id"]}')
        self.assertEqual(self.publisher.upload(next_build["id"])["id"], updated["id"])

        self.publisher.save_project("new-channel", str(self.repo), "butler", "owner/game:web")
        channel_build = self.publisher.prepare("new-channel")
        page = view.render_publishing(self.state, panel._PAGE_STYLE, artifact_id=channel_build["id"])
        self.assertIn("Approve internal-2 for owner/game:web", page)
        self.assertNotIn("Approve internal-2 for owner/game:linux", page)

    def test_build_with_revoked_notes_review_points_back_to_writing(self):
        body = "Fixture notes"
        (self.output / "release-notes.txt").write_text(body)
        self.complete()
        draft = self.publisher.draft("game", "en", "Notes", body)
        self.approve(draft)
        artifact = self.publisher.prepare("game")
        self.assertIn("Approve upload", view.render_publishing(self.state, panel._PAGE_STYLE, artifact_id=artifact["id"]))
        self.publisher.review_from_panel(draft["id"], draft["hash"], "operator", approve=False)
        page = view.render_publishing(self.state, panel._PAGE_STYLE, artifact_id=artifact["id"])
        self.assertIn("Release notes need review", page)
        self.assertIn('href="/publishing?view=writing">Review the exact release text', page)
        self.assertNotIn('action="/actions/publishing/upload', page)

    def test_interrupted_itch_upload_can_be_checked_and_still_requires_reconciliation(self):
        run = self.publisher.upload(self.publisher.prepare("game")["id"], principal="operator")
        run.update(state="unknown", receipt="", itch_assigned_build_id="42")
        with self.publisher.store.transaction() as db:
            self.publisher.store.put(db, "runs", run)
        page = view.render_publishing(self.state, panel._PAGE_STYLE, run_id=run["id"])
        self.assertIn("<dt>BuildID assigned by Butler</dt><dd><code>42</code></dd>", page)
        self.assertIn("Check this BuildID on itch.io", page)
        path = "/actions/publishing/itch-status"
        handler = self.handler(path, {"csrf": self.state.csrf_token, "run": run["id"]})
        with patch.object(self.state.publishing, "start_worker") as start:
            handler.do_POST()
            self.assertEqual(handler.send_response.call_args.args[0].value, 303)
            start.assert_called_once_with(queue="preparation")
        with patch("lib.publishing_itch._observe", return_value={"state": "observed", "result": "current", "head_build_id": "42"}) as observe:
            self.assertTrue(work_check(self.publisher))
        self.assertEqual(observe.call_args.args[2], "42")
        saved = self.publisher.status()["runs"][0]
        self.assertEqual((saved["state"], saved["receipt"], saved["itch_observation"]["build_id"]), ("unknown", "", "42"))
        page = view.render_publishing(self.state, panel._PAGE_STYLE, run_id=run["id"])
        self.assertIn("Needs reconciliation", page)
        self.assertIn("This is the current processed build on the channel", page)
        self.assertIn("Record reconciliation", page)
        build = view.render_publishing(self.state, panel._PAGE_STYLE, artifact_id=run["artifact"])
        self.assertIn(f'href="/publishing?run={run["id"]}#run-{run["id"]}">Reconcile the previous upload', build)
        self.assertNotIn('action="/actions/publishing/upload', page)
        self.publisher.reconcile_from_panel(run["id"], "uploaded", "42", "operator")
        self.assertEqual(self.publisher.status()["runs"][0]["itch_observation"], saved["itch_observation"])

    def test_itch_processing_failure_allows_exact_retry_only_after_a_fresh_approval(self):
        artifact = self.publisher.prepare("game")
        run = self.publisher.upload(artifact["id"], principal="operator")
        run.update(state="uploaded", receipt="42")
        with self.publisher.store.transaction() as db:
            self.publisher.store.put(db, "runs", run)
        path = "/actions/publishing/itch-allow-retry"
        form = {"csrf": self.state.csrf_token, "run": run["id"], "observed_at": "0"}
        unobserved = self.handler(path, form)
        unobserved.do_POST()
        self.assertEqual(unobserved._send.call_args.args[0].value, 422)
        failure = {"state": "observed", "result": "failed", "head_build_id": "41"}
        with patch("lib.publishing_itch._observe", return_value=failure):
            queue_check(self.publisher, run["id"])
            self.assertTrue(work_check(self.publisher))
            first_check = self.publisher.status()["runs"][0]["itch_observation"]
            page = view.render_publishing(self.state, panel._PAGE_STYLE, run_id=run["id"])
            self.assertIn("Record failed processing and allow retry", page)
            queue_check(self.publisher, run["id"])
            pending = self.handler(path, {**form, "observed_at": str(first_check["at"])})
            pending.do_POST()
            self.assertEqual(pending._send.call_args.args[0].value, 422)
            self.assertTrue(work_check(self.publisher))
        with patch.object(self.state.publishing, "start_worker") as start:
            latest = self.publisher.status()["runs"][0]["itch_observation"]
            self.assertEqual(self.publisher.upload(artifact["id"])["id"], run["id"])
            retry_form = {**form, "observed_at": str(latest["at"])}
            accepted = self.handler(path, retry_form)
            accepted.do_POST()
            self.assertEqual(accepted.send_response.call_args.args[0].value, 303)
            start.assert_not_called()
            failed, = self.publisher.status()["runs"]
            self.assertEqual((failed["state"], failed["receipt"], failed["retry_authorized_by"]), ("processing-failed", "42", "operator"))
            page = view.render_publishing(self.state, panel._PAGE_STYLE, run_id=run["id"])
            self.assertIn("Review the retained build for a new upload", page)
            upload_form = {"csrf": self.state.csrf_token, "artifact": artifact["id"]}
            unapproved = self.handler("/actions/publishing/upload", upload_form)
            unapproved.do_POST()
            self.assertEqual(unapproved._send.call_args.args[0].value, 422)
            start.assert_not_called()
            approved = self.handler("/actions/publishing/upload", {**upload_form, "confirmation": "yes"})
            approved.do_POST()
            self.assertEqual(approved.send_response.call_args.args[0].value, 303)
            start.assert_called_once_with()
            replay = self.handler(path, retry_form)
            replay.do_POST()
            self.assertEqual(replay._send.call_args.args[0].value, 422)
        retry = next(item for item in self.publisher.status()["runs"] if item["id"] != run["id"])
        self.assertEqual((retry["state"], retry["approved_by"]), ("queued", "operator"))
        self.assertEqual(self.publisher.upload(artifact["id"])["id"], retry["id"])

    def test_time_requires_explicit_offset_and_spanish_source_can_translate_to_english(self):
        with self.assertRaises(ValueError):
            view.utc_instant("2026-10-05T10:00:00")
        self.assertEqual(view.utc_instant("2026-10-05T10:00:00+02:00"), view.utc_instant("2026-10-05T08:00:00Z"))
        (self.repo / "basaltwater.json").write_text(json.dumps({"version": 1, "components": [], "publishing": {
            "languages": {"source": "es", "supported": ["en", "es"]}}}))
        es = self.publisher.draft("game", "es", "Actualización", "¡Ya está disponible!")
        en = self.publisher.draft("game", "en", "Update", "Now available!", source=es["id"])
        self.approve(en)
        self.assertEqual(self.publisher.export(en["id"])["language"], "en")
