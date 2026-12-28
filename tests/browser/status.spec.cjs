'use strict';

const {createHash} = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {execFileSync, spawn} = require('node:child_process');
const modulePath = process.env.BASALTW_PLAYWRIGHT_MODULE;
const {test: base, expect} = require(require(path.join(modulePath, 'package.json')).name === '@playwright/test' ? modulePath : path.join(modulePath, 'test'));
const fixture = JSON.parse(fs.readFileSync(process.env.BASALTW_BROWSER_FIXTURE, 'utf8'));
const origin = fixture.urls.panel;

async function reloadSection(page, name, anchor) {
  const [response] = await Promise.all([
    page.waitForResponse(r => r.request().isNavigationRequest() && new URL(r.url()).pathname === '/', {timeout: 10000}),
    page.getByRole('button', {name, exact: true}).click(),
  ]);
  expect(response.status()).toBe(200);
  await expect(page).toHaveURL(new RegExp('#' + anchor + '$'));
  await expect(page.locator('#' + anchor)).toBeInViewport();
}
const api = origin + '/api/panel/v1/';

function publishingFragment(caseName, posted, query = '') {
  // Use the production renderer with the disposable TLS panel's CSP and script.
  return execFileSync(process.env.BASALTW_BROWSER_PYTHON, ['-c', `
from pathlib import Path
from io import BytesIO
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch
from common.service_tools.web_panel_credentials import render_credentials, render_github_login
from common.service_tools.web_panel_features import PanelFeatures
from common.service_tools.web_panel_publishing import publishing_action, publishing_save_feedback, render_build_jobs, render_publishing, render_publishing_account_status
from common.service_tools.web_panel_publishing_navigation import parse_query
from common.service_tools import web_panel_publishing_github as github_project
from common.service_tools import web_panel_publishing_import as importer
from common.service_tools.web_panel_publishing_releases import render_releases
from common.service_tools.web_panel_publishing_rollouts import render_rollout, render_status, render_track_releases
from common.service_tools.web_panel_service import _PAGE_STYLE
from lib.publishing.workflow import Publishing
from lib.publishing.artifacts import complete_record
from lib.publishing.auth import login_view
from lib.publishing.build_status import project_build_sources
from lib.publishing.github import GitHubSignInRequired
from lib.publishing.itch import work_check
from lib.publishing.preparation import queue_preparation, work_preparations
from lib.publishing.rollouts import allow_rollout_itch_retry, approve_rollout, check_rollout_channel, confirm_steam, github_group, import_github_group, link_github_destination, restore_rollout_archive, review_token, rollout_details, save_group, save_track, start_rollout
from lib.publishing.store import digest
from lib.publishing.steam import prepare_beta, refresh_branches, set_api_key_from_panel
from lib.publishing.worker import work
from tempfile import TemporaryDirectory
from tests.test_publishing_github_ci import archive_bytes, release
from urllib.parse import parse_qsl
from zipfile import ZipFile, ZipInfo

mode = sys.argv[1]
selection = parse_query(sys.argv[2])
with TemporaryDirectory() as directory:
    publisher = Publishing(directory)
    state = SimpleNamespace(publishing=publisher, csrf_token="fixture",
        manifest={"username": "operator"}, publishing_auth=SimpleNamespace(views=lambda: []),
        publishing_build_status=SimpleNamespace(readings=lambda: {}, request=lambda sources: None),
        credential_transport_available=lambda: True, navigation=lambda _: [],
        features=lambda: PanelFeatures(tools=frozenset({"butler", "steamcmd", "git", "gh"})))
    providers = [{"provider": service, "installed": True,
                  "local_session": "present-unverified" if mode == "done" else "absent"}
                 for service in ("steamcmd", "butler")]
    with patch.object(publisher, "_tools", return_value=providers):
        if mode.startswith("rollout-"):
            state.publishing_auth = SimpleNamespace(views=lambda: [])
            fields = dict(parse_qsl(sys.stdin.read(), keep_blank_values=True))
            with patch.object(publisher.store, "new_id", return_value="example-group"):
                group = save_group(publisher, "Example Game", "")
            for key, service, target in (("steam", "steamcmd", "123"), ("qa", "butler", "owner/game:test"),
                                         ("web", "butler", "owner/game:web")):
                root = Path(directory) / key
                export = root / "export"
                export.mkdir(parents=True)
                (export / "game.exe").write_text("fixture content")
                fields_for_steam = {"depot": "124", "username": "operator"} if key == "steam" else {}
                project = publisher.save_project(key, str(root), service, target, **fields_for_steam)
                complete_record(str(root), "export", "v1", project["record"])
            if mode == "rollout-project":
                print(render_publishing(state, _PAGE_STYLE, **selection))
            elif mode == "rollout-track" and not fields.get("branch"):
                fields.pop("csrf")
                try:
                    publishing_action(state, "track-save", fields)
                except ValueError as exc:
                    print(render_publishing(state, _PAGE_STYLE, **publishing_save_feedback("track-save", fields, exc)))
            else:
                track = save_track(publisher, group["id"], fields.get("name", "Testing"),
                                   fields.get("steam", "steam"), fields.get("branch", "testing"), [fields.get("itch", "qa")])
                if mode == "rollout-track":
                    print(render_publishing(state, _PAGE_STYLE, view="project", group_id=group["id"]))
                else:
                    tools = state.features().tools
                    rollout = start_rollout(publisher, track["id"], digest(track), fields.get("version", "v1"), tools)
                    if mode != "rollout-preparing":
                        work_preparations(publisher)
                    if mode == "rollout-reconcile":
                        previous = publisher.upload(publisher.prepare("qa")["id"], principal="operator")
                        with publisher.store.transaction() as db:
                            publisher.store.put(db, "runs", {**previous, "state": "unknown"})
                    if mode.startswith("rollout-archive-"):
                        details = rollout_details(publisher, rollout["id"])
                        artifact = next(item["artifact"] for item in details["members"] if item["member"]["project"] == "qa")
                        artifact.update(source={"kind": "github", "repository": "owner/game", "tag": "v1", "asset": "game.zip"},
                                        archive_storage={"id": artifact["id"]}, archive_needs_restore=True)
                        with publisher.store.transaction() as db:
                            publisher.store.put(db, "artifacts", artifact)
                        if mode == "rollout-archive-queued":
                            restore_rollout_archive(publisher, rollout["id"], artifact["id"])
                    if mode in {"rollout-uploading", "rollout-processing", "rollout-checking", "rollout-steam", "rollout-recorded",
                                "rollout-itch-failed", "rollout-itch-retry"}:
                        details = rollout_details(publisher, rollout["id"])
                        approved = approve_rollout(publisher, rollout["id"], review_token(details), "operator", tools)
                        if mode != "rollout-uploading":
                            with publisher.store.transaction() as db:
                                for member in approved["members"]:
                                    run = publisher.store.get(db, "runs", member["run"])
                                    run.update(state="uploaded", receipt="456")
                                    if member["provider"] == "butler":
                                        run.update(itch_check={"state": "observed", "automatic_ended": True},
                                                   itch_observation={"result": "processing", "head_build_id": "455"})
                                    publisher.store.put(db, "runs", run)
                    if mode in {"rollout-itch-failed", "rollout-itch-retry"}:
                        check_rollout_channel(publisher, rollout["id"], "qa", tools)
                        with patch("lib.publishing.itch._observe", return_value={"state": "observed", "result": "failed",
                                                                                "head_build_id": "455"}):
                            work_check(publisher)
                        if mode == "rollout-itch-retry":
                            itch = next(item["run"] for item in rollout_details(publisher, rollout["id"])["members"]
                                        if item["member"]["provider"] == "butler")
                            allow_rollout_itch_retry(publisher, rollout["id"], itch["id"], str(itch["itch_observation"]["at"]), "operator")
                    if mode in {"rollout-checking", "rollout-steam", "rollout-recorded"}:
                        check_rollout_channel(publisher, rollout["id"], fields.get("destination", "qa"), tools)
                    if mode in {"rollout-steam", "rollout-recorded"}:
                        with patch("lib.publishing.itch._observe", return_value={"state": "observed", "result": "current",
                                                                                "head_build_id": "456"}):
                            work_check(publisher)
                    if mode == "rollout-recorded":
                        confirm_steam(publisher, rollout["id"], fields["build_id"], "operator")
                    details = rollout_details(publisher, rollout["id"])
                    if mode in {"rollout-ready", "rollout-processing", "rollout-steam"}:
                        print(render_status(state, details, secure=True))
                    else:
                        print(render_rollout(state, _PAGE_STYLE, details, secure=True))
        elif mode.startswith("standalone-"):
            publisher.save_project("scratch", "", "butler", "studio/scratch:web", github_repository="studio/game", title="Scratch")
            if mode != "standalone-view":
                fields = dict(parse_qsl(sys.stdin.read(), keep_blank_values=True))
                fields.pop("csrf")
                publishing_action(state, "destination-" + mode.removeprefix("standalone-"), fields)
            print(render_publishing(state, _PAGE_STYLE, **selection))
        elif mode in {"notification-start", "notification-done"}:
            with patch.object(publisher.store, "new_id", return_value="example-group"):
                group = import_github_group(publisher, "example/game", 42, False)
            link_github_destination(publisher, group["id"], "butler", "Default", "",
                                    storefront_target="owner/game:web", asset="web.zip")
            done = mode == "notification-done"
            with publisher.store.transaction() as db:
                publisher.store.put(db, "publishing_watches", {"id": group["id"], "next_at": 3600 if done else 0,
                                    "checked": 123, "enabled": False, "tag": "v2" if done else ""})
            print(render_publishing(state, _PAGE_STYLE, view="project", group_id=group["id"], workflow_only=done))
        elif mode == "testing-track":
            with patch.object(publisher.store, "new_id", return_value="moonrise"):
                group = save_group(publisher, "Moonrise", "")
            publisher.save_project("windows", "", "butler", "studio/moonrise:windows", github_repository="studio/moonrise",
                                   github_asset="windows-{tag}.zip")
            publisher.save_project("steam", "", "steamcmd", "101", username="builder", depot="102",
                                   github_repository="studio/moonrise", github_asset="windows-{tag}.zip")
            with patch.object(publisher.store, "new_id", side_effect=["live", "live-revision"]):
                save_track(publisher, group["id"], "Default", "steam", "default", ["windows"])
            fields = dict(parse_qsl(sys.stdin.read(), keep_blank_values=True))
            fields.pop("csrf", None)
            selection = {"view": "project", "group_id": group["id"]}
            if fields:
                try:
                    publishing_action(state, "track-testing", fields)
                except ValueError as exc:
                    selection = publishing_save_feedback("track-testing", fields, exc)
            print(render_publishing(state, _PAGE_STYLE, **selection))
        elif mode == "destination-save":
            fields = dict(parse_qsl(sys.stdin.read(), keep_blank_values=True))
            fields.pop("csrf")
            try:
                publishing_action(state, "project", fields)
            except ValueError as exc:
                print(render_publishing(state, _PAGE_STYLE, **publishing_save_feedback("project", fields, exc)))
            else:
                print(render_publishing(state, _PAGE_STYLE, view="destination", destination_id=fields["id"]))
        elif mode in {"steam-switches", "steam-switching", "steam-switch-failed", "release-project", "release-promote", "release-activity", "release-replaced",
                      "testing-only", "testing-replaced", "testing-restart", "testing-newer", "default-changed", "default-finished", "default-past",
                      "testing-checking", "testing-check-failed", "browser-project", "browser-review", "browser-confirmed", "browser-update"}:
            from common.service_tools import web_panel_publishing_workflow as workflow
            from tests.test_publishing_release_workflow import ReleaseWorkflowTests, release_fixture
            fixture = ReleaseWorkflowTests()
            try:
                fixture.setUp()
                state.publishing = fixture.manager
                if mode.startswith("browser-"):
                    # Keep upload anchors stable across independently rendered pages.
                    fixture.enterContext(patch.object(fixture.manager.store, "new_id",
                                                      side_effect=(f"record-{i}" for i in range(100))))
                if mode == "testing-only":
                    fixture.version_plan()
                    fixture.release = release_fixture(tag="v1.3.0")
                preview = fixture.preview("full") if mode == "testing-only" else fixture.preview()
                workspace = workflow.start_release(fixture.manager, preview, preview["id"], fixture.tools, stage="testing")
                fixture.prepare(workspace)
                fixture.approve(workspace)
                with fixture.manager.store.transaction() as db:
                    for index, run in enumerate(fixture.manager.store.records(db, "runs"), 1):
                        fixture.manager.store.put(db, "runs", {**run, "state": "uploaded", "receipt": str(index),
                                                               "itch_observation": {"result": "current", "at": run["created"]}})
                with patch.object(workflow, "api_key_saved", return_value=True):
                    if mode in {"steam-switching", "steam-switch-failed"}:
                        with fixture.manager.store.transaction() as db:
                            for rollout in fixture.manager.store.records(db, "rollouts"):
                                rollout.update({"switches": {"testing": {"by": "operator", "at": 1}}} if mode == "steam-switching" else
                                               {"switch_errors": {"testing": "This app has no testing branch. Create it in Steamworks, then try again."}})
                                fixture.manager.store.put(db, "rollouts", rollout)
                    elif mode not in {"steam-switches", "testing-replaced", "testing-restart"}:
                        fixture.finish(workspace)
                    if mode in {"release-project", "release-promote", "release-activity", "browser-confirmed", "browser-update",
                                "testing-checking", "testing-check-failed"}:
                        web = next(row for row in fixture.records("runs") if row["project_config"]["target"].endswith(":demo-web"))
                        publishing_action(state, "itch-browser-play", {"run":web["id"], "confirmation":"yes"})
                        if mode.startswith("testing-check"):
                            with fixture.manager.store.transaction() as db:
                                for run in fixture.manager.store.records(db, "runs"):
                                    if run["project_config"]["provider"] != "butler":
                                        continue
                                    if mode == "testing-checking":
                                        run["itch_check"] = {"state": "queued"}
                                    elif run["id"] == web["id"]:
                                        run["itch_check"] = {"state": "failed", "message": "Sign in to itch.io in Accounts, then check again."}
                                    fixture.manager.store.put(db, "runs", run)
                        if mode == "browser-update":
                            with fixture.manager.store.transaction() as db:
                                prior, = fixture.manager.store.records(db, "browser_play")
                                fixture.manager.store.put(db, "browser_play", {**prior, "run": "previous", "version": "v1.1"})
                                fixture.manager.store.put(db, "runs", {**web, "itch_observation": {}})
                    if mode == "default-changed":
                        with fixture.manager.store.transaction() as db:
                            track = fixture.manager.store.get(db, "publishing_tracks", preview["plan"]["live"][0]["track"])
                            destination = fixture.manager.store.get(db, "projects", track["destinations"][-1])
                            fixture.manager.store.put(db, "projects", {**destination, "github_asset": "another.zip"})
                    if mode in {"release-replaced", "default-finished", "default-past"}:
                        fixture.publish(workspace, "live")
                    if mode in {"testing-newer", "default-past"}:
                        with fixture.manager.store.transaction() as db:
                            target = "studio/game:demo-web" if mode == "default-past" else "studio/game-test:demo-web"
                            upload = next(r for r in fixture.manager.store.records(db, "runs")
                                          if r["project_config"]["target"] == target)
                            fixture.manager.store.put(db, "runs", {**upload, "id": "newer", "receipt": "789",
                                                                  "created": upload["created"] + 1})
                    if mode in {"release-replaced", "testing-replaced", "testing-restart"}:
                        run = next(item["run"] for item in fixture.read(workspace)["current"][0]["members"]
                                   if item["member"]["provider"] == "butler")
                        with fixture.manager.store.transaction() as db:
                            run["itch_observation"] = {"result": "not-reported", "head_build_id": "789"}
                            fixture.manager.store.put(db, "runs", run)
                    if mode in {"release-replaced", "testing-restart"}:
                        with patch.object(workflow, "release_catalog", return_value=[fixture.release]):
                            print(workflow.render_picker(state, _PAGE_STYLE, fixture.group["id"]))
                    elif mode in {"release-project", "release-activity", "browser-project"}:
                        print(render_publishing(state, _PAGE_STYLE, group_id=fixture.group["id"],
                                                view="activity" if mode == "release-activity" else "project"))
                    else:
                        print(workflow.render_workspace(state, _PAGE_STYLE, fixture.group["id"], workspace["id"]))
            finally:
                fixture.doCleanups()
        elif mode.startswith("one-click-"):
            from common.service_tools import web_panel_publishing_workflow as workflow
            from tests.test_publishing_release_workflow import ReleaseWorkflowTests, upload_prepared
            fixture = ReleaseWorkflowTests()
            try:
                fixture.setUp()
                state.publishing = fixture.manager
                if mode == "one-click-picker":
                    with patch.object(workflow, "release_catalog", return_value=[fixture.release]):
                        print(workflow.render_picker(state, _PAGE_STYLE, fixture.group["id"]))
                else:
                    workspace = fixture.one_click("testing")
                    if mode == "one-click-uploading":
                        fixture.prepare(workspace)
                        upload_prepared(fixture.manager)
                    print(workflow.render_workspace(state, _PAGE_STYLE, fixture.group["id"], workspace["id"]))
            finally:
                fixture.doCleanups()
        elif mode.startswith("combined-"):
            from common.service_tools import web_panel_publishing_workflow as workflow
            from common.service_tools import web_panel_publishing_quick_setup as setup
            from lib.publishing.github import RepositoryFileMissing
            from tests.test_publishing_release_workflow import release_fixture
            fields = dict(parse_qsl(sys.stdin.read(), keep_blank_values=True))
            fields.pop("csrf", None)
            with patch.object(publisher.store, "new_id", return_value="fixture-project"):
                group = import_github_group(publisher, "Studio/Game", 42, True)
            catalog = [release_fixture(tag=tag) for tag in ("v2.0", "v1.2.3")]
            with (patch.object(setup, "release_catalog", return_value=catalog),
                  patch.object(setup, "read_plan", side_effect=RepositoryFileMissing("No plan")),
                  patch.object(workflow, "release_catalog", return_value=catalog)):
                if mode == "combined-setup":
                    print(github_project.action(state, _PAGE_STYLE, fields)[0])
                else:
                    tracks = setup._tracks({"itch_live": "studio/game", "itch_test": "studio/game-test",
                        "role_windows": "game-windows.zip", "role_demo-web": "game-demo-web.zip"}, catalog[0][0], catalog[0][2])
                    token = setup.review_plan(publisher, group, tracks, state.features().tools)
                    setup.review_plan(publisher, group, tracks, state.features().tools, expected=token)
                    print(workflow.render_picker(state, _PAGE_STYLE, group["id"], **fields))
        elif mode.startswith("github-project-"):
            state.publishing_auth = SimpleNamespace(views=lambda: [])
            original_id = publisher.store.new_id
            if mode == "github-project-import":
                print(github_project.render_import(state, _PAGE_STYLE))
            else:
                publisher.store.new_id = lambda: "fixture-project"
                group = import_github_group(publisher, "owner/snake-game", 42, True)
                publisher.store.new_id = original_id
                track_release = mode.startswith("github-project-track-")
                if mode in {"github-project-linked", "github-project-steamcmd-track", "github-project-butler-track",
                            "github-project-steamcmd-new-track", "github-project-managed"} or track_release:
                    publisher.store.new_id = iter(("fixture-web", "fixture-default", "fixture-revision")).__next__
                    archive = "" if mode == "github-project-managed" else "snake-web-{tag}.zip"
                    link_github_destination(publisher, group["id"], "butler", "Default", "",
                                            storefront_target="owner/snake:web", asset=archive)
                    publisher.store.new_id = original_id
                if mode == "github-project-managed":
                    import_github_group(publisher, "owner/another-game", 43, False)
                    publisher.save_project("space", "", "steamcmd", "123", depot="124", username="publisher",
                                           extra_depots="125", github_repository="owner/space")
                    link_github_destination(publisher, group["id"], "butler", "Testing", "",
                                            storefront_target="owner/snake:web-testing", asset="snake-test-{tag}.zip")
                if mode in {"github-project-saved", "github-project-linked", "github-project-managed"}:
                    fields = selection or ({} if mode == "github-project-managed" else {"view": "project", "group_id": group["id"]})
                    print(render_publishing(state, _PAGE_STYLE, **fields))
                elif track_release:
                    fields = dict(parse_qsl(sys.stdin.read(), keep_blank_values=True))
                    payload = archive_bytes("fixture")
                    ready = release(payload, asset="snake-web-v1.2.3.zip")
                    if mode in {"github-project-track-handoff", "github-project-track-handoff-existing"}:
                        testing = link_github_destination(publisher, group["id"], "butler", "Testing", "",
                                                          storefront_target="owner/snake:web-testing", asset="snake-web-{tag}.zip")
                        tools = state.features().tools
                        rollout = start_rollout(publisher, testing["id"], digest(testing), "v1.2.3", tools)
                        with (
                            patch("lib.publishing.github._metadata", return_value=ready),
                            patch("lib.publishing.github._release_token", return_value=""),
                            patch("lib.publishing.preparation.release_provenance", return_value={}),
                            patch("lib.publishing.preparation.download_release",
                                  side_effect=lambda source, token, output: output.write_bytes(payload)),
                        ):
                            work_preparations(publisher)
                        details = rollout_details(publisher, rollout["id"])
                        approved = approve_rollout(publisher, rollout["id"], review_token(details), "operator", tools)
                        with publisher.store.transaction() as db:
                            run = publisher.store.get(db, "runs", approved["members"][0]["run"])
                            publisher.store.put(db, "runs", {**run, "state": "uploaded", "receipt": "456",
                                                             "itch_observation": {"result": "current"}})
                        if mode == "github-project-track-handoff-existing":
                            with publisher.store.transaction() as db:
                                default = publisher.store.get(db, "publishing_tracks", "fixture-default")
                            start_rollout(publisher, default["id"], digest(default), "v1.2.3", tools)
                        print(render_rollout(state, _PAGE_STYLE, rollout_details(publisher, rollout["id"]), secure=True))
                    elif mode in {"github-project-track-resume", "github-project-track-resumed"}:
                        with publisher.store.transaction() as db:
                            track = publisher.store.get(db, "publishing_tracks", fields["track"])
                        rollout = start_rollout(publisher, track["id"], digest(track), fields["tag"], state.features().tools)
                        if mode == "github-project-track-resumed":
                            print(render_rollout(state, _PAGE_STYLE, rollout_details(publisher, rollout["id"]), secure=True))
                        else:
                            with patch("lib.publishing.github._metadata", side_effect=AssertionError("Local resume should be offline")):
                                print(render_track_releases(state, _PAGE_STYLE, track["id"], tag=fields["tag"]))
                    elif mode in {"github-project-track-releases", "github-project-track-rejected"}:
                        incomplete = {"tag_name": "v2.0.0-rc.1", "draft": False, "prerelease": True, "assets": []}
                        tag = fields.get("tag", "")
                        rejected = mode == "github-project-track-rejected"
                        with patch("lib.publishing.github._metadata", return_value=ready if tag else [incomplete, ready],
                                   side_effect=GitHubSignInRequired("GitHub rejected the VM’s login.") if rejected else None), \
                             patch("lib.publishing.github._release_token", return_value="fixture-token"):
                            print(render_track_releases(state, _PAGE_STYLE, fields["track"], tag=tag))
                    else:
                        rollout = start_rollout(publisher, fields["track"], fields["revision"], fields["version"],
                                                state.features().tools, source_revision=fields["source_revision"])
                        print(render_rollout(state, _PAGE_STYLE, rollout_details(publisher, rollout["id"]), secure=True))
                elif posted := dict(parse_qsl(sys.stdin.read(), keep_blank_values=True)):
                    posted.pop("csrf", None)
                    with patch.object(github_project, "release_choices", return_value=("v1.2.3", ["snake-web-v1.2.3.zip"])):
                        content, _ = github_project.action(state, _PAGE_STYLE, posted)
                    print(content)
                else:
                    service = mode.removeprefix("github-project-")
                    track_id = "fixture-default" if service in {"steamcmd-track", "butler-track"} else ""
                    service = service.removesuffix("-new-track").removesuffix("-track")
                    print(github_project.render_setup(state, _PAGE_STYLE, group["id"], service, track_id))
        elif mode.startswith("github-login-"):
            phase = mode.removeprefix("github-login-")
            state.manifest = {"username": "publisher", "host": "publisher.example.test"}
            state.git_settings = SimpleNamespace(
                github_login=SimpleNamespace(snapshot=lambda: ({"saved": "idle", "checking": "verifying"}.get(phase, phase),
                    {"authorize": "ABCD-1234", "complete": "fixture-user"}.get(phase, ""))),
                github_snapshot=lambda: {"github_user": "fixture-user" if phase != "idle" else ""},
                snapshot=lambda: {"available": True, "name": "", "email": "", "git_error": "",
                                  "github_error": "", "github_present": phase in {"saved", "checking"},
                                  "github_user": "fixture-user" if phase in {"saved", "checking"} else ""})
            if phase in {"idle", "waiting", "saved", "checking"}:
                print(render_credentials(state, _PAGE_STYLE, {}, github_sign_in=True))
            else:
                print(render_github_login(state))
        elif mode == "import":
            posted = dict(parse_qsl(sys.stdin.read(), keep_blank_values=True))
            posted.pop("csrf", None)
            publisher.save_project("snake", "", "butler", "owner/snake:linux", github_repository="owner/snake")
            with patch.object(importer, "list_itch_games", return_value=[
                     {"title": "A Simple Snake Game", "game": "owner/snake", "unpublished": False}]), \
                 patch.object(importer, "list_channels", return_value=[
                     {"name": "web", "head": {"id": 21, "version": "1.0", "state": "completed"}},
                     {"name": "linux"}]), \
                 patch.object(importer, "release_choices", return_value=("v1.2.3", ["snake-v1.2.3-web.zip", "snake-linux.tar.gz"])):
                content, _ = importer.import_action(state, posted) if posted else (None, "")
            print(importer.render_import(state, _PAGE_STYLE, content))
        elif mode.startswith("itch-release-flow"):
            group = import_github_group(publisher, "owner/snake", 42, False)
            with patch.object(publisher.store, "new_id", side_effect=["fixture-web", "fixture-testing", "fixture-revision"]):
                track = link_github_destination(publisher, group["id"], "butler", "Testing", "", storefront_target="owner/snake:web-test")
            archive_bytes_buffer = BytesIO()
            with ZipFile(archive_bytes_buffer, "w") as archive:
                archive.writestr(ZipInfo("index.html"), "Fixture snake build")
            payload = archive_bytes_buffer.getvalue()
            metadata = release(payload, tag="v1.2.3", asset="snake-web-v1.2.3.zip")
            fields = dict(parse_qsl(sys.stdin.read(), keep_blank_values=True))
            fields.pop("csrf", None)
            if mode.endswith("-project"):
                print(render_publishing(state, _PAGE_STYLE, view="project", group_id=group["id"]))
            elif mode.endswith("-picker"):
                with patch("lib.publishing.github._metadata", return_value=[metadata]):
                    print(render_releases(state, _PAGE_STYLE, fields["project"], track_id=fields["track"]))
            else:
                with patch.object(publisher.store, "new_id", return_value="fixture-preparation"), patch.object(publisher, "start_worker"):
                    publishing_action(state, "prepare", fields)
                if mode.endswith("-ready"):
                    with (
                        patch("lib.publishing.github._metadata", return_value=metadata),
                        patch("lib.publishing.preparation.release_provenance", return_value={}),
                        patch("lib.publishing.preparation.download_release", side_effect=lambda source, token, output: output.write_bytes(payload)),
                    ):
                        work_preparations(publisher)
                assert publisher.status()["runs"] == []
                print(render_publishing(state, _PAGE_STYLE, preparation_id="fixture-preparation", workflow_only=mode.endswith("-ready")))
        elif mode.startswith("release-picker"):
            multi = "-multi-" in mode
            if multi:
                publisher.save_project("web", "", "steamcmd", "123", depot="124", username="publisher",
                                       extra_depots="125", github_repository="example/game",
                                       github_depot_assets="124=game-{tag}.zip\\n125=game-linux.tar.gz")
            else:
                publisher.save_project("web", "", "butler", "example/game:web",
                                       github_repository="example/game", github_asset="game-{tag}.zip")
            state.publishing_auth = SimpleNamespace(views=lambda: [])
            listed = [{"tag_name": "v2-rc1", "draft": False, "prerelease": True, "assets": [
                {"name": "game-v2-rc1.zip", "state": "uploaded", "id": 42, "size": 4567, "digest": "sha256:" + "a" * 64}]}]
            if multi:
                listed[0]["assets"].append({"name": "game-linux.tar.gz", "state": "uploaded", "id": 43,
                                            "size": 9876, "digest": "sha256:" + "b" * 64})
            if mode.endswith("-start"):
                print(render_publishing(state, _PAGE_STYLE, **(selection or {"view": "destination", "destination_id": "web"})))
            else:
                outcome = OSError() if mode == "release-picker-failed" else None
                specific = mode.endswith("-specific")
                with patch("lib.publishing.github._metadata", return_value=listed[0] if specific else listed, side_effect=outcome):
                    print(render_releases(state, _PAGE_STYLE, "web", tag="v2-rc1" if specific else ""))
        elif mode.startswith(("itch-preview", "steam-preview")):
            steam = mode.startswith("steam-preview")
            root = Path(directory) / "project"
            export = root / "export"
            export.mkdir(parents=True)
            (export / "game.exe").write_text("fixture content")
            steam_fields = {"depot": "124", "username": "publisher"} if steam else {}
            project = publisher.save_project("web", "", "steamcmd" if steam else "butler",
                                             "123" if steam else "example/game:web", build_root=str(root), **steam_fields)
            complete_record(str(root), "export", "v2", project["record"])
            with patch.object(publisher.store, "new_id", return_value="build-fixture"):
                artifact = publisher.prepare(project["id"])
            if steam:
                artifact["steam_preview"] = {"state": "queued"} if mode.endswith("-start") else {
                    "state": "verified", "finished": time.time()}
            else:
                artifact["itch_preview"] = {"state": "queued"} if mode.endswith("-start") else {
                    "state": "observed", "parent": 42, "counts": {"new": 0, "modified": 1, "deleted": 0, "same": 0},
                    "examples": {"modified": ["game.exe"]}, "finished": time.time()}
            with publisher.store.transaction() as db:
                publisher.store.put(db, "artifacts", artifact)
            state.publishing_auth = SimpleNamespace(views=lambda: [])
            print(render_publishing(state, _PAGE_STYLE, artifact_id="build-fixture", workflow_only=mode.endswith("-done")))
        elif mode.startswith("build-jobs"):
            project = publisher.save_project("example", "", "butler", "example/game:web",
                                             github_repository="example/game", github_workflow="release.yml")
            source = project_build_sources(project)[0]
            now = time.time()
            state.publishing_auth = SimpleNamespace(views=lambda: [])
            if mode != "build-jobs-start":
                state.publishing_build_status.readings = lambda: {source: {
                    "checked": now, "observed": now, "error": "", "data": {"runs": [{
                        "name": "Release build", "ref": "v2", "number": 42, "updated": now,
                        "state": "in_progress" if mode == "build-jobs-running" else "success",
                        "url": "https://github.com/example/game/actions/runs/42"}]}}}
            print(render_publishing(state, _PAGE_STYLE, **selection) if mode == "build-jobs-start" else render_build_jobs(state))
        elif mode == "writing":
            publisher.save_project("demo", "", "butler", "example/demo:web", github_repository="example/demo")
            fields = dict(parse_qsl(sys.stdin.read(), keep_blank_values=True))
            feedback = {}
            if fields:
                fields.pop("csrf")
                try:
                    publishing_action(state, "draft", fields)
                except ValueError as exc:
                    feedback = publishing_save_feedback("draft", fields, exc)
            print(render_publishing(state, _PAGE_STYLE, **(feedback or {"view": "writing"})))
        elif mode.startswith("schedule-"):
            root = Path(directory) / "project"
            export = root / "export"
            export.mkdir(parents=True)
            (export / "game.exe").write_text("fixture content")
            project = publisher.save_project("web", "", "butler", "example/game:web", build_root=str(root))
            complete_record(str(root), "export", "v2", project["record"])
            with patch.object(publisher.store, "new_id", side_effect=["job-fixture", "scheduled-build"]):
                job = publisher.schedule(project["id"], 60)
                if mode in {"schedule-done", "schedule-review"}:
                    publisher.tick()
                elif mode == "schedule-idle":
                    with publisher.store.transaction() as db:
                        publisher.store.put(db, "jobs", {**job, "last_error": "Waiting for the next completed build."})
            state.publishing_auth = SimpleNamespace(views=lambda: [])
            print(render_publishing(state, _PAGE_STYLE, **selection, workflow_only=mode in {"schedule-idle", "schedule-done"}))
        elif mode.startswith("upload-"):
            root = Path(directory) / "project"
            export = root / "export"
            export.mkdir(parents=True)
            (export / "game.exe").write_text("fixture content")
            project = publisher.save_project("web", "", "butler", "example/game:web", build_root=str(root))
            complete_record(str(root), "export", "v2", project["record"])
            with patch.object(publisher.store, "new_id", side_effect=["build-fixture", "upload-fixture"]):
                build = publisher.prepare(project["id"])
                if mode not in {"upload-ready", "upload-accounts"}:
                    run = publisher.upload(build["id"], principal="operator")
                    if mode in {"upload-done", "upload-review"}:
                        with publisher.store.transaction() as db:
                            publisher.store.put(db, "runs", {**run, "state": "uploaded", "receipt": "42"})
                    elif mode == "upload-needs-login":
                        with patch("lib.publishing.worker.executable", return_value="/fake/butler"):
                            work(publisher, queue="dispatch")
            if mode == "upload-review" and selection.get("artifact_id") == "repeated-build":
                # Preparing the same version reuses its existing snapshot.
                # Remove it first to check that the upload receipt survives.
                publisher.remove_artifact(build["id"])
                with patch.object(publisher.store, "new_id", return_value="repeated-build"):
                    publisher.prepare(project["id"])
            elif mode == "upload-review" and selection.get("artifact_id") == "new-version":
                complete_record(str(root), "export", "v3", project["record"])
                with patch.object(publisher.store, "new_id", return_value="new-version"):
                    publisher.prepare(project["id"])
            state.publishing_auth = SimpleNamespace(views=lambda: [])
            options = selection or ({"artifact_id": "build-fixture"} if mode == "upload-ready" else {"run_id": "upload-fixture"})
            print(render_publishing(state, _PAGE_STYLE, workflow_only=mode == "upload-done", **options))
        elif mode.startswith("workflow"):
            publisher.save_project("example", "", "butler", "example/game:web", github_repository="example/game")
            with patch.object(publisher.store, "new_id", return_value="preparation-fixture"):
                request = queue_preparation(publisher, "example", tag="v1", asset="game.zip", archive_pin="a" * 64,
                                            expected_revision=publisher.status()["projects"][0]["revision"])
            run = {"id": "run-fixture", "state": "unknown", "created": 1, "build_id": "1.0",
                   "project": "example", "project_config": {"provider": "butler", "target": "example/game:web"},
                   "operation": "upload", "artifact": "build-fixture", "itch_assigned_build_id": "42",
                   "itch_check": {"state": "queued"}}
            if mode == "workflow-done":
                run.update(itch_check={"state": "observed"},
                           itch_observation={"result": "current", "head_build_id": "42", "at": 1})
                with publisher.store.transaction() as db:
                    publisher.store.put(db, "preparations", {**request, "state": "failed",
                                                           "message": "Example preparation result",
                                                           "retry_source": request["source"]})
            with publisher.store.transaction() as db:
                publisher.store.put(db, "runs", run)
            state.publishing_auth = SimpleNamespace(views=lambda: [])
            print(render_publishing(state, "", view="history", workflow_only=mode != "workflow-start"))
        elif mode.startswith("steam-beta") or mode == "github-release-overview":
            project = publisher.save_project("example", "", "steamcmd", "123", depot="124", username="publisher",
                                             github_repository="example/game")
            set_api_key_from_panel(publisher, "a" * 32)
            run = {"id": "steam-upload", "state": "uploaded", "created": 1, "build_id": "v2", "receipt": "456",
                   "project": "example", "project_config": project, "operation": "upload", "artifact": "example-build"}
            if mode == "github-release-overview":
                run["source"] = {"kind": "github-depots", "repository": "example/game", "tag": "v2", "depots": {}}
                web = publisher.save_project("web", "", "butler", "example/game:web", github_repository="example/game")
            with publisher.store.transaction() as db:
                publisher.store.put(db, "runs", run)
                if mode == "github-release-overview":
                    publisher.store.put(db, "runs", {**run, "id": "itch-upload", "project": "web", "created": 2,
                        "source": {"kind": "github", "repository": "Example/Game", "tag": "v2", "asset": "web.zip"},
                        "project_config": web, "receipt": "42",
                        "itch_observation": {"result": "current", "head_build_id": "42", "at": 3}})
            branch_response = {"betas": {"public": {"buildid": 100}, "qa": {"buildid": 200, "reqpassword": True}}}
            with patch("lib.publishing.steam.request", side_effect=[branch_response, {"builds": [{"buildid": 456}]}, branch_response]), \
                 patch.object(publisher.store, "new_id", return_value="steam-promotion"):
                if mode != "steam-beta-start":
                    refresh_branches(publisher, run["id"])
                if mode in ("steam-beta-review", "steam-beta-expired", "github-release-overview"):
                    prepare_beta(publisher, run["id"], "qa")
            if mode == "steam-beta-expired":
                with publisher.store.transaction() as db:
                    review = publisher.store.get(db, "releases", "steam-promotion")
                    publisher.store.put(db, "releases", {**review, "observed_at": 1})
            state.publishing_auth = SimpleNamespace(views=lambda: [])
            options = selection or ({"view": "release-overview"} if mode == "github-release-overview" else
                                    {"view": "releases"} if mode in {"steam-beta-review", "steam-beta-expired"} else
                                    {"view": "history"})
            print(render_publishing(state, _PAGE_STYLE, **options))
        else:
            steam = {"start": "", "password": "Enter password:",
                     "guard": "Enter Steam Guard code", "done": ""}[mode]
            butler = "https://itch.io/user/oauth?client_id=butler\\n" if mode != "start" else ""
            sessions = [{"provider": provider, "id": provider + "-session",
                         "state": "complete" if mode == "done" else "running",
                         **(login_view(output, provider) if mode != "done" else
                            {"message": "Fixture sign-in completed.", "challenge": "none"})}
                        for provider, output in (("steamcmd", steam), ("butler", butler))]
            state.publishing_auth = SimpleNamespace(views=lambda: sessions)
            print(render_publishing(state, "", view="accounts") if mode == "start" else render_publishing_account_status(state))
`, caseName, query], {cwd: path.join(__dirname, '../..'), encoding: 'utf8', input: posted || ''});
}

