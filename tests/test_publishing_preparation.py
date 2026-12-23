"""Build intake, source provenance and durable preparation recovery."""

from __future__ import annotations

import argparse
from contextlib import contextmanager, redirect_stdout
import hashlib
from io import BytesIO, StringIO
import json
from pathlib import Path
import shutil
import socket
import ssl
import stat
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from lib.publishing.artifacts import complete_record
from lib.publishing.cli import add_publishing_subparser, run_publishing_command
from lib.publishing.github import (
    GitHubRetry, GitHubSignInRequired, ReleaseImportError, _github_token, _response, extract_zip,
    release_archive_choices, verified_login,
)
from lib.publishing.itch import channel_observation, queue_check
from lib.publishing.preparation import _import_github, queue_preparation, retry_preparation, work_preparation
from lib.publishing.store import file_lock, private_directory
from lib.publishing.worker import receipt, work
from tests import test_publishing as fixtures


class PreparationTests(unittest.TestCase):
    complete = fixtures.PublishingTests.complete

    def setUp(self):
        fixtures.PublishingTests.setUp(self)
        self.enterContext(patch("lib.publishing.worker.os.geteuid", return_value=1000))
        self.enterContext(patch("lib.publishing.preparation.release_provenance", return_value={}))

    def setup_github(self, *, private=False, asset=""):
        self.publisher.save_project("remote", "", "butler", "owner/game:test",
                                    github_repository="example/game", github_asset=asset, github_private=private)

    def mock_release(self, payload, *, uploaded_digest=None, prerelease=False):
        release = {"tag_name": "v1.2.3", "draft": False, "prerelease": prerelease, "assets": [
            {"name": "game.zip", "state": "uploaded", "id": 42, "size": len(payload),
             "digest": uploaded_digest or "sha256:" + hashlib.sha256(payload).hexdigest()}]}
        calls = []

        @contextmanager
        def response(path, accept, token, *, download=False, timeout=30):
            calls.append((path, accept, token))
            yield BytesIO(payload if download else json.dumps(release).encode())

        return calls, patch("lib.publishing.github._response", side_effect=response)

    def test_mounted_export_queues_and_prepares_without_storefront_dispatch(self):
        share = self.home / "mount"
        export = share / "completed"
        export.mkdir(parents=True)
        (export / "index.html").write_text("Test export")
        complete_record(str(share), "completed", "v1.2.3", "build.json")
        self.publisher.save_project("builder", "", "butler", "owner/game:web", build_root=str(share), record="build.json")
        request = queue_preparation(self.publisher, "builder")
        self.assertEqual(queue_preparation(self.publisher, "builder")["id"], request["id"])
        with patch("lib.publishing.worker.upload_command") as send:
            work(self.publisher)
        send.assert_not_called()
        status = self.publisher.status()
        self.assertEqual(status["preparations"][0]["state"], "prepared")
        self.assertEqual(status["artifacts"][0]["build_id"], "v1.2.3")
        self.assertEqual(status["runs"], [])
        self.publisher.schedule("builder", 60)
        with patch("lib.publishing.workflow.snapshot") as snapshot:
            self.publisher.tick()
        snapshot.assert_not_called()

    def test_github_import_pins_asset_and_keeps_executable_modes(self):
        self.setup_github(private=True)
        payload = BytesIO()
        executable = zipfile.ZipInfo("game")
        executable.external_attr = (stat.S_IFREG | 0o755) << 16
        with zipfile.ZipFile(payload, "w") as archive:
            archive.writestr(executable, "game files")
        calls, response = self.mock_release(payload.getvalue(), prerelease=True)
        with response, patch("lib.publishing.github._github_token", return_value="fixture-token"):
            for _ in range(2):
                queue_preparation(self.publisher, "remote", tag="v1.2.3", asset="game.zip")
                work(self.publisher)
        self.assertEqual([path for path, _, _ in calls[:2]], [
            "/repos/example/game/releases/tags/v1.2.3", "/repos/example/game/releases/assets/42"])
        self.assertTrue(all(token == "fixture-token" for _, _, token in calls))
        prepared = self.publisher.status()
        self.assertEqual(len(prepared["artifacts"]), 1)
        artifact = prepared["artifacts"][0]
        self.assertEqual(artifact["source"]["asset_id"], 42)
        self.assertEqual(Path(artifact["snapshot"], "game").stat().st_mode & 0o777, 0o700)
        self.assertEqual(prepared["runs"], [])
        self.assertNotIn("fixture-token", str(prepared))

    def test_latest_release_resolves_the_saved_asset_and_records_the_actual_tag(self):
        self.setup_github(asset="game.zip")
        payload = BytesIO()
        with zipfile.ZipFile(payload, "w") as archive:
            archive.writestr("index.html", "Packaged game")
        calls, response = self.mock_release(payload.getvalue())
        with response, patch("lib.publishing.github._github_token", return_value="vm-login-token") as credentials:
            request = queue_preparation(self.publisher, "remote", latest=True)
            self.assertEqual(queue_preparation(self.publisher, "remote", latest=True), request)
            work(self.publisher, queue="preparation")
        credentials.assert_called_once_with(self.publisher.home)
        self.assertEqual([path for path, _, _ in calls], [
            "/repos/example/game/releases/latest", "/repos/example/game/releases/assets/42"])
        self.assertTrue(all(token == "vm-login-token" for _, _, token in calls))
        status = self.publisher.status()
        artifact, = status["artifacts"]
        preparation, = status["preparations"]
        self.assertEqual((preparation["state"], preparation["artifact"]), ("prepared", artifact["id"]))
        self.assertEqual(preparation["source"], artifact["source"])
        self.assertEqual(artifact["source"]["tag"], "v1.2.3")
        self.assertEqual(artifact["build_id"], "v1.2.3")
        self.assertEqual(status["runs"], [])

    def test_github_access_without_saved_cli_login(self):
        from lib.publishing.github import release_choices

        calls, response = self.mock_release(b"fixture")
        with response, patch("lib.publishing.github._github_token", side_effect=ReleaseImportError("Sign in to GitHub")):
            self.assertEqual(release_choices(self.publisher.home, "example/game", private=False, prerelease=False),
                             ("v1.2.3", ["game.zip"]))
            with self.assertRaisesRegex(ReleaseImportError, "Sign in to GitHub"):
                release_choices(self.publisher.home, "example/game", private=True, prerelease=False)
        self.assertEqual([token for _, _, token in calls], [""])

    def test_rejected_saved_login_only_blocks_private_releases(self):
        release = {"tag_name": "v2", "draft": False, "prerelease": False, "assets": [
            {"name": "game.zip", "state": "uploaded", "id": 42, "size": 123, "digest": "sha256:" + "a" * 64}]}

        with patch("lib.publishing.github._github_token", return_value="expired-token"), \
             patch("lib.publishing.github.http.client.HTTPSConnection") as connection:
            client = connection.return_value
            client.getresponse.side_effect = [SimpleNamespace(status=401)] * 3 + [
                SimpleNamespace(status=200, read=BytesIO(json.dumps([release]).encode()).read),
                SimpleNamespace(status=200, read=BytesIO(b'{"login":"fixture-user"}').read),
            ]
            with self.assertRaisesRegex(GitHubSignInRequired, "GitHub rejected"):
                verified_login(self.publisher.home)
            self.assertEqual(client.request.call_args.args, ("GET", "/user"))
            client.request.reset_mock()
            with self.assertRaises(GitHubSignInRequired):
                release_archive_choices(self.publisher.home, "example/game", private=True)
            client.request.assert_called_once()
            client.request.reset_mock()
            releases = release_archive_choices(self.publisher.home, "example/game", private=False)
            self.assertEqual([release["tag"] for release in releases], ["v2"])
            self.assertEqual([call.kwargs["headers"].get("Authorization") for call in client.request.call_args_list],
                             ["Bearer expired-token", None])
            self.assertEqual(verified_login(self.publisher.home), "fixture-user")

    def test_private_asset_download_retries_with_the_refreshed_vm_login(self):
        self.setup_github(private=True)
        payload = BytesIO()
        with zipfile.ZipFile(payload, "w") as archive:
            archive.writestr("index.html", "Packaged game")
        release = {"tag_name": "v2", "draft": False, "prerelease": False, "assets": [
            {"name": "game.zip", "state": "uploaded", "id": 42, "size": len(payload.getvalue()),
             "digest": "sha256:" + hashlib.sha256(payload.getvalue()).hexdigest()}]}
        payload.seek(0)
        with patch("lib.publishing.github._github_token", side_effect=["old-token", "new-token"]), \
                patch("lib.publishing.github.http.client.HTTPSConnection") as connection:
            client = connection.return_value
            client.getresponse.side_effect = [
                SimpleNamespace(status=200, read=BytesIO(json.dumps(release).encode()).read),
                SimpleNamespace(status=401),
                SimpleNamespace(status=200, read1=payload.read1),
            ]
            queue_preparation(self.publisher, "remote", tag="v2", asset="game.zip")
            work(self.publisher, queue="preparation")
        self.assertEqual([call.kwargs["headers"]["Authorization"] for call in client.request.call_args_list],
                         ["Bearer old-token", "Bearer old-token", "Bearer new-token"])
        status = self.publisher.status()
        self.assertEqual(status["preparations"][0]["state"], "prepared")
        self.assertEqual(status["runs"], [])
        self.assertNotIn("new-token", str(status))

    def test_github_connection_and_sso_errors_are_distinct_from_a_rejected_login(self):
        for failure, message in ((socket.gaierror("private diagnostic"), "resolve a GitHub hostname"),
                                 (ssl.SSLCertVerificationError("private diagnostic"), "clock and CA certificates")):
            with self.subTest(failure=failure), patch("lib.publishing.github.http.client.HTTPSConnection") as connect:
                connect.return_value.request.side_effect = failure
                with self.assertRaisesRegex(GitHubRetry, message) as caught, _response("/user", "application/json", "token"):
                    self.fail("Network failure was ignored")
                self.assertNotIn("private diagnostic", str(caught.exception))
        for status in (403, 404):
            with self.subTest(status=status), patch("lib.publishing.github.http.client.HTTPSConnection") as connect:
                headers = {"X-GitHub-SSO": "required; url=https://github.com/sso?private=diagnostic"}
                connect.return_value.getresponse.return_value = SimpleNamespace(
                    status=status, getheader=headers.get, read=lambda _: b"")
                with self.assertRaisesRegex(ReleaseImportError, "requires organization SSO") as caught, \
                        _response("/repos/owner/repo/releases/latest", "application/json", "token"):
                    self.fail("SSO was ignored")
                self.assertNotIn("private=diagnostic", str(caught.exception))

    def test_cli_token_refresh_connectivity_failures_should_be_retried(self):
        result = subprocess.CompletedProcess([], 1, "", "Post: tls: x509: private diagnostic")
        with patch("lib.publishing.github.shutil.which", return_value="/usr/bin/gh"), \
                patch("lib.publishing.github.run_captured", return_value=result), \
                self.assertRaisesRegex(GitHubRetry, "clock and CA certificates") as caught:
            _github_token(self.publisher.home)
        self.assertNotIn("private diagnostic", str(caught.exception))

    def test_latest_release_recovery_restores_the_exact_source_after_commit(self):
        self.setup_github(asset="game.zip")
        payload = BytesIO()
        with zipfile.ZipFile(payload, "w") as archive:
            archive.writestr("index.html", "Packaged game")
        request = queue_preparation(self.publisher, "remote", latest=True)
        with self.publisher.store.transaction() as db:
            project = self.publisher.store.get(db, "projects", "remote")
            request["state"] = "running"
            self.publisher.store.put(db, "preparations", request)
        _, response = self.mock_release(payload.getvalue())
        with response:
            artifact = _import_github(self.publisher, project, request)
        work(self.publisher, queue="preparation")
        preparation, = self.publisher.status()["preparations"]
        self.assertEqual((preparation["state"], preparation["source"]), ("prepared", artifact["source"]))

    def test_latest_requires_a_saved_asset_and_never_falls_back(self):
        self.setup_github()
        with self.assertRaisesRegex(ValueError, "save its name"):
            queue_preparation(self.publisher, "remote", latest=True)
        self.setup_github(asset="other.zip")
        with self.assertRaisesRegex(ValueError, "saved archive filename"):
            queue_preparation(self.publisher, "remote", latest=True, asset="game.zip")
        calls, response = self.mock_release(b"unused")
        with response:
            queue_preparation(self.publisher, "remote", latest=True)
            work(self.publisher, queue="preparation")
        self.assertEqual([path for path, _, _ in calls], ["/repos/example/game/releases/latest"])
        status = self.publisher.status()
        self.assertIn("configured archive was not found", status["preparations"][0]["message"])
        self.assertEqual(status["artifacts"], [])

    def test_interrupted_latest_lookup_can_retry_the_resolved_archive(self):
        self.setup_github(asset="game.zip")
        payload = BytesIO()
        with zipfile.ZipFile(payload, "w") as archive:
            archive.writestr("index.html", "Packaged game")
        calls, response = self.mock_release(payload.getvalue())
        request = queue_preparation(self.publisher, "remote", latest=True)
        with response, patch("lib.publishing.preparation.download_release", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                work_preparation(self.publisher)
        # Restart recovery keeps the same request and pins the resolved tag.
        work(self.publisher, queue="preparation")
        failed, = self.publisher.status()["preparations"]
        self.assertEqual((failed["id"], failed["state"], failed["retry_source"]["tag"]),
                         (request["id"], "failed", "v1.2.3"))
        retry_preparation(self.publisher, failed["id"])
        with response:
            work(self.publisher, queue="preparation")
        self.assertEqual([path.rsplit("/", 1)[-1] for path, _, _ in calls], ["latest", "v1.2.3", "42"])
        self.assertEqual(self.publisher.status()["artifacts"][0]["build_id"], "v1.2.3")
        self.assertEqual(self.publisher.status()["runs"], [])

    def test_latest_cli_prepares_only_and_rejects_a_prerelease_response(self):
        self.setup_github(asset="game.zip")
        parser = argparse.ArgumentParser()
        add_publishing_subparser(parser.add_subparsers())
        args = parser.parse_args(["publish", "prepare", "remote", "--latest"])
        output = StringIO()
        with patch("lib.publishing.cli.Publishing", return_value=self.publisher), \
                patch.object(self.publisher, "start_worker") as start, redirect_stdout(output):
            self.assertEqual(run_publishing_command(args), 0)
        start.assert_called_once_with(queue="preparation")
        request, = self.publisher.status()["preparations"]
        self.assertEqual(json.loads(output.getvalue())["preparation"]["id"], request["id"])
        calls, response = self.mock_release(b"unused", prerelease=True)
        with response:
            work(self.publisher, queue="preparation")
        self.assertEqual([path for path, _, _ in calls], ["/repos/example/game/releases/latest"])
        status = self.publisher.status()
        self.assertEqual(status["preparations"][0]["state"], "failed")
        self.assertEqual(status["artifacts"], [])
        self.assertEqual(status["runs"], [])

    def test_bad_archive_digest_does_not_retain_or_queue_a_build(self):
        self.setup_github()
        _, response = self.mock_release(b"unexpected data", uploaded_digest="sha256:" + "0" * 64)
        with response:
            queue_preparation(self.publisher, "remote", tag="v1.2.3", asset="game.zip")
            work(self.publisher)
        status = self.publisher.status()
        self.assertIn("SHA-256", status["preparations"][0]["message"])
        self.assertEqual(status["artifacts"], [])
        self.assertEqual(status["runs"], [])
        self.assertEqual(list((self.publisher.store.root / "imports").iterdir()), [])

    def test_archive_rejects_traversal_secrets_and_links(self):
        for filename, mode in (("../escape", stat.S_IFREG), ("game/.env", stat.S_IFREG), ("link", stat.S_IFLNK)):
            with self.subTest(filename=filename):
                archive_path = self.home / "sample.zip"
                entry = zipfile.ZipInfo(filename)
                entry.external_attr = (mode | 0o755) << 16
                with zipfile.ZipFile(archive_path, "w") as archive:
                    archive.writestr(entry, "payload")
                with self.assertRaises(ValueError):
                    extract_zip(archive_path, self.home)
        self.assertFalse((self.home / "game").exists())
        self.assertFalse((self.home / "link").exists())

    def test_github_redirect_carries_no_token_and_rejects_other_hosts(self):
        for host in ("release-assets.githubusercontent.com", "untrusted.example"):
            with self.subTest(host=host), patch("lib.publishing.github.http.client.HTTPSConnection") as connect:
                connect.return_value.getresponse.side_effect = [
                    SimpleNamespace(status=302, getheader=lambda *_: "https://" + host + "/asset?signature=fixture"),
                    SimpleNamespace(status=200),
                ]
                if host == "untrusted.example":
                    with self.assertRaises(ReleaseImportError), _response("/asset", "application/octet-stream", "fixture", download=True):
                        self.fail("Untrusted redirect was opened")
                    self.assertEqual(connect.call_count, 1)
                else:
                    with _response("/asset", "application/octet-stream", "fixture", download=True):
                        pass
                    calls = connect.return_value.request.call_args_list
                    self.assertEqual(calls[0].kwargs["headers"]["Authorization"], "Bearer fixture")
                    self.assertNotIn("Authorization", calls[1].kwargs["headers"])

    def test_same_api_redirects_work_for_renamed_repository_metadata_and_downloads(self):
        for download in (False, True):
            with self.subTest(download=download), patch("lib.publishing.github.http.client.HTTPSConnection") as connect:
                client = connect.return_value
                canonical = SimpleNamespace(status=301, getheader=lambda *_: "/repositories/123/releases/assets/456")
                cdn = SimpleNamespace(status=302, getheader=lambda *_: "https://release-assets.githubusercontent.com/archive?signature=fixture")
                client.getresponse.side_effect = [canonical, *([cdn] if download else []), SimpleNamespace(status=200)]
                with _response("/repos/owner/old-name/releases/assets/456", "application/octet-stream", "token", download=download):
                    pass
                calls = client.request.call_args_list
                self.assertEqual(calls[1].args, ("GET", "/repositories/123/releases/assets/456"))
                self.assertEqual(calls[1].kwargs["headers"]["Authorization"], "Bearer token")
                if download:
                    self.assertEqual(calls[2].args, ("GET", "/archive?signature=fixture"))
                    self.assertNotIn("Authorization", calls[2].kwargs["headers"])

    def test_worker_cleans_only_interrupted_staging_and_refuses_stale_request(self):
        interrupted = queue_preparation(self.publisher, "game")
        with self.publisher.store.transaction() as db:
            interrupted["state"] = "running"
            self.publisher.store.put(db, "preparations", interrupted)
        partial = private_directory(self.publisher.store.root / "artifacts" / interrupted["id"])
        self.publisher.save_project("other", str(self.repo), "butler", "owner/game:other")
        queue_preparation(self.publisher, "other")
        self.publisher.save_project("other", str(self.repo), "butler", "owner/game:new")
        work(self.publisher)
        status = self.publisher.status()
        self.assertFalse(partial.exists())
        self.assertTrue(all(request["state"] == "failed" for request in status["preparations"]))
        self.assertEqual(status["artifacts"], [])

    def test_worker_leases_allow_parallel_preparation_and_dispatch_after_upgrade(self):
        request = queue_preparation(self.publisher, "game")
        root = self.publisher.store.root
        with file_lock(root / "worker.lock"), self.assertRaises(RuntimeError):
            work(self.publisher, queue="preparation")
        self.assertEqual(self.publisher.status()["preparations"][0]["state"], "queued")
        work(self.publisher, queue="dispatch")
        with file_lock(root / "worker.lock"):
            work(self.publisher, queue="preparation")
        run = self.publisher.upload(request["id"], principal="operator")
        with file_lock(root / "preparation-worker.lock"), \
                patch("lib.publishing.worker.upload_command", return_value=["/fake/butler"]), \
                patch("lib.publishing.worker.execute", return_value={"state": "uploaded", "receipt": "42"}):
            work(self.publisher, queue="dispatch")
        self.assertEqual(self.publisher.status()["runs"][0]["id"], run["id"])
        self.assertEqual(self.publisher.status()["runs"][0]["state"], "uploaded")

    def test_restart_recovers_committed_preparation_and_orphaned_dispatch(self):
        request = queue_preparation(self.publisher, "game")
        request["state"] = "running"
        with self.publisher.store.transaction() as db:
            self.publisher.store.put(db, "preparations", request)
        artifact = self.publisher.prepare("game", request=request)
        run = self.publisher.upload(artifact["id"], principal="operator")
        run["state"] = "running"
        with self.publisher.store.transaction() as db:
            self.publisher.store.put(db, "runs", run)
        with patch.object(self.publisher, "start_worker") as start:
            self.publisher.tick()
        self.assertEqual([call.kwargs["queue"] for call in start.call_args_list], ["preparation", "dispatch"])
        work(self.publisher)
        status = self.publisher.status()
        self.assertEqual(status["preparations"][0]["artifact"], artifact["id"])
        self.assertEqual(status["preparations"][0]["state"], "prepared")
        self.assertEqual(status["runs"][0]["state"], "unknown")
        self.assertEqual(self.publisher.upload(artifact["id"])["id"], run["id"])

    def test_missing_snapshot_can_be_removed_without_losing_legacy_history(self):
        artifact = self.publisher.prepare("game")
        run = self.publisher.upload(artifact["id"], principal="operator")
        self.publisher.cancel(run["id"])
        with self.publisher.store.transaction() as db:
            run = self.publisher.store.get(db, "runs", run["id"])
            for key in ("build_id", "artifact_digest", "source"):
                run.pop(key, None)
            self.publisher.store.put(db, "runs", run)
        shutil.rmtree(artifact["snapshot"])
        self.publisher.remove_artifact(artifact["id"])
        status = self.publisher.status()
        self.assertEqual(status["artifacts"], [])
        self.assertEqual(status["runs"][0]["build_id"], artifact["build_id"])
        self.assertEqual(status["runs"][0]["artifact_digest"], artifact["digest"])

    def test_tampered_retained_build_never_reaches_either_native_step(self):
        artifact = self.publisher.prepare("game")
        self.publisher.upload(artifact["id"], principal="operator")
        Path(artifact["snapshot"], "game.bin").write_text("Changed after approval")
        with patch("lib.publishing.worker.upload_command") as command, patch("lib.publishing.worker.execute") as execute:
            work(self.publisher)
        command.assert_not_called()
        execute.assert_not_called()
        self.assertEqual(self.publisher.status()["runs"][0]["state"], "preflight-failed")
        replacement = self.publisher.prepare("game")
        self.assertNotEqual(replacement["id"], artifact["id"])
        self.assertEqual(self.publisher.upload(replacement["id"])["state"], "queued")

    def test_butler_structured_receipt_must_match_reported_channel(self):
        result = '{"type":"result","value":{"buildId":42,"channel":"test"}}'
        self.assertEqual(receipt(result, "butler", destination="owner/game:test"), "42")
        self.assertEqual(receipt(result, "butler", destination="owner/game:public"), "")

    def test_itch_status_distinguishes_exact_head_pending_and_other_builds(self):
        channel = {"name": "web", "head": {"id": 42, "state": "completed"},
                   "pending": {"id": 43, "state": "processing"}}
        output = json.dumps({"type": "result", "value": {"target": "owner/game", "channels": [channel]}})
        for build_id, result in ((42, "current"), (43, "processing"), (44, "not-reported")):
            with self.subTest(build_id=build_id):
                self.assertEqual(channel_observation(output, "owner/game:web", build_id),
                                 {"result": result, "head_build_id": "42"})
        for destination in ("owner/game:windows", "different/game:web"):
            with self.subTest(destination=destination), self.assertRaises(ValueError):
                channel_observation(output, destination, 42)
        with self.assertRaises(ValueError):
            channel_observation(output + "\n" + output, "owner/game:web", 42)

    def test_itch_status_is_read_only_and_recovers_without_losing_observation(self):
        artifact = self.publisher.prepare("game")
        run = self.publisher.upload(artifact["id"], principal="operator")
        with self.assertRaises(ValueError):
            queue_check(self.publisher, run["id"])
        run.update(state="uploaded", receipt="42")
        with self.publisher.store.transaction() as db:
            self.publisher.store.put(db, "runs", run)
        queue_check(self.publisher, run["id"])
        first_request = self.publisher.status()["runs"][0]["itch_check"]
        queue_check(self.publisher, run["id"])
        self.assertEqual(self.publisher.status()["runs"][0]["itch_check"], first_request)
        with self.publisher.store.transaction() as db:
            interrupted = self.publisher.store.get(db, "runs", run["id"])
            interrupted["itch_check"]["state"] = "running"
            self.publisher.store.put(db, "runs", interrupted)
        self.publisher.save_project("game", str(self.repo), "butler", "owner/game:other")
        credentials = private_directory(self.home / ".config/itch") / "butler_creds"
        credentials.touch(mode=0o600)
        output = json.dumps({"type": "result", "value": {"target": "owner/game", "channels": [
            {"name": "linux", "head": {"id": 42, "state": "completed", "userVersion": "FIXTURE_RAW_OUTPUT"}}]}})
        with patch("lib.publishing.itch.executable", return_value="/fake/butler"), \
                patch("lib.publishing.itch.run_captured", return_value=subprocess.CompletedProcess([], 0, output)) as native, \
                patch("lib.publishing.worker.execute") as upload:
            work(self.publisher, queue="preparation")
        upload.assert_not_called()
        self.assertEqual(native.call_args.args[0], ["/fake/butler", "-i", str(credentials), "--json", "status", "owner/game:linux"])
        observed = self.publisher.status()["runs"][0]
        self.assertEqual(observed["state"], "uploaded")
        self.assertEqual(observed["receipt"], "42")
        self.assertEqual(observed["itch_observation"]["result"], "current")
        self.assertNotIn("FIXTURE_RAW_OUTPUT", str(observed))
        queue_check(self.publisher, run["id"])
        with file_lock(self.publisher.store.root / "butler.lock"), patch("lib.publishing.itch.executable") as executable:
            work(self.publisher, queue="preparation")
        executable.assert_not_called()
        deferred = self.publisher.status()["runs"][0]
        self.assertEqual(deferred["itch_check"]["state"], "queued")
        self.assertGreater(deferred["itch_check"]["next_at"], deferred["itch_check"]["requested"])
        self.assertEqual(deferred["itch_observation"], observed["itch_observation"])

    def test_unknown_first_upload_holds_the_next_approved_version(self):
        first = self.publisher.upload(self.publisher.prepare("game")["id"])
        (self.output / "game.bin").write_text("Next version")
        self.complete()
        second = self.publisher.upload(self.publisher.prepare("game")["id"])
        with patch("lib.publishing.worker.upload_command", return_value=["/fake/butler"]) as command, \
                patch("lib.publishing.worker.execute", return_value={"state": "unknown"}) as execute:
            work(self.publisher)
        command.assert_called_once()
        execute.assert_called_once()
        runs = {run["id"]: run for run in self.publisher.status()["runs"]}
        self.assertEqual(runs[first["id"]]["state"], "unknown")
        self.assertIn("Reconcile", runs[second["id"]]["message"])
        self.assertEqual(runs[second["id"]]["state"], "preflight-failed")