const test = base.extend({
  scenario: [null, {option: true}],
  development: async ({scenario}, use) => {
    if (!scenario) { await use(null); return; }
    const server = spawn(process.env.BASALTW_BROWSER_PYTHON, [path.join(__dirname, '../../scripts/panel_dev.py'),
      '--port', '0', '--https', '--no-refresh', '--no-reload', '--scenario', scenario],
      {cwd: path.join(__dirname, '../..'), stdio: ['ignore', 'pipe', 'pipe']});
    let stdout = '', stderr = '', directory;
    server.stdout.on('data', chunk => { stdout += chunk; });
    server.stderr.on('data', chunk => { stderr += chunk; });
    const exited = new Promise(resolve => server.once('exit', resolve));
    try {
      await expect.poll(() => {
        directory = stdout.match(/Temporary state: ([^\r\n]+)/)?.[1];
        return !!directory && fs.existsSync(path.join(directory, 'ready.json'));
      }, {timeout: 30000}).toBe(true);
      await use({...JSON.parse(fs.readFileSync(path.join(directory, 'settings.json'))),
        ca: path.join(directory, 'certificates/ca.crt')});
    } finally {
      server.kill('SIGTERM');
      const stopped = await Promise.race([exited.then(() => true), new Promise(resolve => setTimeout(() => resolve(false), 10000))]);
      if (!stopped) server.kill('SIGKILL');
      expect(stopped, 'Development supervisor exits').toBe(true);
      if (directory) expect(fs.existsSync(directory), 'Disposable state removed').toBe(false);
      expect(stderr, 'No development worker failures').toBe('');
    }
  },
  context: async ({playwright, browserName, javaScriptEnabled, development}, use, info) => {
    const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'basaltwater-status-profile-'));
    let context;
    try {
      const profile = path.join(directory, 'profile');
      const trust = browserName === 'firefox' ? profile : path.join(directory, '.pki/nssdb');
      fs.mkdirSync(trust, {recursive: true, mode: 0o700});
      execFileSync('certutil', ['-N', '--empty-password', '-d', `sql:${trust}`]);
      execFileSync('certutil', ['-A', '-d', `sql:${trust}`, '-n', 'Disposable fixture CA', '-t', 'C,,', '-i', fixture.ca]);
      if (development) execFileSync('certutil', ['-A', '-d', `sql:${trust}`, '-n', 'Disposable development CA', '-t', 'C,,', '-i', development.ca]);
      context = await playwright[browserName].launchPersistentContext(profile, {
        headless: true, env: {...process.env, HOME: directory}, chromiumSandbox: true,
        viewport: {width: 1440, height: 900}, javaScriptEnabled,
        httpCredentials: {username: development?.username || fixture.username, password: development?.password || fixture.password},
        ignoreHTTPSErrors: false, firefoxUserPrefs: {'security.enterprise_roots.enabled': false},
      });
      await context.tracing.start({screenshots: true, snapshots: true});
      await info.attach('browser-context', {body: JSON.stringify({engine: browserName,
        browser_version: context.browser().version(), playwright_version: require(path.join(modulePath, 'package.json')).version}), contentType: 'application/json'});
      await use(context);
    } finally {
      if (context) {
        if (info.status !== info.expectedStatus) {
          for (const [index, page] of context.pages().entries()) await page.screenshot({path: info.outputPath(`failure-${index}.png`), fullPage: true}).catch(() => {});
          await context.tracing.stop({path: info.outputPath('trace.zip')});
        } else await context.tracing.stop();
        await context.close();
      }
      fs.rmSync(directory, {recursive: true, force: true});
    }
  },
  errors: [async ({page}, use) => {
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    page.on('console', message => {
      // Deliberately failed API responses are asserted by the status tests.
      if (message.type() === 'error' && !/Failed to load resource|the server responded with a status of|NS_ERROR_NET/.test(message.text())) errors.push(message.text());
    });
    await use(errors);
    expect(errors, 'No script or CSP failures').toEqual([]);
  }, {auto: true}],
});

test.describe('publishing live updates', () => {
  async function openPublishing(page, mode, target) {
    const url = origin + '/publishing' + target.split('#')[0];
    await page.route(url, async route => {
      const response = await page.request.get(origin + '/');
      expect(response.ok()).toBe(true);
      await route.fulfill({headers: response.headers(), body: publishingFragment(mode, '', new URL(url).search.slice(1))});
    });
    await page.goto(origin + '/publishing' + target);
  }

  test('publishing live sign-in shows prompts and keeps a pending Butler response focused', async ({page}) => {
    const url = origin + '/publishing';
    let mode = 'password';
    const statuses = Object.fromEntries(['password', 'guard', 'done'].map(key => [key, publishingFragment(key)]));
    await page.route(url + '/account-status', route => route.fulfill({contentType: 'text/html', body: statuses[mode]}));
    await openPublishing(page, 'start', '?view=accounts');
    await expect(page.getByRole('button', {name: 'Refresh sign-in status'})).toBeHidden();
    await expect(page.getByLabel('Steam password')).toBeVisible();
    const announcement = page.locator('[data-publishing-announcement]');
    await expect(announcement).toContainText('Steam sign-in. ');
    await expect(announcement).toContainText('itch.io sign-in. ');
    const callback = page.getByLabel('Butler callback URL');
    await callback.fill('http://127.0.0.1:226/oauth/callback#fixture');
    const authorize = page.getByRole('link', {name: 'Open itch.io sign-in in a new tab'});
    await expect(authorize).toHaveAttribute('target', '_blank');
    mode = 'guard';
    await expect(page.getByLabel('Steam Guard code')).toBeVisible();
    await expect(callback).toHaveValue('http://127.0.0.1:226/oauth/callback#fixture');
    await expect(callback).toBeFocused();
    mode = 'done';
    await expect(page.getByText('Local session saved', {exact: true})).toHaveCount(2);
    await expect(callback).toHaveCount(0);
    await expect(page.locator('[data-publishing-card="butler-session"]')).toBeFocused();
    const steam = page.locator('#account-steamcmd');
    await steam.getByText('Remove saved session').click();
    await expect(steam).toContainText('Steamworks API key');
    await expect(steam).toContainText('GitHub release schedules continue.');
    expect(page.url()).toBe(url + '?view=accounts');
  });

  test('publishing refresh retains keyboard focus on a disclosure when its status changes', async ({page}) => {
    await page.clock.install();
    await page.clock.pauseAt(new Date(Date.now() + 1000));
    const done = publishingFragment('workflow-done');
    await page.route(origin + '/publishing/workflow-status', route =>
      route.fulfill({contentType: 'text/html', body: done}));
    await openPublishing(page, 'workflow-start', '?view=history');
    const run = page.locator('[data-publishing-card="run-run-fixture"]');
    const summary = run.locator(':scope > summary');
    await summary.focus();
    await summary.press('Enter');
    await expect(run.getByText('itch.io check queued.')).toBeVisible();
    await page.clock.runFor(1001);
    await expect(run.getByText('This is the current processed build on the channel.')).toBeVisible();
    await expect(summary).toBeFocused({timeout: 2000});
    await page.keyboard.press('Enter');
    await expect(run).not.toHaveAttribute('open', '');
  });

  test('publishing live workflow updates results and preserves an open reconciliation form', async ({page}) => {
    const url = origin + '/publishing';
    const done = publishingFragment('workflow-done');
    let complete;
    const pending = new Promise(resolve => { complete = resolve; });
    await page.route(url + '/workflow-status', async route => {
      await pending;
      await route.fulfill({contentType: 'text/html', body: done});
    });
    await openPublishing(page, 'workflow-start', '?view=history');
    const run = page.locator('[data-publishing-card="run-run-fixture"]');
    await run.locator('summary').click();
    await expect(run.getByText('itch.io check queued.')).toBeVisible();
    const evidence = run.getByLabel('BuildID or evidence from provider');
    await evidence.fill('Unsubmitted evidence');
    complete();
    await expect(page.getByText('Build preparations in progress')).toHaveCount(0);
    await expect(run.getByText('This is the current processed build on the channel.')).toBeVisible();
    await expect(evidence).toHaveValue('Unsubmitted evidence');
    await expect(evidence).toBeFocused();
    expect(page.url()).toBe(url + '?view=history');
  });

  test('one click uploads the exact build and its receipt arrives in place', async ({page}) => {
    const url = origin + '/publishing?run=upload-fixture';
    const destination = url + '#run-upload-fixture';
    const pending = publishingFragment('upload-queued');
    const uploaded = publishingFragment('upload-done');
    const response = await page.request.get(origin + '/');
    await page.route(origin + '/actions/publishing/upload', route => {
      const fields = new URLSearchParams(route.request().postData());
      expect(fields.get('artifact')).toBe('build-fixture');
      expect(fields.has('confirmation')).toBe(false);
      return route.fulfill({headers: response.headers(), body: pending});
    });
    await page.route(candidate => candidate.origin + candidate.pathname + candidate.search === url,
      route => route.fulfill({headers: response.headers(), body: pending}));
    let finish;
    const completed = new Promise(resolve => { finish = resolve; });
    await page.route(candidate => candidate.pathname === '/publishing/workflow-status' && candidate.search === '?run=upload-fixture', async route => {
      await completed;
      await route.fulfill({contentType: 'text/html', body: uploaded});
    });
    await openPublishing(page, 'upload-ready', '?build=build-fixture');
    await page.getByRole('button', {name: 'Publish to itch.io'}).click();
    await expect(page).toHaveURL(origin + '/actions/publishing/upload#history');
    await page.goto(destination);
    const run = page.locator('#run-upload-fixture');
    await expect(run.getByRole('heading', {name: 'itch.io upload'})).toBeVisible();
    await expect(run.getByText('Unavailable', {exact: true})).toBeVisible();
    finish();
    await expect(run.getByText('42', {exact: true})).toBeVisible();
    await expect(run.getByRole('button', {name: 'Confirm browser play'})).toBeVisible();
    await page.unroute(origin + '/publishing?build=build-fixture');
    await page.route(origin + '/publishing?build=*', route =>
      route.fulfill({headers: response.headers(), body: publishingFragment('upload-review', '', new URL(route.request().url()).search.slice(1))}));
    await run.getByRole('link', {name: 'Return to the prepared build'}).click();
    const build = page.locator('[data-publishing-card="build-build-fixture"]');
    await expect(build.getByRole('link', {name: 'View upload status'})).toBeVisible();
    await expect(build.getByRole('button', {name: 'Publish to itch.io'})).toHaveCount(0);
    await page.goto(origin + '/publishing?build=new-version');
    const version = page.locator('[data-publishing-card="build-new-version"]');
    await expect(version.getByRole('button', {name: 'Publish to itch.io'})).toBeVisible();
    await expect(version.getByRole('link', {name: 'View upload status'})).toHaveCount(0);
    await page.goto(origin + '/publishing?build=repeated-build');
    const repeated = page.locator('[data-publishing-card="build-repeated-build"]');
    await expect(repeated.getByRole('heading', {name: /v2.*Upload recorded/})).toBeVisible();
    await expect(repeated.getByRole('button', {name: 'Publish to itch.io'})).toHaveCount(0);
    await repeated.getByRole('link', {name: 'View upload status'}).click();
    await expect(page).toHaveURL(destination);
  });

  test('an upload sign-in failure opens the right account and returns to the upload', async ({page}) => {
    const headers = (await page.request.get(origin + '/')).headers();
    await page.route(origin + '/publishing?view=accounts', route =>
      route.fulfill({headers, body: publishingFragment('upload-accounts', '', 'view=accounts')}));
    await page.route(origin + '/publishing?build=build-fixture', route =>
      route.fulfill({headers, body: publishingFragment('upload-ready')}));
    await openPublishing(page, 'upload-needs-login', '?run=upload-fixture#run-upload-fixture');
    const run = page.locator('#run-upload-fixture');
    await expect(run.getByText('Sign in to itch.io before uploading')).toBeVisible();
    await run.getByRole('link', {name: 'Check itch.io sign-in'}).click();
    await expect(page).toHaveURL(origin + '/publishing?view=accounts#account-butler');
    await expect(page.locator('#account-butler').getByRole('button', {name: 'Verify and save key'})).toBeVisible();
    await page.goBack();
    await run.getByRole('link', {name: 'Return to the prepared build'}).click();
    await expect(page.getByRole('button', {name: 'Publish to itch.io'})).toBeVisible();
  });

  test('Butler file comparison updates while keeping focus on the upload', async ({page}) => {
    let finish;
    const pending = new Promise(resolve => { finish = resolve; });
    const done = publishingFragment('itch-preview-done');
    await page.route(origin + '/publishing/workflow-status?build=build-fixture', async route => {
      await pending;
      await route.fulfill({contentType: 'text/html', body: done});
    });
    await openPublishing(page, 'itch-preview-start', '?build=build-fixture');
    const card = page.locator('[data-publishing-card="build-build-fixture"]');
    await expect(card.getByText('Butler comparison queued.')).toBeVisible();
    const upload = card.getByRole('button', {name: 'Publish to itch.io'});
    await upload.focus();
    finish();
    await expect(card.getByText('Compared with channel BuildID 42')).toBeVisible();
    await expect(upload).toBeFocused();
    await card.getByText('Largest changes', {exact: true}).click();
    await expect(card.getByText('game.exe', {exact: true})).toBeVisible();
  });

  test('schedules link to prepared builds and preserve the unsaved interval', async ({page}) => {
    await page.setViewportSize({width: 420, height: 900});
    await page.clock.install();
    await page.clock.pauseAt(new Date(Date.now() + 1000));
    let mode = 'schedule-idle';
    const statuses = Object.fromEntries(['schedule-idle', 'schedule-done'].map(key => [key, publishingFragment(key)]));
    let polls = 0;
    await page.route(origin + '/publishing/workflow-status', route => {
      polls += 1;
      return route.fulfill({contentType: 'text/html', body: statuses[mode]});
    });
    await openPublishing(page, 'schedule-start', '?view=jobs');
    await expect(page.locator('#publishing-activity')).toHaveAttribute('data-active', 'false');
    const job = page.locator('#job-job-fixture');
    await job.getByText('Edit interval', {exact: true}).click();
    const interval = job.getByLabel('Preparation interval (minutes)');
    for (const value of ['4', '43201', '5.5']) {
      await interval.fill(value);
      expect(await interval.evaluate(input => input.validity.valid)).toBe(false);
    }
    await interval.fill('45');
    expect(await interval.evaluate(input => input.validity.valid)).toBe(true);
    await page.clock.runFor(1001);
    await expect.poll(() => polls).toBe(1);
    await expect(job.getByText('Waiting for the next completed build.')).toBeVisible();
    await expect(job.getByRole('link', {name: 'v2'})).toHaveCount(0);
    mode = 'schedule-done';
    await page.clock.runFor(30001);
    const link = job.getByRole('link', {name: 'v2'});
    await expect(link).toBeVisible();
    await expect(interval).toHaveValue('45');
    await expect(interval).toBeFocused();
    const headers = (await page.request.get(origin + '/')).headers();
    await page.route(origin + '/publishing?build=scheduled-build', route =>
      route.fulfill({headers, body: publishingFragment('schedule-review', '', 'build=scheduled-build')}));
    await expect(link).toHaveAttribute('href', '/publishing?build=scheduled-build#build-scheduled-build');
    await link.click();
    const build = page.locator('[data-publishing-card="build-scheduled-build"]');
    await expect(build.getByRole('button', {name: 'Publish to itch.io'})).toBeVisible();
  });

  test('SteamPipe preview updates in place while keeping focus on the upload', async ({page}) => {
    let finish;
    const pending = new Promise(resolve => { finish = resolve; });
    const done = publishingFragment('steam-preview-done');
    await page.route(origin + '/publishing/workflow-status?build=build-fixture', async route => {
      await pending;
      await route.fulfill({contentType: 'text/html', body: done});
    });
    await openPublishing(page, 'steam-preview-start', '?build=build-fixture');
    const card = page.locator('[data-publishing-card="build-build-fixture"]');
    await expect(card.getByText('SteamPipe preview queued.')).toBeVisible();
    const upload = card.getByRole('button', {name: 'Upload to Steam'});
    await upload.focus();
    finish();
    await expect(card.getByText(/SteamPipe preview passed/)).toBeVisible();
    await expect(upload).toBeFocused();
    await expect(card.getByRole('button', {name: 'Run SteamPipe preview'})).toBeVisible();
  });

  test('GitHub release overview opens its Steam and itch.io receipts', async ({page}) => {
    await page.setViewportSize({width: 360, height: 800});
    const headers = (await page.request.get(origin + '/')).headers();
    for (const query of ['run=itch-upload', 'view=releases']) {
      await page.route(origin + '/publishing?' + query, route =>
        route.fulfill({headers, body: publishingFragment('github-release-overview', '', query)}));
    }
    await openPublishing(page, 'github-release-overview', '?view=release-overview');
    const overview = page.locator('#release-overview');
    await overview.locator('summary').click();
    await expect(overview.getByRole('link', {name: 'View tag on GitHub'}))
      .toHaveAttribute('href', 'https://github.com/example/game/releases/tag/v2');
    await overview.getByRole('link', {name: 'Processed at last itch.io check · BuildID 42'}).click();
    await expect(page.locator('[data-publishing-card="run-itch-upload"]')).toHaveAttribute('open', '');
    await page.goBack();
    if (await overview.locator('details').getAttribute('open') === null) await overview.locator('summary').click();
    expect(await overview.evaluate(section => section.scrollWidth <= section.clientWidth)).toBe(true);
    await overview.getByRole('link', {name: 'Ready to switch · BuildID 456'}).click();
    await expect(page.locator('[data-publishing-card="release-steam-promotion"]')).toHaveAttribute('open', '');
  });

  test('publishing build jobs refresh without reloading the narrow panel', async ({page}) => {
    const url = origin + '/publishing';
    await page.setViewportSize({width: 360, height: 800});
    let mode = 'build-jobs-running';
    const statuses = Object.fromEntries(['build-jobs-running', 'build-jobs-passed'].map(key => [key, publishingFragment(key)]));
    await page.route(url + '/build-status', route => route.fulfill({contentType: 'text/html', body: statuses[mode]}));
    const headers = (await page.request.get(origin + '/')).headers();
    await page.route(url + '?view=build-jobs', route =>
      route.fulfill({headers, body: publishingFragment('build-jobs-start', '', 'view=build-jobs')}));
    await page.route(url + '?view=activity', route =>
      route.fulfill({headers, body: publishingFragment('build-jobs-start', '', 'view=activity')}));
    await openPublishing(page, 'build-jobs-start', '?view=tools');
    await expect(page.getByRole('link', {name: 'Preparation schedules'})).toBeVisible();
    await expect(page.getByRole('link', {name: 'Build jobs'})).toHaveCount(0);
    await page.getByRole('link', {name: 'Activity', exact: true}).click();
    const jobs = page.locator('#build-jobs');
    await expect(jobs).toBeHidden();
    await page.getByRole('link', {name: 'Build jobs', exact: true}).click();
    await expect(jobs.getByRole('heading', {name: 'GitHub Actions · example/game · release.yml'})).toBeVisible();
    await expect(jobs.getByText('Running', {exact: true})).toBeVisible();
    const run = jobs.getByRole('link', {name: /Release build/});
    await expect(run).toHaveAttribute('href', 'https://github.com/example/game/actions/runs/42');
    expect(await jobs.evaluate(section => section.scrollWidth <= section.clientWidth)).toBe(true);
    await run.focus();
    mode = 'build-jobs-passed';
    await expect(jobs.getByText('Passed', {exact: true})).toBeVisible({timeout: 15000});
    await expect(run).toBeFocused();
    expect(page.url()).toBe(url + '?view=build-jobs');
  });
});

test('Steam beta branch lookup returns to the upload and promotion requires approval', async ({page}) => {
  const url = origin + '/publishing';
  await page.setViewportSize({width: 360, height: 800});
  const response = await page.request.get(origin + '/');
  const headers = {...response.headers(), 'content-type': 'text/html; charset=utf-8'};
  delete headers['content-length'];
  let mode = 'steam-beta-start';
  await page.route(url + '?*', route => route.fulfill({headers, body: publishingFragment(mode, '', new URL(route.request().url()).search.slice(1))}));
  await page.route(origin + '/actions/publishing/steam-branches', async route => {
    expect(new URLSearchParams(route.request().postData()).get('run')).toBe('steam-upload');
    await route.fulfill({headers, body: publishingFragment('steam-beta-branches')});
  });
  await page.route(origin + '/actions/publishing/beta-prepare', async route => {
    expect(new URLSearchParams(route.request().postData()).get('branch')).toBe('qa');
    await route.fulfill({headers, body: publishingFragment('steam-beta-review')});
  });
  await page.goto(url + '?view=history');
  const run = page.locator('[data-publishing-card="run-steam-upload"]');
  await run.locator('summary').first().click();
  await run.getByRole('button', {name: 'Load Steam beta branches'}).click();
  await expect(page).toHaveURL(origin + '/actions/publishing/steam-branches#run-steam-upload');
  const picker = run.getByRole('combobox', {name: 'Beta branch', exact: true});
  await expect(picker).toBeVisible();
  await expect(picker.locator('option')).toHaveText(['Choose a branch', 'qa · BuildID 200 · Password required']);
  await picker.selectOption('qa');
  await run.getByRole('button', {name: 'Review beta promotion'}).click();
  await expect(page).toHaveURL(origin + '/actions/publishing/beta-prepare#releases');
  mode = 'steam-beta-review';
  await page.goto(url + '?view=releases#release-steam-promotion');
  const release = page.locator('[data-publishing-card="release-steam-promotion"]');
  const approval = release.getByRole('checkbox', {name: 'Approve BuildID 456 for qa'});
  await expect(approval).toBeVisible();
  await expect(approval).not.toBeChecked();
  expect(await release.locator('form').evaluate(form => form.checkValidity())).toBe(false);
  expect(await release.evaluate(section => section.scrollWidth <= section.clientWidth)).toBe(true);
  await release.getByRole('link', {name: 'Return to the upload'}).click();
  await run.getByRole('link', {name: 'Open beta review · qa'}).click();
  await expect(approval).not.toBeChecked();
});

test('Steam beta review can refresh the same branch after expiry', async ({page}) => {
  const url = origin + '/publishing';
  const response = await page.request.get(origin + '/');
  const headers = {...response.headers(), 'content-type': 'text/html; charset=utf-8'};
  delete headers['content-length'];
  await page.route(url + '?view=releases', route => route.fulfill({headers, body: publishingFragment('steam-beta-expired')}));
  await page.route(origin + '/actions/publishing/beta-prepare', route => {
    const fields = new URLSearchParams(route.request().postData());
    expect(fields.get('run')).toBe('steam-upload');
    expect(fields.get('branch')).toBe('qa');
    expect(fields.has('confirmation')).toBe(false);
    return route.fulfill({headers, body: publishingFragment('steam-beta-review')});
  });
  await page.goto(url + '?view=releases#release-steam-promotion');
  const release = page.locator('[data-publishing-card="release-steam-promotion"]');
  await expect(release.getByText('Branch check expired', {exact: true})).toBeVisible();
  await expect(release.getByRole('checkbox')).toHaveCount(0);
  await release.getByRole('button', {name: 'Check branch again'}).click();
  await release.locator(':scope > summary').click();
  const approval = release.getByRole('checkbox', {name: 'Approve BuildID 456 for qa'});
  await expect(approval).toBeVisible();
  await expect(approval).not.toBeChecked();
});

test('GitHub release picker recovers from a lookup error and submits the selected archive', async ({page}) => {
  await page.setViewportSize({width: 360, height: 800});
  const response = await page.request.get(origin + '/');
  const headers = {...response.headers(), 'content-type': 'text/html; charset=utf-8'};
  delete headers['content-length'];
  let ordered = 0;
  await page.route(origin + '/publishing?destination=web', route => route.fulfill({headers, body: publishingFragment('release-picker-start')}));
  await page.route(origin + '/actions/publishing/browse-releases', route => {
    expect(new URLSearchParams(route.request().postData()).get('project')).toBe('web');
    return route.fulfill({headers, body: publishingFragment(ordered++ ? 'release-picker-list' : 'release-picker-failed')});
  });
  await page.route(origin + '/actions/publishing/prepare', route => {
    const form = new URLSearchParams(route.request().postData());
    expect(form.get('archive')).toMatch(/^[a-f0-9]{64}\|game-v2-rc1\.zip$/);
    expect(form.get('tag')).toBe('v2-rc1');
    expect(form.get('confirmation')).toBeNull();
    expect(form.get('remember')).toBe('');
    return route.fulfill({contentType: 'text/plain', body: 'Fixture preparation queued'});
  });
  await page.goto(origin + '/publishing?destination=web');
  const browse = page.getByRole('button', {name: 'Choose GitHub release'});
  await browse.focus();
  await page.keyboard.press('Enter');
  await expect(page.getByRole('alert')).toContainText('Could not list GitHub releases');
  await page.getByRole('button', {name: 'Try again'}).click();
  await expect(page.getByText('Prerelease', {exact: true})).toBeVisible();
  const picker = page.getByRole('combobox', {name: 'Archive for v2-rc1'});
  await expect(picker).toHaveValue(/^[a-f0-9]{64}\|game-v2-rc1\.zip$/);
  expect(await page.locator('html').evaluate(section => section.scrollWidth <= section.clientWidth)).toBe(true);
  await page.getByRole('button', {name: 'Prepare build'}).click();
  await expect(page.getByText('Fixture preparation queued')).toBeVisible();
});

test('Steam depot picker submits the archives together without starting an upload', async ({page}) => {
  await page.setViewportSize({width: 360, height: 800});
  const response = await page.request.get(origin + '/');
  const headers = {...response.headers(), 'content-type': 'text/html; charset=utf-8'};
  delete headers['content-length'];
  await page.route(origin + '/publishing?destination=web', route => route.fulfill({headers, body: publishingFragment('release-picker-multi-start')}));
  await page.route(origin + '/actions/publishing/browse-releases', route => {
    const tag = new URLSearchParams(route.request().postData()).get('tag');
    if (tag) expect(tag).toBe('v2-rc1');
    return route.fulfill({headers, body: publishingFragment(tag ? 'release-picker-multi-specific' : 'release-picker-multi-list')});
  });
  await page.route(origin + '/actions/publishing/prepare-depots', route => {
    const form = new URLSearchParams(route.request().postData());
    expect(form.get('tag')).toBe('v2-rc1');
    expect(form.get('depot_124')).toMatch(/^[a-f0-9]{64}\|game-v2-rc1\.zip$/);
    expect(form.get('depot_125')).toMatch(/^[a-f0-9]{64}\|game-linux\.tar\.gz$/);
    expect(form.get('confirmation')).toBeNull();
    expect(form.get('remember')).toBe('versioned');
    return route.fulfill({contentType: 'text/plain', body: 'Fixture Steam preparation queued'});
  });
  await page.goto(origin + '/publishing?destination=web');
  await page.getByRole('button', {name: 'Choose GitHub release'}).click();
  await page.getByLabel('Release tag', {exact: false}).fill('v2-rc1');
  await page.getByRole('button', {name: 'Find release by tag'}).click();
  await expect(page.getByRole('button', {name: 'Show recent releases'})).toBeVisible();
  await expect(page.getByRole('combobox', {name: 'Archive for depot 124'})).toHaveValue(/\|game-v2-rc1\.zip$/);
  await expect(page.getByRole('combobox', {name: 'Archive for depot 125'})).toHaveValue(/\|game-linux\.tar\.gz$/);
  await page.getByText('Reuse this selection for future releases', {exact: true}).click();
  await page.getByLabel('Future releases').selectOption('versioned');
  expect(await page.locator('html').evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  await page.getByRole('button', {name: 'Prepare all selected depots'}).click();
  await expect(page.getByText('Fixture Steam preparation queued')).toBeVisible();
});

test('publishing project import supports keyboard entry and review on a narrow screen', async ({page}) => {
  for (const url of ['/publishing/import', '/actions/publishing/import']) {
    await page.route(origin + url, async route => {
      const response = await page.request.get(origin + '/');
      await route.fulfill({headers: response.headers(), body: publishingFragment('import', route.request().postData())});
    });
  }
  await page.setViewportSize({width: 390, height: 900});
  let repoRequests = 0;
  const lookupFailure = 'The VM could not establish HTTPS with GitHub. Check its clock and CA certificates.';
  await page.route(origin + '/publishing/github-repositories', route => {
    repoRequests++;
    return repoRequests === 1 ? route.fulfill({status: 422, json: {error: lookupFailure}}) :
      route.fulfill({json: {repositories: [{name: 'owner/another-game', private: false},
                                           {name: 'owner/snake', private: true}]}});
  });
  await page.goto(origin + '/publishing/import');
  const catalog = page.getByRole('button', {name: 'Find my itch.io projects'});
  await catalog.focus();
  await page.keyboard.press('Enter');
  await page.getByLabel('Projects you can edit').selectOption({label: 'A Simple Snake Game · owner/snake'});
  await page.getByRole('button', {name: 'Continue with this project'}).click();
  await expect(page.getByRole('heading', {name: 'Configure A Simple Snake Game'})).toBeVisible();
  await expect(page.getByText('Current · 1.0 · #21 · completed')).toBeVisible();
  const channelHelp = page.getByText('Browser play or download?', {exact: true});
  await channelHelp.click();
  await expect(page.getByText(/web export with index.html at its root/)).toBeVisible();
  await expect(page.getByRole('link', {name: 'Butler channel guide (new tab)'})).toHaveAttribute('target', '_blank');
  await channelHelp.click();
  await page.getByLabel('Existing itch.io channel').selectOption('web');
  await page.getByText('Browse GitHub repositories', {exact: true}).click();
  await expect(page.getByText(lookupFailure, {exact: true})).toBeVisible();
  await page.getByRole('button', {name: 'Reload repositories'}).click();
  await page.getByRole('searchbox', {name: 'Search repositories'}).fill('SNAKE');
  await expect(page.getByRole('option', {name: 'owner/snake · Private'})).toBeVisible();
  await expect(page.getByRole('option', {name: 'owner/another-game'})).toHaveCount(0);
  await page.getByRole('button', {name: 'Use selected repository'}).click();
  await expect(page.getByLabel('GitHub repository', {exact: false})).toHaveValue('owner/snake');
  await expect(page.getByLabel('Existing itch.io channel')).toHaveValue('web');
  const advanced = page.getByText('Advanced destination settings', {exact: true});
  await expect(page.getByLabel('GitHub Actions workflow')).toBeHidden();
  await advanced.click();
  await page.getByLabel('GitHub Actions workflow').fill('release.yml');
  await page.getByRole('button', {name: 'Find release archives'}).click();
  await expect(page.getByLabel('itch.io channel name', {exact: false})).toHaveValue('web');
  await page.getByLabel('Archives in this release').selectOption('snake-{tag}-web.zip');
  await page.getByRole('button', {name: 'Review destination'}).click();
  await expect(page.getByRole('heading', {name: 'Review A Simple Snake Game'})).toBeVisible();
  await expect(page.getByText('owner/snake:web', {exact: true})).toBeVisible();
  await expect(page.getByText('snake-web', {exact: true})).toBeVisible();
  await expect(page.getByText('snake-{tag}-web.zip', {exact: true})).toBeVisible();
  await expect(page.getByText('release.yml', {exact: true})).toBeVisible();
  for (const colorScheme of ['light', 'dark']) {
    await page.emulateMedia({colorScheme});
    expect(await page.locator('html').evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
  }
  await page.getByRole('button', {name: 'Edit settings'}).click();
  await expect(page.getByLabel('Release asset filename', {exact: false})).toHaveValue('snake-{tag}-web.zip');
  await advanced.click();
  await expect(page.getByLabel('GitHub Actions workflow')).toHaveValue('release.yml');
  await expect(page.getByLabel('Destination ID')).toHaveValue('');
  await page.getByLabel('itch.io channel name', {exact: false}).fill('linux');
  await page.getByRole('button', {name: 'Review destination'}).click();
  await expect(page.getByRole('link', {name: 'Open the saved destination'})).toHaveAttribute('href', '/publishing?destination=snake');
  await expect(page.getByRole('button', {name: 'Save destination'})).toHaveCount(0);
});

test('add Testing to a Default-only project and correct a public page', async ({page}, info) => {
  const headers = (await page.request.get(origin + '/')).headers();
  await page.route(origin + '/publishing?group=moonrise', route =>
    route.fulfill({headers, body: publishingFragment('testing-track')}));
  await page.route(origin + '/actions/publishing/track-testing', route =>
    route.fulfill({headers, body: publishingFragment('testing-track', route.request().postData())}));
  await page.goto(origin + '/publishing?group=moonrise');
  const add = page.getByText('Add Testing track', {exact: true});
  await add.focus();
  await page.keyboard.press('Enter');
  const beta = page.getByLabel('Steam beta branch');
  const itch = page.getByLabel('Restricted itch.io page');
  await beta.fill('playtest');
  await itch.fill('studio/moonrise');
  await page.screenshot({path: info.outputPath('testing.png'), fullPage: true});
  await page.setViewportSize({width: 360, height: 820});
  const save = page.getByRole('button', {name: 'Create Testing track'});
  await save.click();
  await expect(page.getByRole('alert')).toContainText('separate restricted');
  await expect(beta).toHaveValue('playtest');
  await expect(itch).toBeVisible();
  await itch.fill('https://studio.itch.io/moonrise-qa');
  await page.screenshot({path: info.outputPath('testing-mobile.png'), fullPage: true});
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  await save.click();
  await expect(add).toHaveCount(0);
  const testing = page.getByRole('region', {name: 'Testing', exact: true});
  await expect(testing.getByText('Steam · beta · playtest · App 101')).toBeVisible();
  await expect(testing.getByText('itch.io · studio/moonrise-qa:windows')).toBeVisible();
  await expect(page.getByRole('region', {name: 'Default', exact: true}).getByText('itch.io · studio/moonrise:windows')).toBeVisible();
});

test('standalone destination management confirms removal on a narrow screen', async ({page}) => {
  await page.setViewportSize({width: 360, height: 820});
  const headers = (await page.request.get(origin + '/')).headers();
  await page.route(url => url.origin === origin && url.pathname === '/publishing', route =>
    route.fulfill({headers, body: publishingFragment('standalone-view', '', new URL(route.request().url()).search.slice(1))}));
  for (const action of ['archive', 'remove']) {
    await page.route(origin + '/actions/publishing/destination-' + action, route =>
      route.fulfill({headers, body: publishingFragment('standalone-' + action, route.request().postData())}));
  }
  await page.goto(origin + '/publishing');
  await page.getByRole('link', {name: 'Manage', exact: true}).click();
  await page.getByRole('button', {name: 'Archive destination'}).click();
  await expect(page.getByRole('heading', {name: 'Standalone destinations'})).toBeHidden();
  await page.getByText('Archived destinations (1)', {exact: true}).click();
  await expect(page.getByRole('button', {name: 'Restore destination'})).toBeVisible();
  await page.goto(origin + '/publishing');
  await page.getByRole('link', {name: 'Scratch', exact: true}).click();
  await page.getByRole('link', {name: 'Destination settings'}).click();
  await page.locator('summary', {hasText: 'Remove destination'}).click();
  const confirmation = page.getByRole('checkbox', {name: 'Remove studio/scratch:web permanently'});
  const remove = page.getByRole('button', {name: 'Remove destination'});
  await remove.click();
  await expect(confirmation).toBeFocused();
  await confirmation.check();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  await remove.click();
  await expect(page.getByRole('heading', {name: 'Your first release'})).toBeVisible();
});

test('Steam destination keeps the GitHub repository and depot choices after a failed save', async ({page}, info) => {
  const headers = (await page.request.get(origin + '/')).headers();
  await page.route(origin + '/actions/publishing/project', route =>
    route.fulfill({headers, body: publishingFragment('destination-save', route.request().postData())}));
  await page.route(url => url.origin === origin && url.pathname === '/publishing', async route => {
    const response = await page.request.get(origin + '/');
    const query = new URL(route.request().url()).search.slice(1);
    const mode = query ? 'release-picker-multi-start' : 'build-jobs-start';
    await route.fulfill({headers: response.headers(), body: publishingFragment(mode, '', query)});
  });
  await page.route(origin + '/publishing/github-repositories', route =>
    route.fulfill({json: {repositories: [{name: 'owner/steam-game', private: false}]}}));
  await page.goto(origin + '/publishing');
  await page.getByRole('link', {name: 'Add a standalone destination', exact: true}).click();
  await page.getByRole('link', {name: 'Configure Steam manually'}).click();
  const form = page.locator('form[action="/actions/publishing/project"]');
  await form.getByText('Browse GitHub repositories', {exact: true}).click();
  await form.getByRole('searchbox', {name: 'Search repositories'}).fill('steam');
  await form.getByRole('button', {name: 'Use selected repository'}).click();
  await expect(form.getByLabel('GitHub repository', {exact: false})).toHaveValue('owner/steam-game');
  await form.getByText('Custom destination ID', {exact: true}).click();
  await form.getByLabel('Destination ID').fill('steam game');
  await form.getByLabel('Destination name').fill('Demo build');
  await form.getByLabel('Steam AppID').fill('650');
  await form.getByLabel('Steam DepotID').fill('651');
  await form.getByText('Multiple Steam depots', {exact: true}).click();
  await form.getByLabel('Additional Steam depot IDs').fill('652');
  await form.getByLabel('Steam account name').fill('publisher');
  await form.getByText('GitHub options', {exact: true}).click();
  await form.getByLabel('Track prereleases').check();
  await form.getByLabel('Steam depot archive filenames').fill('651=windows.zip\n652=linux.zip');
  await page.screenshot({path: info.outputPath('manual.png'), fullPage: true});
  await page.setViewportSize({width: 360, height: 840});
  const save = form.getByRole('button', {name: 'Save destination'});
  await save.click();
  await expect(page.getByRole('alert')).toBeFocused();
  await expect(page.getByRole('alert')).toContainText('destination ID');
  await expect(form.getByLabel('GitHub repository', {exact: false})).toHaveValue('owner/steam-game');
  await expect(form.getByLabel('Track prereleases')).toBeChecked();
  await expect(form.getByLabel('Steam depot archive filenames')).toHaveValue('651=windows.zip\n652=linux.zip');
  await page.screenshot({path: info.outputPath('retry.png'), fullPage: true});
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  await form.getByLabel('Destination ID').fill('steam-game');
  await save.click();
  await expect(page.getByRole('heading', {name: 'Demo build'})).toBeVisible();
  await expect(page.getByRole('link', {name: 'Destination settings'})).toHaveAttribute('href', '/publishing?view=destination-settings&destination=steam-game');
});

for (const scripts of [true, false]) test.describe('combined release picker with scripts ' + scripts, () => {
  test.use({javaScriptEnabled: scripts});
  test('changing a tag or edition hides the upload until its destinations are shown', async ({page}, info) => {
    const headers = (await page.request.get(origin + '/')).headers();
    const url = origin + '/publishing/release';
    await page.route(url + '?**', route => {
      const fields = new URL(route.request().url()).searchParams;
      fields.delete('group');
      return route.fulfill({headers, body: publishingFragment('combined-picker', fields.toString())});
    });
    await page.goto(url + '?group=fixture-project');
    const prepare = page.getByRole('button', {name: 'Upload to Testing'});
    await expect(prepare).toBeVisible();
    await page.screenshot({path: info.outputPath('picker.png'), fullPage: true});
    const tag = page.getByRole('link', {name: /^v1\.2\.3 /});
    const scope = page.getByRole('combobox', {name: 'Include', exact: true});
    await tag.click();
    await expect(tag).toHaveAttribute('aria-current', 'true');
    await scope.selectOption('demo');
    await expect(prepare).toBeHidden();
    await page.getByRole('button', {name: 'Show destinations'}).click();
    await expect(prepare).toBeVisible();
    const form = page.locator('form').filter({has: prepare});
    await expect(form.locator('[name=tag]')).toHaveValue('v1.2.3');
    await expect(form.locator('[name=scope]')).toHaveValue('demo');
    await expect(page.getByText('game-windows.zip')).toHaveCount(0);
    await page.setViewportSize({width: 360, height: 820});
    await page.screenshot({path: info.outputPath('picker-mobile.png'), fullPage: true});
    await scope.selectOption('full');
    await expect(prepare).toBeHidden();
    await scope.selectOption('demo');
    await expect(prepare).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  });
});

test('GitHub quick setup keeps archive and storefront choices through review and editing', async ({page}, info) => {
  const headers = (await page.request.get(origin + '/')).headers();
  await page.route(origin + '/publishing?group=fixture-project', route =>
    route.fulfill({headers, body: publishingFragment('github-project-saved')}));
  await page.route(origin + '/actions/publishing/github-project', route =>
    route.fulfill({headers, body: publishingFragment('combined-setup', route.request().postData())}));
  await page.goto(origin + '/publishing?group=fixture-project');
  await page.getByRole('button', {name: 'Set up publishing'}).click();
  await page.locator('[name=include_demo-windows]').uncheck();
  await expect(page.locator('[name=role_demo-windows]')).toBeHidden();
  await page.getByLabel('Restricted testing project').fill('studio/game-test');
  await page.getByRole('button', {name: 'Review publishing setup'}).click();
  await page.screenshot({path: info.outputPath('setup.png'), fullPage: true});
  await expect(page.getByRole('alert')).toContainText('main itch.io project');
  await expect(page.getByRole('alert')).toBeFocused();
  await page.getByLabel('Public project').fill('studio/game');
  await page.getByRole('button', {name: 'Review publishing setup'}).click();
  await expect(page.getByRole('heading', {name: 'Review publishing setup'})).toBeVisible();
  await expect(page.getByText('v2.0', {exact: true})).toBeVisible();
  await expect(page.getByText('game-demo-windows.zip', {exact: true})).toHaveCount(0);
  await page.screenshot({path: info.outputPath('review.png'), fullPage: true});
  await page.getByRole('button', {name: 'Edit selections'}).click();
  await expect(page.getByLabel('Restricted testing project')).toHaveValue('studio/game-test');
  await expect(page.locator('[name=role_windows]')).toHaveValue('game-windows.zip');
  await expect(page.locator('[name=include_demo-windows]')).not.toBeChecked();
});

test('one click sends a build to Testing without a review or change log', async ({page}, info) => {
  const headers = (await page.request.get(origin + '/')).headers();
  const waiting = publishingFragment('one-click-waiting');
  const uploading = publishingFragment('one-click-uploading');
  let finish;
  const ready = new Promise(resolve => { finish = resolve; });
  let fields;
  await page.route(origin + '/publishing/release?**', route =>
    route.fulfill({headers, body: publishingFragment('one-click-picker')}));
  await page.route(origin + '/actions/publishing/release', route => {
    fields = new URLSearchParams(route.request().postData());
    return route.fulfill({headers, body: waiting});
  });
  await page.route(origin + '/publishing/release-status?*', async route => {
    await ready;
    return route.fulfill({contentType: 'text/html', body: uploading});
  });
  await page.goto(origin + '/publishing/release?group=fixture');
  await page.screenshot({path: info.outputPath('picker.png'), fullPage: true});
  await page.getByRole('button', {name: 'Upload to Testing'}).click();
  await expect(page.getByText('Uploads on its own when every file is ready.')).toBeVisible();
  expect(fields.get('stage')).toBe('testing');
  await expect(page.getByRole('button', {name: 'Stop before uploading'})).toBeVisible();
  await expect(page.getByRole('main').getByRole('checkbox')).toHaveCount(0);
  await page.screenshot({path: info.outputPath('waiting.png'), fullPage: true});
  await page.setViewportSize({width: 360, height: 800});
  await page.screenshot({path: info.outputPath('waiting-mobile.png'), fullPage: true});
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  finish();
  const steps = page.getByRole('list', {name: 'Release steps'}).getByRole('listitem');
  await expect(steps.filter({hasText: 'Testing'}).first()).toContainText('Uploading');
  await expect(page.getByRole('button', {name: 'Stop before uploading'})).toHaveCount(0);
  await expect(page.getByText(/change log|approve|review/i)).toHaveCount(0);
  await page.screenshot({path: info.outputPath('uploading-mobile.png'), fullPage: true});
});

test('publishing project shows storefront observations and a suggested next step', async ({page}, info) => {
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', {value: {writeText: async text => { window.copiedPage = text; }}});
  });
  const headers = (await page.request.get(origin + '/')).headers();
  await page.route(origin + '/publishing/release?**', route =>
    route.fulfill({headers, body: publishingFragment('release-promote')}));
  await page.route(origin + '/publishing?view=activity', route =>
    route.fulfill({headers, body: publishingFragment('release-activity')}));
  await page.route(origin + '/publishing', route =>
    route.fulfill({headers, body: publishingFragment('release-project')}));
  await page.goto(origin + '/publishing');
  await expect(page.getByRole('heading', {name: 'Default', exact: true}).first()).toBeVisible();
  await expect(page.getByRole('link', {name: 'Continue to Default'})).toHaveCount(1);
  await expect(page.getByRole('link', {name: 'Open release'})).toHaveCount(0);
  await expect(page.getByRole('link', {name: 'Open GitHub releases'})).toBeVisible();
  await page.screenshot({path: info.outputPath('project-release.png'), fullPage: true});
  await page.setViewportSize({width: 360, height: 800});
  await page.getByRole('link', {name: 'Activity', exact: true}).click();
  await page.getByRole('link', {name: 'Continue to Default'}).click();
  const next = page.locator('#next-step');
  await expect(next).toBeInViewport();
  await expect(next.getByRole('button', {name: 'Publish to Default'})).toBeVisible();
  const launch = page.getByRole('region', {name: 'Test this release'});
  await expect(launch.getByRole('link', {name: /itch.io/})).toHaveAttribute('href', 'https://studio.itch.io/game-test');
  await expect(launch.getByRole('link', {name: 'Open demo in Steam'})).toHaveAttribute('href', 'steam://run/200');
  await launch.getByRole('button', {name: 'Copy page link'}).click();
  await expect(launch.getByRole('status')).toHaveText('Page link copied.');
  expect(await page.evaluate(() => window.copiedPage)).toBe('https://studio.itch.io/game-test');
  await page.getByText('Details and history', {exact: true}).click();
  await expect(page.getByText('Default is the suggested next step.')).toBeVisible();
  await page.screenshot({path: info.outputPath('next-step.png'), fullPage: true});
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  await page.getByText('Upload receipts and storefront checks').click();
  await expect(page.getByRole('button', {name: 'Check itch.io again'})).toHaveCount(2);
});

test('out-of-line releases can be playtested while Default explains its limit', async ({page}) => {
  await page.setViewportSize({width: 360, height: 800});
  const headers = (await page.request.get(origin + '/')).headers();
  await page.route(origin + '/publishing', route => route.fulfill({headers, body: publishingFragment('testing-only')}));
  await page.goto(origin + '/publishing');
  await expect(page.getByText(/Default is limited to 1\.2\.x/)).toBeVisible();
  await expect(page.getByRole('heading', {name: 'Test this release'})).toBeVisible();
  await expect(page.getByRole('link', {name: /Continue to Default/})).toHaveCount(0);
  await expect(page.getByRole('button', {name: 'Publish to Default'})).toHaveCount(0);
  const steps = page.getByRole('list', {name: 'Release steps'}).locator(':scope > li');
  await expect(steps).toHaveText([/^Testing.*Done/, /^Default.*Not started/]);
});

test('a combined itch.io check updates the playtest and opens receipts after a failed refresh', async ({page}, info) => {
  await page.setViewportSize({width: 360, height: 800});
  const headers = (await page.request.get(origin + '/')).headers();
  const url = origin + '/publishing/release?group=fixture';
  const waiting = publishingFragment('testing-checking');
  const finished = publishingFragment('testing-check-failed');
  let fields;
  await page.route(url, route => route.fulfill({headers, body: publishingFragment('release-promote')}));
  await page.route(origin + '/actions/publishing/release', route => {
    fields = new URLSearchParams(route.request().postData());
    return route.fulfill({headers, body: waiting});
  });
  await page.route(origin + '/publishing/release-status?*', route =>
    route.fulfill({contentType: 'text/html', body: finished}));
  await page.goto(url);
  await expect(page.getByText(/2 of 2 itch.io uploads verified/)).toBeVisible();
  await page.getByRole('button', {name: 'Check all itch.io uploads'}).click();
  expect(fields.get('step')).toBe('check-stage');
  expect(fields.get('revision')).toMatch(/^[a-f0-9]{64}$/);
  await expect(page.getByText('Updating automatically')).toBeVisible();
  await expect(page.getByText('1 of 2 itch.io uploads verified')).toBeVisible();
  await expect(page.getByRole('link', {name: 'Check itch.io sign-in'})).toHaveAttribute('href', /accounts#account-butler/);
  await expect(page.getByText('Sign in to itch.io in Accounts, then check again.')).toBeVisible();
  await expect(page.getByRole('button', {name: 'Check itch.io', exact: true})).toBeVisible();
  await expect(page.getByRole('button', {name: 'Publish to Default'})).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  await page.screenshot({path: info.outputPath('check-stage.png'), fullPage: true});
});

test('Default release links arrive with the final poll and survive clipboard denial', async ({page}, info) => {
  const headers = (await page.request.get(origin + '/')).headers();
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', {value: {writeText: async () => { throw Error('denied'); }}});
  });
  const url = origin + '/publishing/release?group=fixture';
  const waiting = publishingFragment('steam-switches').replace('data-rollout-content data-active="false"',
    'data-rollout-content data-active="true"');
  const finished = publishingFragment('default-finished');
  await page.route(url, route => route.fulfill({headers, body: waiting}));
  await page.route(origin + '/publishing/release-status?*', route =>
    route.fulfill({contentType: 'text/html', body: finished}));
  await page.goto(url);
  const launch = page.getByRole('region', {name: 'Check the Default release'});
  await expect(launch.getByRole('link', {name: /itch.io/})).toHaveAttribute('href', 'https://studio.itch.io/game');
  await launch.getByRole('button', {name: 'Copy page link'}).click();
  await expect(launch.getByRole('status')).toContainText('Copy the link manually');
  await expect(page.locator('#next-step')).toHaveCount(0);
  await expect(page.getByRole('button', {name: 'Confirm browser play'})).toBeVisible();
  await page.screenshot({path: info.outputPath('default-complete.png'), fullPage: true});
});

test('a past Default release retains receipts without offering the current build for playtesting', async ({page}) => {
  const headers = (await page.request.get(origin + '/')).headers();
  const url = origin + '/publishing/release?group=fixture';
  await page.route(url, route => route.fulfill({headers, body: publishingFragment('default-past')}));
  await page.goto(url);
  await expect(page.getByText(/A different build is on studio\/game:demo-web now/)).toBeVisible();
  await expect(page.getByText('A newer build is on this channel now', {exact: true})).toBeVisible();
  await expect(page.getByRole('link', {name: 'publish it again'})).toHaveAttribute('href', /tag=v1\.2\.3/);
  await expect(page.getByRole('link', {name: 'Upload details'})).toHaveCount(4);
  await expect(page.locator('[data-copy-page]')).toHaveCount(0);
});

test('a newer Testing upload is reported without holding up Default', async ({page}) => {
  const headers = (await page.request.get(origin + '/')).headers();
  const url = origin + '/publishing/release?group=fixture';
  await page.route(url, route => route.fulfill({headers, body: publishingFragment('testing-newer')}));
  await page.goto(url);
  await expect(page.getByText(/A different build is on studio\/game-test:demo-web now/)).toBeVisible();
  await expect(page.getByRole('link', {name: 'publish it again'})).toHaveAttribute('href', /tag=v1\.2\.3/);
  await expect(page.getByRole('button', {name: 'Publish to Default'})).toBeVisible();
  await expect(page.getByRole('button', {name: 'Copy page link'})).toHaveCount(0);
});

test('an earlier browser playtest keeps the new unverified upload visible for review', async ({page}) => {
  const headers = (await page.request.get(origin + '/')).headers();
  const url = origin + '/publishing/release?group=fixture';
  await page.route(url, route => route.fulfill({headers, body: publishingFragment('browser-update')}));
  await page.goto(url);
  await expect(page.getByText(/could not verify studio\/game-test:demo-web/)).toBeVisible();
  await expect(page.getByRole('button', {name: 'Check itch.io', exact: true})).toBeVisible();
  const retest = page.locator('summary').filter({hasText: 'Playtest this build'});
  await expect(retest).toContainText('v1.1');
  await retest.click();
  await expect(page.getByRole('link', {name: /Play on itch.io/})).toBeVisible();
  await page.getByRole('button', {name: 'Confirm this build'}).click();
  await expect(page.getByRole('checkbox', {name: /I played/})).toBeFocused();
  await expect(page.getByRole('button', {name: 'Publish to Default'})).toBeVisible();
});

test('Steam switch refresh keeps a manual BuildID on its own edition', async ({page}) => {
  const headers = (await page.request.get(origin + '/')).headers();
  const html = publishingFragment('steam-switches');
  // Start a poll with both editions ready and let the operator edit before it returns.
  const waiting = html.replace('data-rollout-content data-active="false"', 'data-rollout-content data-active="true"');
  const url = origin + '/publishing/release?group=example';
  let finish;
  const ready = new Promise(resolve => { finish = resolve; });
  await page.route(origin + '/publishing/release-status?*', async route => {
    await ready;
    await route.fulfill({contentType: 'text/html', body: html});
  });
  await page.route(url, route => route.fulfill({headers, body: waiting}));
  await page.goto(url);
  await expect(page.getByRole('button', {name: 'Set testing live'})).toHaveCount(2);
  const manual = page.getByText('Use Steamworks instead', {exact: true});
  await expect(manual).toHaveCount(2);
  await manual.first().click();
  const build = page.getByRole('textbox', {name: 'Live Steam BuildID'});
  await build.fill('123');
  await manual.first().focus();
  finish();
  await expect(page.locator('[data-rollout-content]')).toHaveAttribute('data-active', 'false');
  await expect(manual.first()).toBeFocused();
  await expect(build).toHaveCount(1);
  await expect(build).toHaveValue('123');
  await manual.last().click();
  await expect(build.last()).toHaveValue('');
});

test('a Steam branch switches on its own and offers one button when Steam did not take it', async ({page}, info) => {
  await page.setViewportSize({width: 360, height: 800});
  const headers = (await page.request.get(origin + '/')).headers();
  const url = origin + '/publishing/release?group=example';
  await page.route(url, route => route.fulfill({headers, body: publishingFragment('steam-switching')}));
  let finish;
  const ready = new Promise(resolve => { finish = resolve; });
  await page.route(origin + '/publishing/release-status?*', async route => {
    await ready;
    await route.fulfill({headers, body: publishingFragment('steam-switch-failed')});
  });
  let posted;
  await page.route(origin + '/actions/publishing/release', route => {
    posted = new URLSearchParams(route.request().postData());
    return route.fulfill({headers, body: publishingFragment('steam-switching')});
  });
  await page.goto(url);
  await expect(page.getByText('Switching on Steam', {exact: true})).toHaveCount(2);
  await expect(page.locator('[data-rollout-content]')).toHaveAttribute('data-active', 'true');
  const button = page.getByRole('button', {name: 'Set testing live'});
  await expect(button).toHaveCount(0);
  await page.screenshot({path: info.outputPath('switching.png'), fullPage: true});
  finish();
  await expect(page.getByText('This app has no testing branch.').first()).toBeVisible();
  await expect(button).toHaveCount(2);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({path: info.outputPath('switch-failed.png'), fullPage: true});
  await button.first().click();
  await expect(page.getByText('Switching on Steam', {exact: true})).toHaveCount(2);
  expect(posted.get('step')).toBe('switch');
  expect(posted.get('branch')).toBe('testing');
});

test('GitHub sign-in verifies the saved login after authorization without a page refresh', async ({page}, info) => {
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', {value: {writeText: async text => { window.copiedCode = text; }}});
  });
  let phase = 'idle';
  let posted;
  await page.route(origin + '/credentials', async route => {
    const response = await page.request.get(origin + '/');
    await route.fulfill({headers: response.headers(), body: publishingFragment('github-login-' + phase)});
  });
  await page.route(origin + '/actions/credentials/github-login', async route => {
    posted = new URLSearchParams(route.request().postData());
    phase = 'waiting';
    const response = await page.request.get(origin + '/');
    await route.fulfill({headers: response.headers(), body: publishingFragment('github-login-waiting')});
  });
  await page.route(origin + '/credentials/github-status', route => {
    if (phase === 'waiting') phase = 'authorize';
    return route.fulfill({contentType: 'text/html', body: publishingFragment('github-login-' + phase)});
  });
  await page.goto(origin + '/credentials#github-token');
  await page.getByRole('button', {name: 'Sign in to GitHub'}).click();
  expect(posted.get('csrf')).toBe('fixture');
  await expect(page.getByText('ABCD-1234', {exact: true})).toBeVisible();
  await page.screenshot({path: info.outputPath('github-code.png'), fullPage: true});
  await page.getByText('Advanced GitHub credential settings', {exact: true}).click();
  const token = page.getByLabel('New GitHub access token');
  await expect(token).toBeDisabled();
  await expect(page.getByText('Finish or cancel GitHub sign-in before changing stored access.')).toBeVisible();
  const authorize = page.getByRole('link', {name: 'Open GitHub to authorize'});
  await expect(authorize).toHaveAttribute('href', 'https://github.com/login/device');
  await expect(authorize).toHaveAttribute('target', '_blank');
  await page.getByRole('button', {name: 'Copy code'}).click();
  expect(await page.evaluate(() => window.copiedCode)).toBe('ABCD-1234');
  await authorize.focus();
  await page.waitForResponse(origin + '/credentials/github-status');
  await page.waitForResponse(origin + '/credentials/github-status');
  await expect(page.getByText('Code copied.', {exact: true})).toBeVisible();
  await expect(authorize).toBeFocused();
  phase = 'verifying';
  await expect(page.getByRole('status').filter({hasText: 'Checking GitHub access for publishing'})).toBeVisible();
  await expect(page.getByText('ABCD-1234', {exact: true})).toHaveCount(0);
  phase = 'complete';
  await expect(page.getByRole('status').filter({hasText: 'GitHub accepted the VM’s login for fixture-user'})).toBeVisible();
  await expect(token).toBeEnabled();
  await expect(page.getByRole('link', {name: 'Import from GitHub'})).toHaveAttribute('href', '/publishing/github-project');
  await expect(page.getByRole('textbox', {name: 'Author name'})).toBeHidden();
  await page.setViewportSize({width: 320, height: 900});
  await page.emulateMedia({colorScheme: 'dark'});
  await page.locator('#git-identity summary').first().click();
  await page.getByText('Remove stored GitHub access', {exact: true}).click();
  await page.screenshot({path: info.outputPath('github-mobile.png'), fullPage: true});
  await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
});

test('GitHub repository discovery times out and retries without losing manual input', async ({page}) => {
  await page.clock.install();
  await page.clock.pauseAt(new Date(Date.now() + 1000));
  const headers = (await page.request.get(origin + '/')).headers();
  const url = origin + '/publishing/github-project';
  const body = publishingFragment('github-project-import');
  await page.route(url, route => route.fulfill({headers, body}));
  let requests = 0;
  await page.route(origin + '/publishing/github-repositories', route => {
    if (++requests === 1) return; // Simulate a stalled connection.
    if (requests === 2) return route.fulfill({json: {repositories: []}});
    return route.fulfill({json: {repositories: [{name: 'studio/game', private: true}]}});
  });
  await page.goto(url);
  await expect.poll(() => requests).toBe(1);
  const field = page.locator('[name=github_repository]');
  await field.fill('studio/manual');
  await page.clock.runFor(30001);
  await expect(page.locator('[data-github-results-status]')).toHaveAttribute('data-error', '', {timeout: 2000});
  const retry = page.getByRole('button', {name: 'Reload repositories'});
  const search = page.locator('[data-github-search]');
  await expect(search).toBeHidden();
  await expect(page.locator('[data-github-use]')).toBeHidden();
  await retry.press('Enter');
  await expect(page.getByText('This account has no repositories available.')).toBeVisible();
  await expect(retry).toBeFocused();
  await expect(search).toBeHidden();
  await retry.press('Enter');
  await expect(page.getByRole('option', {name: 'studio/game · Private'})).toHaveCount(1);
  await expect(search).toBeFocused();
  await expect(field).toHaveValue('studio/manual');
  expect(requests).toBe(3);
});

test('GitHub pickers share discovery, reject malformed rows and keep manual choices independent', async ({page}) => {
  const headers = (await page.request.get(origin + '/')).headers();
  const url = origin + '/publishing/github-project';
  const body = publishingFragment('github-project-import');
  const form = body.match(/<form [^>]*action="\/actions\/publishing\/github-project"[^>]*>[\s\S]*?<\/form>/)[0];
  await page.route(url, route => route.fulfill({headers, body: body.replace(form, () => form + form)}));
  let requests = 0;
  await page.route(origin + '/publishing/github-repositories', route =>
    route.fulfill({json: {repositories: ++requests === 1 ? [{name: 42, private: false}] :
      [{name: 'studio/first', private: false}, {name: 'studio/second', private: true}]}}));
  await page.goto(url);
  await page.evaluate(() => document.addEventListener('submit', event => event.preventDefault()));
  const pickers = page.locator('[data-github-repository-picker]');
  await expect(pickers.locator('[data-github-results-status][data-error]')).toHaveCount(2);
  expect(requests).toBe(1);
  const fields = page.locator('[name=github_repository]');
  await fields.first().fill('studio/manual');
  // Reload both controls before the response arrives. They must share that retry too.
  await pickers.locator('[data-github-retry]').evaluateAll(buttons => buttons.forEach(button => button.click()));
  await expect(pickers.locator('[data-github-search]:enabled')).toHaveCount(2);
  const search = pickers.last().getByRole('searchbox');
  await search.fill('second');
  await search.press('Enter');
  await expect(fields.last()).toHaveValue('studio/second');
  await expect(fields.first()).toHaveValue('studio/manual');
  expect(requests).toBe(2);
});

test('GitHub project import leads to storefront setup on a narrow screen', async ({page}, info) => {
  await page.setViewportSize({width: 390, height: 900});
  const url = origin + '/publishing/github-project';
  const headers = (await page.request.get(origin + '/')).headers();
  await page.route(origin + '/publishing/github-repositories', route =>
    route.fulfill({json: {repositories: [{name: 'owner/other', private: false}, {name: 'owner/snake-game', private: true}]}}));
  let project = 'import';
  await page.route(url => url.origin === origin && url.pathname === '/publishing', route =>
    route.fulfill({headers, body: publishingFragment('github-project-' + project, '', new URL(route.request().url()).search.slice(1))}));
  await page.route(url + '**', route => {
    const params = new URL(route.request().url()).searchParams;
    const service = params.get('provider') || 'import';
    const suffix = params.has('track') ? '-track' : service === 'steamcmd' && project === 'linked' ? '-new-track' : '';
    return route.fulfill({headers, body: publishingFragment('github-project-' + service + suffix)});
  });
  await page.route(origin + '/actions/publishing/github-project', route => {
    const posted = route.request().postData();
    const values = new URLSearchParams(posted);
    expect(values.get('csrf')).toBe('fixture');
    if (values.get('step') === 'releases') {
      return route.fulfill({headers, body: publishingFragment('github-project-butler', posted)});
    }
    if (values.get('step') === 'import-setup') {
      expect(values.get('github_repository')).toBe('owner/snake-game');
      project = 'saved';
    } else {
      expect(values.get('asset_choice')).toBe('');
      expect(values.get('asset')).toBe('snake-web-{version}.zip');
      expect(values.get('track')).toBe('Default');
      expect(values.get('channel')).toBe('web');
      project = 'linked';
    }
    return route.fulfill({headers, body: publishingFragment('github-project-' + project)});
  });
  await page.goto(url);
  await page.getByRole('searchbox', {name: 'Search repositories'}).fill('nothing');
  await expect(page.getByText('No repositories match that search.')).toBeVisible();
  await expect(page.getByRole('button', {name: 'Import selected repository'})).toBeDisabled();
  await page.getByRole('searchbox', {name: 'Search repositories'}).fill('snake');
  await expect(page.getByRole('option', {name: 'owner/snake-game · Private'})).toBeVisible();
  await page.screenshot({path: info.outputPath('github-import.png'), fullPage: true});
  await page.getByRole('searchbox', {name: 'Search repositories'}).press('Enter');

  await expect(page.getByRole('button', {name: 'Set up publishing'})).toBeVisible();
  await page.getByRole('link', {name: 'Project settings'}).click();
  await page.getByRole('link', {name: 'Add itch.io destination'}).click();
  await expect(page.getByLabel('Release track')).toHaveValue('Default');
  await page.getByRole('textbox', {name: 'itch.io game', exact: false}).fill('owner/snake');
  await page.getByLabel('itch.io channel name', {exact: false}).fill('web');
  await page.getByRole('button', {name: 'Find release archives'}).click();
  await expect(page.getByLabel('itch.io channel name', {exact: false})).toHaveValue('web');
  await page.getByLabel('Archives in this release').selectOption('snake-web-{tag}.zip');
  const archive = page.getByLabel('Release archive filename or pattern');
  await expect(archive).toHaveValue('snake-web-{tag}.zip');
  await archive.fill('snake-web-{version}.zip');
  await archive.press('Enter');
  await expect(page.getByRole('link', {name: 'Open GitHub releases'})).toBeVisible();
  await page.getByText('Manage release tracks and channels', {exact: true}).click();
  await expect(page.getByRole('link', {name: 'itch.io · owner/snake:web'})).toBeVisible();
  await page.getByRole('link', {name: 'Track settings'}).click();
  await page.getByRole('link', {name: 'Add itch.io channel', exact: true}).click();
  await expect(page.getByLabel('Already linked itch.io games')).toHaveValue('');
  await expect(page.getByRole('option', {name: 'owner/snake', exact: true})).toHaveCount(1);
  const game = page.getByRole('textbox', {name: 'itch.io game', exact: false});
  await expect(game).toHaveValue('owner/snake');
  await page.getByLabel('Already linked itch.io games').selectOption('owner/snake');
  await game.fill('owner/snake-playtest');
  await expect(page.getByLabel('Already linked itch.io games')).toHaveValue('');
  await page.getByRole('link', {name: 'Back to publishing'}).click();
  await page.getByRole('link', {name: 'Track settings'}).click();
  await page.getByRole('link', {name: 'Add Steam destination', exact: true}).click();
  await expect(page.getByLabel('Steam branch', {exact: false})).toHaveValue('default');
  await expect(page.getByText('Release track Default', {exact: true})).toBeVisible();
  await expect(page.locator('input[name="track_id"]').first()).toHaveValue('fixture-default');
  expect(await page.locator('html').evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  await page.getByRole('link', {name: 'Back to publishing'}).click();
  await page.getByRole('link', {name: 'Project settings'}).click();
  await page.getByRole('link', {name: 'Add Steam destination', exact: true}).click();
  await expect(page.getByRole('combobox', {name: /^Release track/})).toHaveValue('');
  await expect(page.getByRole('group', {name: 'New Steam destination'})).toBeVisible();
  await expect(page.getByRole('group', {name: 'GitHub release archive'})).toBeVisible();
});

test('publishing projects can be searched and opened at their build settings', async ({page}, info) => {
  await page.setViewportSize({width: 390, height: 900});
  const headers = (await page.request.get(origin + '/')).headers();
  await page.route(url => url.origin === origin && url.pathname === '/publishing', route =>
    route.fulfill({headers, body: publishingFragment('github-project-managed', '', new URL(route.request().url()).search.slice(1))}));
  await page.goto(origin + '/publishing');
  const search = page.locator('[data-publishing-project-search] input');
  await expect(search).toBeVisible();
  await page.screenshot({path: info.outputPath('projects-mobile.png'), fullPage: true});
  await search.fill('not found');
  await expect(page.getByText('No matches.', {exact: true})).toBeVisible();
  const standalone = page.getByRole('heading', {name: 'Standalone destinations'});
  await expect(standalone).toBeHidden();
  await search.fill('steam 125');
  await expect(standalone).toBeVisible();
  await expect(page.getByText('1 destination found')).toBeVisible();
  await expect(page.getByText('Steam · 123 / depots 124, 125')).toBeVisible();
  await search.fill('owner');
  await expect(page.getByText('2 projects and 1 destination found')).toBeVisible();
  const clear = page.getByRole('button', {name: 'Clear search', exact: true});
  await clear.click();
  await expect(search).toBeFocused();
  await expect(clear).toBeHidden();
  await expect(page.locator('[data-publishing-project]:visible')).toHaveCount(3);
  await search.fill('another');
  await search.press('Escape');
  await expect(search).toHaveValue('');
  await expect(page.getByRole('heading', {name: 'another game'})).toBeVisible();
  await search.fill('SNAKE itch.io web');
  await expect(standalone).toBeHidden();
  await expect(page.getByText('1 project found')).toBeVisible();
  await expect(page.getByRole('heading', {name: 'another game'})).toBeHidden();
  await page.getByRole('link', {name: 'snake game', exact: true}).press('Enter');
  await page.getByText('Manage release tracks and channels', {exact: true}).click();
  const live = page.getByRole('region', {name: 'Default', exact: true});
  const testing = page.getByRole('region', {name: 'Testing', exact: true});
  await expect(live.getByRole('button', {name: 'Choose GitHub release'})).toBeVisible();
  await expect(testing.getByRole('button', {name: 'Choose GitHub release'})).toBeVisible();
  const mobileTracks = await Promise.all([testing.boundingBox(), live.boundingBox()]);
  expect(mobileTracks[0].y).toBeLessThan(mobileTracks[1].y);
  await page.setViewportSize({width: 1180, height: 850});
  const wideTracks = await Promise.all([testing.boundingBox(), live.boundingBox()]);
  await page.screenshot({path: info.outputPath('project-tracks.png'), fullPage: true});
  expect(wideTracks[0].y).toBe(wideTracks[1].y);
  expect(wideTracks[0].x).toBeLessThan(wideTracks[1].x);
  await page.setViewportSize({width: 390, height: 900});
  await expect(page.getByRole('button', {name: 'Save track'})).toHaveCount(0);
  await live.getByRole('link', {name: 'itch.io · owner/snake:web', exact: true}).click();
  await page.getByRole('link', {name: 'Destination settings'}).click();
  const edit = page.getByRole('heading', {name: 'Destination and build sources'}).locator('..');
  await expect(edit.getByLabel('Release asset filename')).toBeVisible();
  await expect(edit.getByLabel('Destination name')).toBeInViewport();
  await page.reload();
  await expect(edit.getByLabel('Release asset filename')).toBeVisible();
  expect(await page.locator('html').evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
});

test('publishing track chooses a GitHub release with matching archives', async ({page}) => {
  await page.setViewportSize({width: 390, height: 900});
  const headers = (await page.request.get(origin + '/')).headers();
  await page.route(origin + '/publishing?group=fixture-project', route => route.fulfill({headers, body: publishingFragment('github-project-linked')}));
  await page.route(origin + '/actions/publishing/browse-track-releases', route => route.fulfill({
    headers, body: publishingFragment('github-project-track-releases', route.request().postData()),
  }));
  await page.route(origin + '/actions/publishing/rollout-start', route => {
    const fields = new URLSearchParams(route.request().postData());
    expect(fields.get('track')).toBe('fixture-default');
    expect(fields.get('version')).toBe('v1.2.3');
    expect(fields.get('source_revision')).toMatch(/^[a-f0-9]{64}$/);
    return route.fulfill({headers, body: publishingFragment('github-project-track-preparing', fields.toString())});
  });
  await page.goto(origin + '/publishing?group=fixture-project');
  await page.getByText('Manage release tracks and channels', {exact: true}).click();
  const track = page.getByRole('region', {name: 'Default', exact: true});
  await expect(track.getByRole('textbox', {name: 'GitHub release tag'})).toHaveCount(0);
  await track.getByRole('button', {name: 'Choose GitHub release'}).click();
  await expect(page.getByRole('heading', {name: 'Choose a GitHub release'})).toBeVisible();
  await expect(page.getByText('Archive unavailable')).toBeVisible();
  await expect(page.getByRole('button', {name: 'Prepare v2.0.0-rc.1'})).toHaveCount(0);
  await expect(page.getByRole('button', {name: 'Prepare v1.2.3'})).toBeVisible();
  expect(await page.locator('html').evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  const tag = page.getByRole('textbox', {name: 'GitHub release tag'});
  await tag.fill('v1.2.3');
  await tag.press('Enter');
  await expect(page.getByRole('heading', {name: 'v2.0.0-rc.1'})).toHaveCount(0);
  await expect(tag).toHaveValue('v1.2.3');
  await page.getByRole('button', {name: 'Prepare v1.2.3'}).click();
  await expect(page.getByText('Preparation queued')).toBeVisible();
  await expect(page.getByRole('button', {name: 'Upload', exact: true})).toHaveCount(0);
});

test('an itch.io track can ship a GitHub release without an archive pattern', async ({page}) => {
  await page.setViewportSize({width: 390, height: 900});
  const headers = (await page.request.get(origin + '/')).headers();
  const preparation = origin + '/publishing?preparation=fixture-preparation';
  const target = origin + '/publishing/workflow-status?preparation=fixture-preparation';
  let pickedArchive;
  let uploads = 0;
  let finish;
  const ready = new Promise(resolve => { finish = resolve; });
  await page.route(origin + '/publishing?group=*', route =>
    route.fulfill({headers, body: publishingFragment('itch-release-flow-project')}));
  await page.route(origin + '/actions/publishing/browse-releases', route =>
    route.fulfill({headers, body: publishingFragment('itch-release-flow-picker', route.request().postData())}));
  await page.route(origin + '/actions/publishing/prepare', route => {
    pickedArchive = route.request().postData();
    const fields = new URLSearchParams(pickedArchive);
    expect(fields.get('archive')).toMatch(/^[a-f0-9]{64}\|snake-web-v1\.2\.3\.zip$/);
    expect(fields.get('confirmation')).toBeNull();
    // Playwright follows a fulfilled redirect without running a second page route.
    return route.fulfill({headers, body: publishingFragment('itch-release-flow-queued', pickedArchive)});
  });
  await page.route(preparation, route => route.fulfill({headers, body: publishingFragment('itch-release-flow-queued', pickedArchive)}));
  await page.route(target, async route => {
    await ready;
    return route.fulfill({contentType: 'text/html', body: publishingFragment('itch-release-flow-ready', pickedArchive)});
  });
  await page.route(origin + '/actions/publishing/upload', route => {
    uploads += 1;
    const fields = new URLSearchParams(route.request().postData());
    expect(fields.has('confirmation')).toBe(false);
    expect(fields.get('artifact')).toBeTruthy();
    return route.fulfill({contentType: 'text/plain', body: 'Fixture itch.io upload queued'});
  });

  await page.goto(origin + '/publishing?group=snake');
  await page.getByText('Manage release tracks and channels', {exact: true}).click();
  const testing = page.getByRole('region', {name: 'Testing'});
  await testing.getByRole('button', {name: 'Choose GitHub release'}).click();
  await expect(page.getByText('owner/snake:web-test', {exact: true})).toBeVisible();
  await expect(page.getByRole('combobox', {name: 'Archive for v1.2.3'})).toHaveValue(/snake-web-v1\.2\.3\.zip$/);
  await page.getByRole('button', {name: 'Prepare build'}).click();
  // The fixture returns a document in place of the production redirect.
  // Let its deferred script finish before opening the preparation URL.
  await page.waitForURL(origin + '/actions/publishing/prepare', {waitUntil: 'load'});
  await page.goto(preparation);
  await expect(page.getByText('You can upload it here when preparation finishes.')).toBeVisible();
  expect(uploads).toBe(0);
  finish();
  const publish = page.getByRole('button', {name: 'Publish to itch.io'});
  await expect(publish).toBeVisible();
  expect(await page.locator('html').evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  await publish.click();
  await expect(page.getByText('Fixture itch.io upload queued')).toBeVisible();
  expect(uploads).toBe(1);
});

test('a private release preserves its tag while the operator checks and reconnects GitHub', async ({page, context}) => {
  await page.setViewportSize({width: 390, height: 900});
  const headers = (await page.request.get(origin + '/')).headers();
  let connected = false;
  await context.route(origin + '/credentials', route => route.fulfill({headers, body: publishingFragment('github-login-saved')}));
  await context.route(origin + '/actions/credentials/github-check', route =>
    route.fulfill({headers, body: publishingFragment('github-login-checking')}));
  await context.route(origin + '/actions/credentials/github-login', route => {
    connected = true;
    return route.fulfill({headers, body: publishingFragment('github-login-waiting')});
  });
  await context.route(origin + '/credentials/github-status', route => route.fulfill({
    contentType: 'text/html', body: publishingFragment(connected ? 'github-login-complete' : 'github-login-rejected'),
  }));
  await page.route(origin + '/publishing?group=fixture-project', route => route.fulfill({headers, body: publishingFragment('github-project-linked')}));
  await page.route(origin + '/actions/publishing/browse-track-releases', async route => {
    const body = route.request().postData();
    const tag = new URLSearchParams(body).get('tag');
    if (connected) expect(tag).toBe('v1.2.3');
    return route.fulfill({headers, body: publishingFragment(tag && !connected ?
      'github-project-track-rejected' : 'github-project-track-releases', body)});
  });
  await page.goto(origin + '/publishing?group=fixture-project');
  await page.getByText('Manage release tracks and channels', {exact: true}).click();
  await page.getByRole('button', {name: 'Choose GitHub release'}).click();
  const tag = page.getByRole('textbox', {name: 'GitHub release tag'});
  await tag.fill('v1.2.3');
  await tag.press('Enter');
  await expect(page.getByRole('alert')).toContainText('GitHub rejected the VM’s login');
  const [credentials] = await Promise.all([
    context.waitForEvent('page'), page.getByRole('link', {name: 'Open GitHub sign-in (new tab)'}).click(),
  ]);
  try {
    await credentials.getByRole('button', {name: 'Check GitHub access'}).click();
    await expect(credentials.getByRole('status').filter({hasText: 'The VM needs a fresh GitHub login'})).toBeVisible();
    await credentials.getByRole('button', {name: 'Reconnect GitHub'}).click();
    await expect(credentials.getByRole('status').filter({hasText: 'GitHub accepted the VM’s login for fixture-user'})).toBeVisible();
  } finally {
    await credentials.close();
  }
  await expect(tag).toHaveValue('v1.2.3');
  await page.getByRole('button', {name: 'Try again'}).click();
  await expect(page.getByRole('button', {name: 'Prepare v1.2.3'})).toBeVisible();
});

test('publishing handoff from Testing carries the same tag and resumes an existing Default rollout', async ({page}) => {
  await page.setViewportSize({width: 390, height: 900});
  const headers = (await page.request.get(origin + '/')).headers();
  await page.route(origin + '/publishing/rollout?id=completed-testing', route =>
    route.fulfill({headers, body: publishingFragment('github-project-track-handoff')}));
  await page.route(origin + '/publishing/rollout?id=completed-testing-with-default', route =>
    route.fulfill({headers, body: publishingFragment('github-project-track-handoff-existing')}));
  await page.route(origin + '/actions/publishing/browse-track-releases', route => {
    const fields = new URLSearchParams(route.request().postData());
    expect(fields.get('track')).toBe('fixture-default');
    expect(fields.get('tag')).toBe('v1.2.3');
    return route.fulfill({headers, body: publishingFragment('github-project-track-resume', fields.toString())});
  });
  await page.goto(origin + '/publishing/rollout?id=completed-testing');
  await expect(page.getByRole('heading', {name: 'Testing rollout · v1.2.3'})).toBeVisible();
  const handoff = page.getByRole('button', {name: 'Check Default archives'});
  await handoff.focus();
  await handoff.press('Enter');
  await expect(page.getByRole('textbox', {name: 'GitHub release tag'})).toHaveValue('v1.2.3');
  const resume = page.getByRole('link', {name: 'Open rollout for v1.2.3'});
  await expect(resume).toBeVisible();
  await expect(page.getByRole('button', {name: 'Prepare v1.2.3'})).toHaveCount(0);
  const next = await resume.getAttribute('href');
  expect(next).toMatch(/^\/publishing\/rollout\?id=[a-f0-9]{40}$/);
  await page.goto(origin + '/publishing/rollout?id=completed-testing-with-default');
  const openDefault = page.getByRole('link', {name: 'Open Default rollout'});
  await expect(openDefault).toHaveAttribute('href', next);
  expect(await page.locator('html').evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  await page.route(origin + next, route => {
    expect(route.request().method()).toBe('GET');
    return route.fulfill({headers, body: publishingFragment('github-project-track-resumed', 'track=fixture-default&tag=v1.2.3')});
  });
  await openDefault.click();
  await expect(page).toHaveURL(origin + next);
  await expect(page.getByRole('heading', {name: 'Default rollout · v1.2.3'})).toBeVisible();
  await expect(page.getByText('Preparation queued')).toBeVisible();
  await expect(page.getByRole('button', {name: 'Upload', exact: true})).toHaveCount(0);
});

test('publishing track links channels and uploads a coordinated rollout', async ({page}) => {
  await page.setViewportSize({width: 390, height: 900});
  const root = await page.request.get(origin + '/');
  let statusMode = 'rollout-ready';
  await page.route(url => url.origin === origin && url.pathname === '/publishing', route => route.fulfill({
    headers: root.headers(), body: publishingFragment('rollout-project', '', new URL(route.request().url()).search.slice(1)),
  }));
  for (const [url, mode] of [
    ['/actions/publishing/track-save', 'rollout-track'],
    ['/actions/publishing/rollout-start', 'rollout-preparing'], ['/actions/publishing/rollout-approve', 'rollout-uploading'],
    ['/actions/publishing/rollout-itch-check', 'rollout-checking'],
    ['/actions/publishing/rollout-steam', 'rollout-recorded'],
  ]) {
    await page.route(origin + url, async route => {
      const posted = new URLSearchParams(route.request().postData());
      if (mode === 'rollout-uploading') {
        expect(posted.get('revision')).toMatch(/^[a-f0-9]{64}$/);
        statusMode = 'rollout-processing';
      }
      if (mode === 'rollout-checking') {
        expect(posted.get('destination')).toBe('qa');
        statusMode = 'rollout-steam';
      }
      await route.fulfill({headers: root.headers(), body: publishingFragment(mode, posted.toString())});
    });
  }
  await page.route(origin + '/publishing/rollout-status?*', route =>
    route.fulfill({contentType: 'text/html', body: publishingFragment(statusMode)}));
  await page.goto(origin + '/publishing');
  await page.getByRole('link', {name: 'Example Game', exact: true}).click();
  await page.getByRole('link', {name: 'Project settings'}).click();
  const project = page.getByRole('main');
  await project.getByRole('textbox', {name: 'Track name'}).fill('Testing');
  await project.getByRole('combobox', {name: 'Steam destination'}).selectOption('steam');
  await project.getByRole('checkbox', {name: 'owner/game:test', exact: true}).check();
  await project.getByRole('button', {name: 'Add track'}).click();
  await expect(page.getByRole('alert')).toContainText('enter its branch');
  await expect(project.getByRole('textbox', {name: 'Track name'})).toHaveValue('Testing');
  await expect(project.getByRole('combobox', {name: 'Steam destination'})).toHaveValue('steam');
  await expect(project.getByRole('checkbox', {name: 'owner/game:test', exact: true})).toBeChecked();
  await project.getByRole('textbox', {name: 'Steam branch'}).fill('testing');
  await project.getByRole('button', {name: 'Add track'}).click();
  await expect(project.getByRole('link', {name: 'Steam · beta · testing · App 123'})).toBeVisible();
  await expect(project.getByRole('link', {name: 'itch.io · owner/game:test'})).toHaveAttribute('href', '/publishing?destination=qa');
  await project.getByRole('textbox', {name: 'Build version'}).fill('v1');
  await project.getByRole('button', {name: 'Prepare rollout'}).click();
  await expect(page.getByRole('heading', {name: 'Testing rollout · v1'})).toBeVisible();
  await expect(page.getByRole('link', {name: 'Back to release track'})).toHaveAttribute('href', /^\/publishing\?track=.*#publishing-track-/);
  await expect(page.getByText('The builds are ready. Upload them below.')).toBeVisible();
  const upload = page.getByRole('button', {name: 'Upload', exact: true});
  await expect(upload).toBeVisible();
  const prepared = page.getByRole('link', {name: 'Inspect prepared build (new tab)'}).first();
  await expect(prepared).toHaveAttribute('href', /^\/publishing\?build=[a-z0-9]+#build-[a-z0-9]+$/);
  await expect(prepared).toHaveAttribute('target', '_blank');
  await upload.click();
  await expect(page.getByText('itch.io processing is still pending at last check')).toBeVisible();
  await expect(page.getByRole('button', {name: 'Record Steam switch'})).toBeVisible();
  await page.getByRole('button', {name: 'Check itch.io again'}).click();
  await expect(page.getByText('Current at last itch.io check')).toBeVisible();
  const steamworks = page.getByRole('link', {name: 'Steamworks Builds & Betas'});
  await expect(steamworks).toHaveAttribute('href', 'https://partner.steamgames.com/apps/builds/123');
  await page.getByRole('textbox', {name: 'Live Steam BuildID'}).fill('456');
  await page.getByRole('button', {name: 'Record Steam switch'}).click();
  await expect(page.getByText('Switch recorded', {exact: true})).toBeVisible();
  expect(await page.locator('html').evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
});

test('rollout refresh keeps a focused upload only for the same revision', async ({page}) => {
  await page.clock.install();
  await page.clock.pauseAt(new Date(Date.now() + 1000));
  const headers = (await page.request.get(origin + '/')).headers();
  const url = origin + '/publishing/rollout?id=fixture-review';
  const html = publishingFragment('rollout-review');
  const initial = html.replace('data-rollout-content data-active="false"', 'data-rollout-content data-active="true"');
  const revision = 'f'.repeat(64);
  const changed = html.replace(/name="revision" value="[^"]+"/, `name="revision" value="${revision}"`);
  let polls = 0;
  await page.route(url, route => route.fulfill({headers, body: initial}));
  await page.route(origin + '/publishing/rollout-status?*', async route => {
    const same = initial.replace('data-rollout-content', 'data-rollout-content data-refreshed');
    await route.fulfill({contentType: 'text/html', body: ++polls === 1 ? same : changed});
  });
  await page.goto(url);
  const content = page.locator('[data-rollout-content]');
  const upload = content.getByRole('button', {name: 'Upload', exact: true});
  await upload.focus();
  await page.clock.runFor(501);
  await expect(content).toHaveAttribute('data-refreshed', '');
  await expect(upload).toBeFocused();
  await page.clock.runFor(2501);
  await expect(content.locator('form[action$="/rollout-approve"] [name=revision]')).toHaveValue(revision);
  await expect(content).toBeFocused();
});

test('publishing rollout resumes after an earlier upload is reconciled', async ({page}) => {
  const headers = (await page.request.get(origin + '/')).headers();
  const url = origin + '/publishing/rollout?id=fixture-recovery';
  let reconciled = false;
  await page.route(url, route => route.fulfill({headers, body: publishingFragment('rollout-reconcile')}));
  await page.route(origin + '/publishing/rollout-status?*', route =>
    route.fulfill({contentType: 'text/html', body: publishingFragment(reconciled ? 'rollout-ready' : 'rollout-reconcile')}));
  await page.goto(url);
  const recovery = page.getByRole('link', {name: 'Open upload to reconcile (new tab)'});
  await expect(recovery).toHaveAttribute('href', /^\/publishing\?run=[a-f0-9]+#run-[a-f0-9]+$/);
  await expect(page.getByText('Uploads to Steam App 123.', {exact: true})).toBeVisible();
  await recovery.focus();
  reconciled = true;
  await expect(page.getByText('Uploads to Steam App 123, owner/game:test.', {exact: true})).toBeVisible({timeout: 15000});
  await expect(recovery).toHaveCount(0);
  await expect(page.locator('[data-rollout-content]')).toBeFocused();
  await expect(page).toHaveURL(url);
});

test('publishing rollout restores a missing archive and offers the upload on the same page', async ({page}) => {
  await page.setViewportSize({width: 390, height: 900});
  const headers = (await page.request.get(origin + '/')).headers();
  const url = origin + '/publishing/rollout?id=fixture-archive';
  let mode = 'rollout-archive-missing';
  await page.route(url, route => route.fulfill({headers, body: publishingFragment('rollout-archive-missing')}));
  await page.route(origin + '/publishing/rollout-status?*', route => route.fulfill({
    contentType: 'text/html', body: publishingFragment(mode),
  }));
  await page.route(origin + '/actions/publishing/rollout-restore', route => {
    const posted = new URLSearchParams(route.request().postData());
    expect(posted.get('artifact')).toMatch(/^[a-f0-9]+$/);
    expect(posted.get('confirmation')).toBeNull();
    return route.fulfill({headers, body: publishingFragment('rollout-archive-queued')});
  });
  await page.goto(url);
  await expect(page.getByText('Uploads to Steam App 123.', {exact: true})).toBeVisible();
  await page.getByRole('button', {name: 'Restore archive from GitHub'}).click();
  await expect(page.getByText('Archive restore queued', {exact: true})).toBeVisible();
  await expect(page.getByText('Uploads to Steam App 123.', {exact: true})).toBeVisible();
  mode = 'rollout-ready';
  await expect(page.getByText('Uploads to Steam App 123, owner/game:test.', {exact: true})).toBeVisible();
  await expect(page.getByRole('button', {name: 'Upload', exact: true})).toBeVisible();
  await expect(page).toHaveURL(origin + '/actions/publishing/rollout-restore');
});

test('publishing rollout clears itch.io processing failure for another upload', async ({page}) => {
  const headers = (await page.request.get(origin + '/')).headers();
  const url = origin + '/publishing/rollout?id=fixture-itch-retry';
  await page.route(url, route => route.fulfill({headers, body: publishingFragment('rollout-itch-failed')}));
  await page.route(origin + '/actions/publishing/rollout-itch-allow-retry', route => {
    const posted = new URLSearchParams(route.request().postData());
    expect(posted.get('run')).toMatch(/^[a-f0-9]+$/);
    expect(Number(posted.get('observed_at'))).toBeGreaterThan(0);
    return route.fulfill({headers, body: publishingFragment('rollout-itch-retry')});
  });
  await page.goto(url);
  await expect(page.getByText('itch.io processing failed', {exact: true})).toBeVisible();
  await expect(page.getByRole('button', {name: 'Upload', exact: true})).toHaveCount(0);
  await page.getByRole('button', {name: 'Record failed processing and allow retry'}).click();
  await expect(page.getByText('Upload the remaining builds below.')).toBeVisible();
  await expect(page.getByRole('button', {name: 'Upload', exact: true})).toBeVisible();
  await expect(page.getByText('Uploads to owner/game:test.', {exact: true})).toBeVisible();
  await expect(page.getByRole('button', {name: 'Record Steam switch'})).toBeVisible();
});

test.describe('status agent review', () => {
  test.use({scenario: 'full'});
  test('status summaries preserve an open follow-up review when activity changes', async ({page, development: dev}) => {
    await page.goto(dev.url + '/agents?view=tasks');
    const sample = page.getByRole('article', {name: 'Example inspection', exact: true});
    await sample.getByRole('button', {name: 'Run once', exact: true}).click();
    await expect.poll(async () => {
      await page.reload();
      return sample.getByRole('link', {name: 'View latest result', exact: true}).count();
    }).toBe(1);
    await sample.getByRole('link', {name: 'View latest result', exact: true}).click();
    await page.getByRole('link', {name: 'Review follow-up task', exact: true}).click();
    const url = page.url();
    const form = page.locator('.agent-form');
    const ticket = await form.locator('input[name="source_run_id"]').inputValue();
    const prompt = form.locator('textarea[name="prompt"]');
    await prompt.fill('Unsaved reviewed prompt');
    await prompt.focus();
    const activity = page.locator('[data-panel-resource="agents"]');
    await page.route(dev.url + '/api/panel/v1/agents', route => route.fulfill({json: observation('agents', {
      running: 1, queued: 2, saved: 3, paused: 0, latest: 'completed', started_at: Date.now() / 1000 - 15, scheduler_error: false,
    }, {interval_seconds: 5})}));
    const posts = [];
    page.on('request', request => { if (request.method() === 'POST') posts.push(request.url()); });
    // Refresh with the keyboard without changing focus in the editable form.
    await activity.locator('[data-panel-refresh]').evaluate(element => element.click());
    await expect(activity.locator('[data-panel-summary]')).toContainText('1 running · 2 queued');
    await expect(activity.locator('[data-panel-elapsed]')).toHaveText(/\d+s elapsed/);
    await expect(prompt).toHaveValue('Unsaved reviewed prompt');
    await expect(prompt).toBeFocused();
    await expect(form.locator('input[name="source_run_id"]')).toHaveValue(ticket);
    await expect(page.getByText(/Inspect changed runs or review requests again/)).toBeVisible();
    expect(page.url()).toBe(url);
    expect(posts).toEqual([]);
  });

  test('local service filters follow recovery without moving keyboard focus', async ({page, development: dev}) => {
    const metrics = [
      {label: 'Synthetic web service', value: 'failed', description: 'Synthetic failure'},
      {label: 'Synthetic SSH service', value: 'active', description: 'Running'},
    ];
    await page.route(dev.url + '/api/panel/v1/services', route =>
      route.fulfill({json: observation('services', {metrics})}));
    await page.goto(dev.url + '/services?load=1');
    const services = page.locator('[data-panel-resource="services"]');
    const refresh = services.locator('[data-panel-refresh]');
    await refresh.click();
    await expect(services.locator('[data-service-summary]')).toHaveText('2 records · 1 failed');
    const filter = page.getByRole('checkbox', {name: 'Hide active services'});
    await filter.check();
    await expect(services.locator('.metric:visible')).toHaveCount(1);
    const errors = services.getByRole('link', {name: /Load errors/});
    await errors.focus();
    metrics[0].value = 'active';
    await refresh.evaluate(button => button.click());
    await expect(services.locator('[data-service-summary]')).toHaveText('2 records · All active');
    await expect(errors).toBeFocused();
    await filter.focus();
    await expect(services.locator('.service-clear')).toBeVisible();
    await filter.uncheck();
    await expect(services.locator('.metric:visible')).toHaveCount(2);
  });

  test('web report viewer keeps files local and distinguishes budget warnings', async ({page, development: dev}) => {
    await page.setViewportSize({width: 320, height: 800});
    await page.goto(dev.url + '/admin?view=activity');
    await page.getByRole('link', {name: 'Web reports'}).click();
    const input = page.getByLabel('Choose files', {exact: true});
    await expect(input).toBeEnabled();
    const requests = [];
    page.on('request', request => {
      if (!request.url().startsWith(dev.url + '/__dev__/')) requests.push(request.url());
    });
    const upload = (name, data) => ({name, mimeType: 'application/json', buffer: Buffer.from(JSON.stringify(data))});
    const visit = {transfer_bytes: 12000, requests: 3, ready_ms: 36};
    const check = {schema_version: 1, ok: false, kind: 'page_check', issue: 'page_check_failed',
      runs: [{name: 'filter', width: 320, checks: 2, steps_completed: 1, ok: false, overflow_px: 40,
        findings: [{issue: 'horizontal_overflow', step: 1, count: 1}]}]};
    const performance = {schema_version: 1, measurement_version: 3, ok: true, comparable: true,
      runs: 3, errors: {}, baseline_build: 'old', build: '<img src="/should-not-load">',
      visits: {phone: {first: visit, repeat: visit}},
      changes: {phone: {first: {transfer_bytes: {change: 1025}}, repeat: {requests: {change: -1}}}},
      budget: {complete: true, enforced: false,
        exceeded: [{screen: 'phone', visit: 'first', metric: 'transfer_bytes', increase: 1025, limit: 1024}]}};
    const build = {schema_version: 1, files: 4, total_bytes: 12000, coverage_complete: true, ok: true, findings: []};
    const delivery = {schema_version: 1, ok: true, pages: [{}], findings: [], coverage_complete: true};
    await input.setInputFiles([upload('checks.json', check), upload('compare.json', performance),
      upload('release.json', {schema_version: 1, ok: true, stage: 'delivery', build, delivery}),
      upload('unsupported.json', {schema_version: 1, ok: true})]);
    const results = page.getByRole('region', {name: 'Report results'});
    await expect(page.locator('#report-status')).toHaveText('4 files · 3 to review');
    await expect(results).toContainText('Step 1 · horizontal overflow (40 px)');
    await expect(results).toContainText('Advisory limit exceeded');
    await expect(results).toContainText('+1,025 B');
    await expect(results).toContainText('Delivery checked on 1 page');
    await expect(results).toContainText('Cannot open report');
    await expect(results.locator('img')).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);
    expect(requests).toEqual([]);
    await page.getByRole('button', {name: 'Clear reports'}).click();
    await expect(results).toBeEmpty();
    await expect(input).toBeFocused();
    await input.setInputFiles([upload('missing.json', {...performance, comparable: false,
      budget: {complete: false, enforced: true, exceeded: []}, ok: false})]);
    await expect(results).toContainText('Enforced budget incomplete');
    await expect(results).not.toContainText('+1,025 B');
  });

  test('panel serves only the script for each active view', async ({page, development: dev}) => {
    const seen = new Set();
    for (const [path, budget] of [['/admin', 5000], ['/', 45000], ['/publishing', 45000], ['/web-reports', 16000]]) {
      const asset = page.waitForResponse(r => r.url().startsWith(dev.url + '/assets/panel-refresh.js?v='));
      const document = await page.goto(dev.url + path);
      const response = await asset;
      const bytes = await response.body();
      const hash = createHash('sha256').update(bytes).digest();
      expect(bytes.length).toBeLessThan(budget);
      expect(response.url()).toBe(dev.url + '/assets/panel-refresh.js?v=' + hash.toString('hex'));
      expect(response.headers()['cache-control']).toContain('immutable');
      const integrity = 'sha256-' + hash.toString('base64');
      await expect(page.locator('script[src^="/assets/panel-refresh.js"]')).toHaveAttribute('integrity', integrity);
      expect(document.headers()['content-security-policy']).toContain("'" + integrity + "'");
      seen.add(integrity);
    }
    expect(seen.size).toBe(4);
  });

  test('on-demand logs localize absolute timestamps without starting status polling', async ({page, development: dev}) => {
    const reads = [];
    page.on('request', request => {
      if (request.url().startsWith(dev.url + '/api/panel/v1/')) reads.push(request.url());
    });
    await page.clock.install();
    await page.goto(dev.url + '/logs?service=nginx.service&load=1');
    const time = page.locator('.journal-entry time[data-local-time]');
    await expect(time).toHaveAttribute('title', '2026-01-01T09:00:00+00:00');
    const local = await time.evaluate(el => new Intl.DateTimeFormat(undefined, {
      year: 'numeric', month: 'short', day: 'numeric',
      hour: 'numeric', minute: '2-digit', second: '2-digit', timeZoneName: 'short',
    }).format(new Date(el.dateTime)));
    await expect(time).toHaveText(local, {timeout: 2000});
    await page.clock.runFor(60000);
    expect(reads).toEqual([]);
  });

  test('maintenance check times use the browser zone while daily AI limits use UTC', async ({page, development: dev}) => {
    await page.goto(dev.url + '/maintenance-agent');
    await page.getByRole('button', {name: 'Check once now', exact: true}).click();
    const checked = page.locator('.maintenance-record time[data-local-time]').first();
    const local = await checked.evaluate(el => new Intl.DateTimeFormat(undefined, {
      year: 'numeric', month: 'short', day: 'numeric',
      hour: 'numeric', minute: '2-digit', second: '2-digit', timeZoneName: 'short',
    }).format(new Date(el.dateTime)));
    await expect(checked).toHaveText(local);
    await expect(page.locator('footer')).toContainText('daily AI limits use UTC');
  });

  test('status web summaries retain their service links and fit narrow light and dark layouts', async ({page, development: dev}, info) => {
    await page.goto(dev.url);
    const services = page.locator('[data-panel-resource="web"]');
    const card = services.locator('[data-panel-service]').first();
    const id = await card.getAttribute('data-panel-service');
    const link = await card.getAttribute('href');
    await page.route(dev.url + '/api/panel/v1/web', route => route.fulfill({json: observation('web', {
      total: 1, counts: {ready: 0, attention: 0, unavailable: 1, unchecked: 0},
      services: [{id, status: 'unavailable', text: 'Not responding'}],
    })}));
    await services.locator('[data-panel-refresh]').click();
    await expect(services.locator('[data-web-summary]')).toHaveText('1 service · 0 responding · 1 needs attention');
    await expect(page.locator('[data-focus="web"]')).toHaveText('Check 1 web service');
    await expect(services.getByRole('button', {name: 'Reload links'})).toBeVisible();
    await expect(page.locator('[data-panel-pause]:visible')).toHaveCount(1);
    await expect(card).toHaveAttribute('href', link);
    for (const colorScheme of ['light', 'dark']) for (const width of [1440, 390]) {
      await page.emulateMedia({colorScheme});
      await page.setViewportSize({width, height: 900});
      expect(await page.locator('html').evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
      await page.screenshot({path: info.outputPath(`status-${colorScheme}-${width}.png`), fullPage: true});
    }
    await reloadSection(page, 'Reload links', 'services-heading');
  });
});

test.describe('audit coverage', () => {
  test.use({scenario: 'degraded'});
  test('missing exports, new warnings and recovery stay distinct from loaded history', async ({page, development: dev}, info) => {
    await page.goto(dev.url);
    const audit = page.locator('[data-panel-resource="audit"]');
    const section = page.getByRole('region', {name: 'System audit log'});
    const alert = page.locator('[data-focus="audit"]');
    await expect(alert).toHaveText('Check audit coverage');
    await alert.click();
    await expect(section).not.toContainText('0 events');
    await expect(section.getByRole('link', {name: 'Inspect audit service'})).toHaveAttribute('href', '/logs?service=auditd.service');
    await page.setViewportSize({width: 360, height: 900});
    await section.screenshot({path: info.outputPath('audit-mobile.png')});
    let next = observation('audit', {applicable: true, events: 3, flagged: 1});
    await page.route(dev.url + '/api/panel/v1/audit', route => route.fulfill({json: next}));
    const refresh = audit.locator('[data-panel-refresh]');
    await refresh.click();
    await expect(alert).toHaveText('Review 1 audit event');
    await expect(audit.locator('[data-panel-summary]')).toHaveText('3 events in the export · 1 warning/error event');
    await expect(audit.locator('[data-audit-change]')).toBeVisible();
    await expect(section.getByText('Synthetic audit collector unavailable')).toBeVisible();
    next = observation('audit', {applicable: true, events: 1, flagged: 0});
    await refresh.click();
    await expect(alert).toBeHidden();
    await expect(audit.locator('[data-panel-summary]')).toHaveText('1 event in the export');
    next = observation('audit', {applicable: true, events: null, flagged: null}, {freshness: 'unavailable', observed_at: null});
    await refresh.click();
    await expect(audit.locator('[data-panel-summary]')).toHaveText('Last known · 1 event in the export');
    await expect(audit).toHaveAttribute('data-source-health', 'unavailable');
    await expect(alert).toHaveText('Check audit coverage');
    await reloadSection(page, 'Reload event history', 'audit-heading');
  });
});

test.describe('mounted storage warnings', () => {
  test.use({scenario: 'degraded'});
  test('storage alerts target the snapshot and update without replacing rows or stealing focus', async ({page, development: dev}, info) => {
    await page.goto(dev.url);
    const section = page.getByRole('region', {name: 'Mounted storage', exact: true});
    const focus = page.locator('[data-focus="mounts"]');
    await expect(page.locator('[data-focus="host"]')).toHaveText('Check Memory');
    await expect(focus).toHaveText('2 filesystems at 80% or more · 2 critical');
    await focus.click();
    await expect(section.getByRole('heading')).toBeInViewport();
    await expect(section.getByRole('meter', {name: '/srv/project archive inodes used'})).toHaveAttribute('value', '97');
    await expect(section.getByText('Not reported', {exact: true})).toBeVisible();
    await expect(section.getByText('Critical', {exact: true})).toHaveCount(2);
    await expect(section.getByRole('link', {name: 'Inspect root filesystem'})).toHaveAttribute('href', '/storage');
    for (const [width, colorScheme] of [[1280, 'light'], [360, 'dark']]) {
      await page.setViewportSize({width, height: 900});
      await page.emulateMedia({colorScheme});
      await expect(section).toBeVisible();
      await section.screenshot({path: info.outputPath('mounts-' + width + '.png')});
    }
    await page.setViewportSize({width: 320, height: 900});
    await page.evaluate(() => {document.documentElement.style.fontSize = '200%';});
    expect(await section.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
    const initial = JSON.parse(await host(page).getAttribute('data-panel-snapshot'));
    expect(JSON.stringify(initial)).not.toMatch(/vda1|project archive/);
    const rows = await section.locator('tbody').innerHTML();
    const time = await section.locator('time').getAttribute('datetime');
    const current = initial.data;
    await page.route(dev.url + '/api/panel/v1/host', route => route.fulfill({json: observation('host', current)}));
    const reload = section.getByRole('button', {name: 'Reload mount details'});
    await reload.focus();
    const refresh = () => host(page).locator('[data-panel-refresh]').evaluate(button => button.click());
    current.mounts.critical = 0;
    current.mounts.attention = 0;
    current.metrics.find(row => row.label === 'Root disk').value = '30% used';
    await refresh();
    await expect(focus).toBeHidden();
    await expect(section.locator('[data-mount-change]')).toBeVisible();
    current.mounts.attention = 1;
    await refresh();
    await expect(focus).toHaveText('1 filesystem at 80% or more');
    await expect(reload).toBeFocused();
    expect(await section.locator('tbody').innerHTML()).toBe(rows);
    await expect(section.locator('time')).toHaveAttribute('datetime', time);
  });
});

test.describe('status Proxmox snapshot', () => {
  test.use({scenario: 'proxmox'});
  test('Proxmox copies the chosen address and selects it when clipboard access fails', async ({page, development: dev}) => {
    await page.addInitScript(() => {
      Object.defineProperty(navigator, 'clipboard', {value: {writeText: async text => {
        if (window.copiedAddress) throw new Error('Clipboard unavailable');
        window.copiedAddress = text;
      }}});
    });
    await page.goto(dev.url + '/?pve_q=build');
    const rows = page.locator('.pve-address');
    await rows.first().getByRole('button', {name: 'Copy'}).click();
    await expect(rows.first().getByRole('status')).toHaveText('Address copied.');
    expect(await page.evaluate(() => window.copiedAddress)).toBe('192.0.2.100');
    await rows.last().getByRole('button', {name: 'Copy'}).click();
    await expect(rows.last().getByRole('status')).toContainText('Address selected');
    const field = rows.last().getByRole('textbox');
    await expect(field).toBeFocused();
    expect(await field.evaluate(el => el.value.slice(el.selectionStart, el.selectionEnd))).toBe('2001:db8::100');
  });

  test('status inventory summaries preserve filters and the detailed page-load snapshot', async ({page, development: dev}) => {
    await page.goto(dev.url + '/?pve_q=build');
    const resource = page.locator('[data-panel-resource="proxmox"]');
    for (let attempt = 0; attempt < 2; attempt++) {
      await reloadSection(page, 'Reload mount details', 'filesystems-heading');
      expect(new URL(page.url()).searchParams.get('pve_q')).toBe('build');
    }
    const details = await resource.locator('.proxmox-panel').innerHTML();
    await page.getByLabel('Search name or VMID', {exact: true}).fill('Unsaved filter');
    await page.getByLabel('Search name or VMID', {exact: true}).focus();
    await page.route(dev.url + '/api/panel/v1/proxmox', route => route.fulfill({json: observation('proxmox', {guests: 10, running: 7})}));
    await resource.locator('[data-panel-refresh]').evaluate(element => element.click());
    await expect(resource.locator('[data-panel-summary]')).toHaveText('7 running · 10 reported guests and templates');
    await expect(page.getByLabel('Search name or VMID', {exact: true})).toHaveValue('Unsaved filter');
    await expect(page.getByLabel('Search name or VMID', {exact: true})).toBeFocused();
    expect(await resource.locator('.proxmox-panel').innerHTML()).toBe(details);
    expect(page.url()).toContain('pve_q=build');
  });
});

test('panel loads one same-origin script with matching response, integrity and policy hashes', async ({page}) => {
  const scripts = [];
  page.on('response', response => {
    if (response.request().resourceType() === 'script') scripts.push(response);
  });
  const document = await page.goto(origin);
  expect(scripts).toHaveLength(1);
  const hash = createHash('sha256').update(await scripts[0].body()).digest();
  const digest = 'sha256-' + hash.toString('base64');
  expect(scripts[0].url()).toBe(origin + '/assets/panel-refresh.js?v=' + hash.toString('hex'));
  expect(scripts[0].headers()['cache-control']).toBe('private, max-age=31536000, immutable');
  expect(document.headers()['cache-control']).toBe('no-store');
  await expect(page.locator('script[src]')).toHaveAttribute('integrity', digest);
  const policy = document.headers()['content-security-policy'].split(';').find(rule => rule.trim().startsWith('script-src '));
  expect(policy).toContain("'" + digest + "'");
});

const host = page => page.locator('[data-panel-resource="host"]');
async function controlled(page) {
  await page.clock.install();
  await page.clock.pauseAt(new Date(Date.now() + 1000));
  await page.goto(origin);
  await expect(host(page).locator('[data-update-controls]')).toBeVisible();
}
function observation(resource, data, overrides = {}) {
  return {schema: 1, resource, observed_at: new Date().toISOString(), freshness: 'fresh',
    interval_seconds: resource === 'storage' ? 5 : 30, stale_after_seconds: 90,
    warnings: [], data, revision: 'b'.repeat(64), ...overrides};
}
const memory = value => ({metrics: [{label: 'Memory', value, description: 'Synthetic host data', status: ''}]});

test('status polling updates values without navigation, focus or disclosure loss, and skips unchanged bodies', async ({page}) => {
  await controlled(page);
  const initial = JSON.parse(await host(page).getAttribute('data-panel-snapshot'));
  const sourceStamp = initial.observed_at;
  const requests = [];
  await page.route(api + 'host', async route => {
    requests.push(route.request().headers()['if-none-match']);
    if (requests.length === 1) return route.fulfill({json: observation('host', memory('83% used'), {observed_at: sourceStamp})});
    return route.fulfill({status: 304, headers: {'ETag': '"' + 'b'.repeat(64) + '"'}});
  });
  await page.locator('.trust-disclosure > summary').click();
  await page.locator('.trust-disclosure > summary').focus();
  const url = page.url();
  await page.clock.runFor(3001);
  await expect(host(page).locator('[data-panel-metric="Memory"] .metric-value')).toHaveText('83% used');
  await expect(page.locator('[data-focus="host"]')).toHaveText('Check Memory');
  await expect(host(page).locator('[data-panel-metric="Uptime"] .metric-value')).toHaveText('Unavailable');
  await expect(page.locator('.trust-disclosure')).toHaveAttribute('open', '');
  await expect(page.locator('.trust-disclosure > summary')).toBeFocused();
  await expect(host(page).locator('[data-panel-announcement]')).toContainText('status changed');
  const announcement = await host(page).locator('[data-panel-announcement]').textContent();
  await host(page).locator('[data-panel-refresh]').click();
  await expect.poll(() => requests.length).toBe(2);
  expect(requests[1]).toBe('"' + 'b'.repeat(64) + '"');
  await expect(host(page).locator('[data-panel-announcement]')).toHaveText(announcement);
  expect(page.url()).toBe(url);
  await page.clock.runFor(15000);
  expect(requests).toHaveLength(2);
  await expect(host(page).locator('[data-source-time]')).toContainText('ago');
  await expect(host(page).locator('[data-source-time]')).toHaveAttribute('datetime', sourceStamp);
});

test('status polling pause persists per tab, manual reads work paused, hidden tabs suspend and resume', async ({page, context}) => {
  await controlled(page);
  let reads = 0;
  await page.route(api + 'host', route => { reads++; return route.fulfill({json: observation('host', memory('50% used'))}); });
  await host(page).locator('[data-panel-pause]').focus();
  await page.keyboard.press('Enter');
  await expect(host(page)).toHaveAttribute('data-transport', 'paused');
  await page.clock.runFor(120000);
  expect(reads).toBe(0);
  await host(page).locator('[data-panel-refresh]').click();
  await expect.poll(() => reads).toBe(1);
  await expect(host(page)).toHaveAttribute('data-transport', 'paused');
  await page.goto(origin + '/storage?view=projects');
  await expect(page.locator('[data-panel-pause]')).toHaveText('Resume updates');
  await page.goto(origin);
  await expect(host(page).locator('[data-panel-pause]')).toHaveText('Resume updates');
  await host(page).locator('[data-panel-pause]').click();
  await page.clock.runFor(1001);
  await expect.poll(() => reads).toBe(2);
  // Deterministic document visibility also exercises Firefox's headless path.
  await page.evaluate(() => { Object.defineProperty(document, 'hidden', {configurable: true, get: () => true}); document.dispatchEvent(new Event('visibilitychange')); });
  await page.clock.runFor(300000);
  expect(reads).toBe(2);
  await page.evaluate(() => { Object.defineProperty(document, 'hidden', {configurable: true, get: () => false}); document.dispatchEvent(new Event('visibilitychange')); });
  await page.clock.runFor(1001);
  await expect.poll(() => reads).toBe(3);
  const other = await context.newPage();
  await other.goto(origin);
  await expect(host(other).locator('[data-panel-pause]')).toHaveText('Pause updates');
  await other.close();
  // A Back/Forward cache restoration keeps the old script closure, but must
  // honor pause changes made on another page in the same tab.
  await page.evaluate(() => {
    sessionStorage.setItem('basaltwater.panel.updates-paused', '1');
    window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}));
  });
  await expect(host(page)).toHaveAttribute('data-transport', 'paused');
  await expect(host(page).locator('[data-panel-pause]')).toHaveText('Resume updates');
  await page.clock.runFor(120000);
  expect(reads).toBe(3);
  await page.evaluate(() => {
    sessionStorage.setItem('basaltwater.panel.updates-paused', '0');
    window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}));
  });
  await expect(host(page).locator('[data-panel-pause]')).toHaveText('Pause updates');
  await page.clock.runFor(1001);
  await expect.poll(() => reads).toBe(4);
});

test('status polling bounds overlap and timeout, backs off on overload, honors retry hints and recovers', async ({page}) => {
  await controlled(page);
  let reads = 0, release;
  const held = new Promise(resolve => { release = resolve; });
  await page.route(api + 'host', async route => {
    reads++;
    if (reads === 1) { await held; return route.fulfill({json: observation('host', memory('60% used'))}).catch(() => {}); }
    if (reads === 2) return route.fulfill({status: 503, headers: {'Retry-After': '120'}});
    return route.fulfill({json: observation('host', memory('61% used'))});
  });
  await page.clock.runFor(3001);
  await expect.poll(() => reads).toBe(1);
  await host(page).locator('[data-panel-refresh]').click();
  expect(reads).toBe(1);
  await page.clock.runFor(30001);
  await expect(host(page)).toHaveAttribute('data-transport', 'connection-error');
  await expect(host(page).locator('[data-panel-metric="Memory"] .metric-value')).toHaveText('42% used');
  release();
  await host(page).locator('[data-panel-refresh]').click();
  await expect.poll(() => reads).toBe(2);
  await expect(host(page)).toHaveAttribute('data-transport', 'connection-error');
  await host(page).locator('[data-panel-refresh]').click();
  await page.clock.runFor(119000);
  expect(reads).toBe(2);
  await page.clock.runFor(30000);
  await expect.poll(() => reads).toBe(3);
  await expect(host(page).locator('[data-panel-metric="Memory"] .metric-value')).toHaveText('61% used');
  await expect(host(page)).toHaveAttribute('data-transport', 'current');
});

test('status polling retains retry deadlines and accurate feedback across tab switches', async ({page}) => {
  await controlled(page);
  let reads = 0;
  await page.route(api + 'host', route => {
    if (++reads === 1) return route.fulfill({status: 503, headers: {'Retry-After': '120'}});
    if (reads === 2) return route.fulfill({status: 503});
    return route.fulfill({json: observation('host', memory('61% used'))});
  });
  const region = host(page);
  await page.clock.runFor(3001);
  await expect(region).toHaveAttribute('data-transport', 'connection-error');
  await page.evaluate(() => {
    for (const hidden of [true, false]) {
      Object.defineProperty(document, 'hidden', {configurable: true, value: hidden});
      document.dispatchEvent(new Event('visibilitychange'));
    }
  });
  await page.clock.runFor(5000);
  expect(reads).toBe(1);
  await expect(region).toHaveAttribute('data-transport', 'connection-error', {timeout: 2000});
  await expect(region.locator('[data-panel-transport]')).toContainText('Retry after');
  await page.clock.runFor(120000);
  await expect.poll(() => reads).toBe(2);
  await expect(region.locator('[data-panel-transport]')).toContainText('retrying');
  // The next failure has no server hint. Resuming must respect local backoff too.
  await region.locator('[data-panel-pause]').click();
  await region.locator('[data-panel-pause]').click();
  await page.clock.runFor(5000);
  await expect(region.locator('[data-panel-transport]')).toContainText('Retry after');
  expect(reads).toBe(2);
  await region.locator('[data-panel-refresh]').click();
  await expect(region).toHaveAttribute('data-transport', 'current');
  expect(reads).toBe(3);
});

test('status polling separates missing, stale, future, partial and authorization state without erasing values', async ({page}) => {
  await controlled(page);
  // The page clock is paused; runner timestamps can advance into its future.
  const observed = await page.evaluate(() => Date.now());
  let next = observation('host', memory('70% used'), {observed_at: null, freshness: 'unknown'});
  let reads = 0;
  await page.route(api + 'host', route => { reads++; return next === null ? route.fulfill({status: 403}) : route.fulfill({json: next}); });
  async function update() {
    const before = reads;
    await host(page).locator('[data-panel-refresh]').click();
    await expect.poll(() => reads).toBe(before + 1);
    await expect(host(page)).not.toHaveAttribute('data-transport', 'updating');
  }
  await update();
  await expect(host(page)).toHaveAttribute('data-source-health', 'unknown');
  next = observation('host', memory('71% used'), {observed_at: new Date(observed - 1000000).toISOString(), freshness: 'stale'});
  await update();
  await expect(host(page)).toHaveAttribute('data-source-health', 'stale');
  next = observation('host', memory('72% used'), {observed_at: new Date(observed + 600000).toISOString()});
  await update();
  await expect(host(page)).toHaveAttribute('data-source-health', 'unknown');
  next = observation('host', memory('73% used'), {observed_at: new Date(observed).toISOString(), freshness: 'incomplete', warnings: ['Collection is incomplete.']});
  await update();
  await expect(host(page)).toHaveAttribute('data-source-health', 'incomplete');
  await expect(host(page).locator('[data-source-warnings]')).toHaveText('Collection is incomplete.');
  next = observation('host', {metrics: [...memory('99% used').metrics, {label: 'Incomplete'}]});
  await update();
  await expect(host(page)).toHaveAttribute('data-transport', 'connection-error');
  await expect(host(page).locator('[data-panel-metric="Memory"] .metric-value')).toHaveText('73% used');
  next = observation('host', {metrics: []}, {freshness: 'unavailable'});
  await update();
  await expect(host(page)).toHaveAttribute('data-source-health', 'unavailable');
  await expect(host(page).locator('[data-panel-metric="Memory"] .metric-value')).toHaveText('73% used');
  next = null;
  await update();
  await expect(host(page)).toHaveAttribute('data-transport', 'authorization-error');
  const stopped = reads;
  await host(page).locator('[data-panel-pause]').click();
  await host(page).locator('[data-panel-pause]').click();
  await page.evaluate(() => { Object.defineProperty(document, 'hidden', {configurable: true, get: () => true}); document.dispatchEvent(new Event('visibilitychange')); });
  await page.evaluate(() => { Object.defineProperty(document, 'hidden', {configurable: true, get: () => false}); document.dispatchEvent(new Event('visibilitychange')); });
  await expect(host(page)).toHaveAttribute('data-transport', 'authorization-error');
  await expect(host(page).locator('[data-panel-transport]')).toContainText('Sign in again');
  await page.clock.runFor(900000);
  expect(reads).toBe(stopped);
  next = observation('host', memory('74% used'));
  await update();
  await expect(host(page)).toHaveAttribute('data-transport', 'current');
});

test('a scan finished during rendering offers its report even when the first status read is unchanged', async ({page}) => {
  const url = origin + '/storage?view=projects';
  const loaded = await page.request.get(url);
  const completed = observation('storage', {state: 'complete', finished_at: new Date().toISOString()});
  const snapshot = JSON.stringify(completed).replaceAll('"', '&quot;');
  // The rendered report is still idle but the embedded status is one read newer.
  const body = (await loaded.text()).replace(/data-panel-snapshot="[^"]*"/, 'data-panel-snapshot="' + snapshot + '"');
  await page.route(url, route => route.fulfill({response: loaded, body}));
  await page.route(api + 'storage', route => route.fulfill({status: 304}));
  await page.goto(url);
  const scan = page.locator('[data-panel-resource="storage"]');
  await expect(scan.locator('[data-panel-summary]')).toHaveText('Diagnostic complete');
  const results = scan.getByRole('link', {name: 'Load latest scan results'});
  await expect(results).toBeVisible();
  await expect(results).toHaveAttribute('href', '/storage?view=projects');
  const recheck = page.waitForResponse(api + 'storage');
  await scan.locator('[data-panel-refresh]').click();
  expect((await recheck).status()).toBe(304);
  await expect(results).toBeVisible();
});

test('status polling preserves scan forms and filters and updates only explicitly loaded service state', async ({page}) => {
  await page.clock.install();
  await page.clock.pauseAt(new Date(Date.now() + 1000));
  await page.goto(origin + '/storage?view=projects');
  const scan = page.locator('[data-panel-resource="storage"]');
  const started = new Date(Date.now() - 30000).toISOString();
  let scanData = {state: 'running', started_at: started, finished_at: null, report_generated_at: null};
  await page.route(api + 'storage', route => route.fulfill({json: observation('storage', scanData)}));
  await page.getByLabel('Scan depth').selectOption('extended');
  await page.getByLabel('Scan depth').focus();
  await page.clock.runFor(3001);
  await expect(scan.locator('[data-panel-summary]')).toHaveText('Diagnostic running');
  await expect(scan.locator('[data-panel-elapsed]')).toHaveText(/\d+s elapsed/);
  await expect(scan.locator('[data-panel-results]')).toBeHidden();
  scanData = {...scanData, state: 'complete', finished_at: new Date().toISOString()};
  await scan.locator('[data-panel-refresh]').evaluate(element => element.click());
  await expect(scan.locator('[data-panel-summary]')).toHaveText('Diagnostic complete');
  await expect(scan.locator('[data-panel-elapsed]')).toBeHidden();
  await expect(page.getByLabel('Scan depth')).toHaveValue('extended');
  await expect(page.getByLabel('Scan depth')).toBeFocused();
  expect(page.url()).toContain('view=projects');
  await expect(scan.getByRole('link', {name: 'Load latest scan results'})).toHaveAttribute('href', '/storage?view=projects');
  await expect(scan.getByRole('link', {name: 'Load latest scan results'})).toBeVisible();
  let services = 0;
  page.on('request', request => { if (request.url() === api + 'services') services++; });
  await page.goto(origin + '/services');
  await page.clock.runFor(60000);
  expect(services).toBe(0);
  await page.getByRole('button', {name: 'Load local service status'}).click();
  await expect(page.locator('[data-panel-resource="services"] [data-update-controls]')).toBeVisible();
  await page.clock.runFor(3001);
  await expect.poll(() => services).toBe(1);
  await expect(page.locator('[data-panel-resource="services"]')).toHaveAttribute('data-transport', 'current');
  const localServices = page.locator('[data-panel-resource="services"]');
  await page.route(api + 'services', route => route.fulfill({json: observation('services', {metrics: [
    {label: 'Synthetic service', value: 'failed', description: 'Failed since page load'},
  ]})}));
  await localServices.locator('[data-panel-refresh]').click();
  await expect(localServices.locator('.metric-value')).toHaveText('failed');
  await expect(localServices.locator('[data-service-summary]')).toHaveText('1 record · 1 failed');
  const changed = localServices.locator('[data-service-change]');
  await expect(changed).toBeHidden();
  await page.route(api + 'services', route => route.fulfill({json: observation('services', {metrics: [
    {label: 'Replacement', value: 'active', description: 'New service'},
  ]})}));
  await localServices.locator('[data-panel-refresh]').click();
  await expect(changed.getByRole('link')).toBeVisible();
  await expect(changed.getByRole('link')).toHaveAttribute('href', '/services?load=1');
  await page.route(api + 'services', route => route.fulfill({json: observation('services', {metrics: []})}));
  await localServices.locator('[data-panel-refresh]').click();
  await expect(localServices.locator('.metric-value')).toHaveText('Unavailable');
  await expect(localServices.locator('.metric-description')).toContainText('Not reported in the latest snapshot');
  await expect(localServices.locator('[data-service-summary]')).toHaveText('0 records');
  await changed.getByRole('link').click();
  await expect(changed).toBeHidden();
  await expect(localServices.locator('.metric-value')).toHaveText('active');
});

test.describe('mounted storage without JavaScript', () => {
  test.use({javaScriptEnabled: false, scenario: 'full'});
  test('mounted storage warnings and reload work without scripts', async ({page, development: dev}) => {
    await page.goto(dev.url);
    await page.getByRole('link', {name: '1 filesystem at 80% or more'}).click();
    const heading = page.getByRole('heading', {name: 'Mounted storage'});
    await expect(heading).toBeInViewport();
    await reloadSection(page, 'Reload mount details', 'filesystems-heading');
    await page.getByText('What these readings mean').click();
    await expect(page.getByText(/Running out of inodes/)).toBeVisible();
  });
});

test.describe('status no JavaScript fallback', () => {
  test.use({javaScriptEnabled: false});
  test('status snapshots, navigation and explicit forms remain useful across layouts and themes', async ({page}) => {
    let requests = 0;
    page.on('request', request => { if (request.url().startsWith(api)) requests++; });
    await page.goto(origin);
    await expect(host(page).locator('[data-update-controls]')).toBeHidden();
    await expect(host(page).locator('[data-panel-metric="Memory"] .metric-value')).toHaveText('42% used');
    await expect(host(page).locator('[data-source-time]')).toContainText('Observed');
    for (const colorScheme of ['light', 'dark']) for (const width of [1440, 390]) {
      await page.emulateMedia({colorScheme});
      await page.setViewportSize({width, height: 900});
      expect(await page.locator('html').evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
    }
    await page.goto(origin + '/services');
    await page.getByRole('button', {name: 'Load local service status'}).click();
    await expect(page.getByText('Synthetic service', {exact: true})).toBeVisible();
    expect(requests).toBe(0);
  });
});

test('publishing writing keeps a draft editable after a time zone error and still requires review', async ({page}, info) => {
  await page.setViewportSize({width: 390, height: 900});
  const headers = (await page.request.get(origin + '/')).headers();
  const url = origin + '/publishing?view=writing';
  await page.route(url, route => route.fulfill({headers, body: publishingFragment('writing')}));
  await page.route(origin + '/actions/publishing/draft', route => {
    const posted = route.request().postData();
    const stamp = new URLSearchParams(posted).get('publish_at');
    return route.fulfill({headers, status: stamp ? 422 : 200, body: publishingFragment('writing', posted)});
  });
  await page.goto(url);
  await page.getByText('Import a draft or translation', {exact: true}).click();
  const body = page.locator('textarea[name="body"]');
  const time = page.locator('[name="publish_at"]');
  const save = page.getByRole('button', {name: 'Save draft for review'});
  const text = '\nAn update <with markup> & a second line.\nMore changes.';
  await page.getByLabel('Final title').fill('A new demo');
  await body.fill(text);
  await time.fill('2027-03-12T16:00');
  await save.click();
  await expect(page.getByRole('alert')).toContainText('Include a time zone');
  await expect(body).toHaveValue(text);
  await expect(time).toHaveValue('2027-03-12T16:00');
  await expect(page.getByRole('button', {name: 'Record human review'})).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  await page.screenshot({path: info.outputPath('draft-retry.png'), fullPage: true});
  await time.clear();
  await save.click();
  await page.getByText('A new demo', {exact: true}).click();
  await expect(page.getByText('Needs review', {exact: true})).toBeVisible();
  await expect(page.locator('pre')).toContainText('An update <with markup>');
  await expect(page.getByLabel('Human review decision')).toHaveValue('');
  await expect(page.getByRole('button', {name: 'Begin storefront editor handoff'})).toHaveCount(0);
});

test('release notification refresh links to the discovered version without losing a Testing draft', async ({page}) => {
  const headers = (await page.request.get(origin + '/')).headers();
  const url = origin + '/publishing?group=example-group';
  await page.route(url, route => route.fulfill({headers, body: publishingFragment('notification-start')}));
  let requests = 0;
  await page.route(origin + '/publishing/workflow-status?group=example-group', route => {
    requests++;
    return route.fulfill({contentType: 'text/html', body: publishingFragment('notification-done')});
  });
  await page.goto(url);
  await page.getByText('Add Testing track', {exact: true}).click();
  const input = page.getByLabel('Restricted itch.io page');
  await input.fill('owner/playtest');
  await expect(page.getByRole('link', {name: 'Release available · v2'})).toHaveAttribute(
    'href', '/publishing/release?group=example-group&tag=v2', {timeout: 15000});
  await expect(input).toBeFocused();
  await expect(input).toHaveValue('owner/playtest');
  expect(requests).toBe(1);
});

test('republishing a replaced release takes one click', async ({page}) => {
  const headers = (await page.request.get(origin + '/')).headers();
  const url = origin + '/publishing/release?group=fixture';
  await page.route(url, route => route.fulfill({headers, body: publishingFragment('release-replaced')}));
  await page.goto(url);
  await page.getByText('Publish this version again', {exact: true}).click();
  const repeat = page.getByRole('button', {name: 'Publish again'});
  const form = page.locator('form').filter({has: repeat});
  await expect(form.locator('[name=step]')).toHaveValue('repeat');
  await expect(form.locator('[name=tag]')).toHaveValue('v1.2.3');
  await expect(page.getByRole('button', {name: 'Publish to Default'})).toHaveCount(0);
});

test('replaced Testing uploads can be published again before the Steam switch', async ({page}) => {
  const headers = (await page.request.get(origin + '/')).headers();
  await page.route(origin + '/publishing/release?**', route => {
    const picker = new URL(route.request().url()).searchParams.has('tag');
    return route.fulfill({headers, body: publishingFragment(picker ? 'testing-restart' : 'testing-replaced')});
  });
  await page.goto(origin + '/publishing/release?group=fixture');
  await expect(page.getByRole('button', {name: 'Set testing live'})).toHaveCount(2);
  await page.getByRole('link', {name: 'publish it again'}).click();
  await page.getByText('Publish this version again', {exact: true}).click();
  await expect(page.getByRole('button', {name: 'Publish again'})).toBeVisible();
});

test('a changed Default mapping needs a fresh start without holding up Testing', async ({page}) => {
  const headers = (await page.request.get(origin + '/')).headers();
  const url = origin + '/publishing/release?group=fixture';
  await page.route(url, route => route.fulfill({headers, body: publishingFragment('default-changed')}));
  await page.goto(url);
  await expect(page.getByText(/The Default settings changed after this release was started/)).toBeVisible();
  await expect(page.getByRole('button', {name: 'Publish to Default'})).toHaveCount(0);
  await expect(page.getByRole('region', {name: 'Test this release'})).toBeVisible();
  await expect(page.getByRole('link', {name: /Start v1\.2\.3 again/})).toHaveAttribute('href', /tag=v1\.2\.3/);
  await page.getByText('Upload receipts and storefront checks', {exact: true}).click();
  await expect(page.getByRole('button', {name: 'Check itch.io again'})).toHaveCount(2);
});

test('browser setup distinguishes uploads from a confirmed itch.io playtest', async ({page}, info) => {
  const headers = (await page.request.get(origin + '/')).headers();
  const review = publishingFragment('browser-review');
  const confirmed = publishingFragment('browser-confirmed');
  let fields;
  await page.route(origin + '/publishing', route =>
    route.fulfill({headers, body: publishingFragment('browser-project')}));
  await page.route(origin + '/publishing/release?**', route => route.fulfill({headers, body: review}));
  await page.route(origin + '/actions/publishing/itch-browser-play', route => {
    fields = new URLSearchParams(route.request().postData());
    return route.fulfill({headers, body: confirmed});
  });
  await page.goto(origin + '/publishing');
  await page.getByRole('link', {name: 'Finish browser setup'}).first().click();
  const setup = page.getByRole('region', {name: 'Set up browser play on itch.io'});
  await expect(setup).toBeInViewport();
  expect(new URL(page.url()).hash).toBe('#' + await setup.getAttribute('id'));
  await expect(setup).toContainText('studio/game-test:demo-web');
  await expect(setup.getByRole('link', {name: /Edit game/})).toHaveAttribute('href', /^\/publishing\/itch-editor\?run=/);
  await expect(setup.getByRole('link', {name: /Play on itch.io/})).toHaveAttribute('href', 'https://studio.itch.io/game-test');
  await setup.screenshot({path: info.outputPath('browser-setup.png')});
  await page.setViewportSize({width: 360, height: 800});
  await setup.screenshot({path: info.outputPath('browser-setup-mobile.png')});
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  const confirm = setup.getByRole('button', {name: 'Confirm browser play'});
  await confirm.click();
  await expect(setup.getByRole('checkbox')).toBeFocused();
  expect(fields).toBeUndefined();
  await page.keyboard.press('Space');
  await confirm.click();
  await expect(page.getByText('Browser setup confirmed', {exact: true})).toBeVisible();
  expect(fields.get('confirmation')).toBe('yes');
  expect(fields.get('run')).toBeTruthy();
  expect(fields.get('rollout')).toBeTruthy();
  await expect(setup).toHaveCount(0);
  await expect(page.getByRole('button', {name: 'Publish to Default'})).toBeVisible();
});
