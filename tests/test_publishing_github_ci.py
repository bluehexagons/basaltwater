"""GitHub publishing schedules and mounted release retention."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import http.client
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

from lib.publishing.workflow import Publishing
from lib.publishing.auth import PublishingAuth, credential_paths
from lib.publishing.github import GitHubRetry, GitHubSignInRequired, ReleaseImportError, extract_release_archive, release_archive_choices, suggest_asset_pattern
from lib.publishing.itch import queue_preview
from lib.publishing.preparation import queue_archive_restore, queue_preparation, retry_preparation, work_preparations
from lib.publishing.provenance import release_provenance, verify_archive
from lib.publishing.release_storage import ARCHIVE_DIRECTORY, configure_archive_default
from lib.publishing.steam_preview import queue_steam_preview
from lib.publishing.store import file_lock, now
from lib.publishing.worker import work


def archive_bytes(content: str) -> bytes:
    output = BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("index.html", content)
    return output.getvalue()


def release(payload: bytes, *, asset: str = "game.zip", asset_id: int = 42, tag: str = "v1.2.3", **fields) -> dict:
    return {"tag_name": tag, "draft": False, "prerelease": False, **fields,
            "assets": [{"name": asset, "state": "uploaded", "id": asset_id, "size": len(payload),
                        "digest": "sha256:" + hashlib.sha256(payload).hexdigest()}]}


class GitHubCITests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.publisher = Publishing(str(self.home))
        self.enterContext(patch.object(self.publisher, "start_worker"))
        self.enterContext(patch("lib.publishing.worker.os.geteuid", return_value=1000))
        self.enterContext(patch("lib.publishing.preparation.release_provenance", return_value={}))

    def configure(self, *, project_id="remote", **options):
        self.publisher.save_project(project_id, "", "butler", "owner/game:test",
                                    github_repository="example/game", **{"github_asset": "game.zip", **options})

    def response(self, metadata, payload: bytes):
        @contextmanager
        def respond(path, accept, token, *, download=False, timeout=30):
            yield BytesIO(payload if download else json.dumps(metadata).encode())

        return patch("lib.publishing.github._response", side_effect=respond)

    def poll(self, job):
        with self.publisher.store.transaction() as db:
            current = self.publisher.store.get(db, "jobs", job["id"])
            current["next_at"] = 0
            self.publisher.store.put(db, "jobs", current)
        self.publisher.tick()
        work_preparations(self.publisher)

    def test_exact_archive_choice_rejects_a_replaced_asset_before_download(self):
        self.configure(github_asset="game-{version}.zip")
        payload = archive_bytes("First build")
        previous = release(payload, tag="v1.0", asset="game-1.0.zip", asset_id=18)
        visible = release(payload, tag="v2.0-rc1", asset="game-2.0-rc1.zip", prerelease=True)
        draft = release(payload, tag="v2.0", draft=True)
        visible["assets"].append({**visible["assets"][0], "name": "missing-digest.zip", "digest": None})
        previous["assets"].extend([{**previous["assets"][0], "name": "ambiguous.zip", "state": state}
                                   for state in ("uploaded", "starter")])
        with self.response([visible, draft, previous], payload):
            choices = release_archive_choices(self.publisher.home, "example/game", private=False, preferred="game-{version}.zip")
        self.assertEqual([(item["tag"], item["prerelease"]) for item in choices], [("v2.0-rc1", True), ("v1.0", False)])
        selected, = choices[0]["archives"]
        self.assertEqual([archive["source"]["asset"] for archive in choices[1]["archives"]], ["game-1.0.zip"])
        self.assertTrue(selected["preferred"])
        revision = self.publisher.status()["projects"][0]["revision"]
        request = queue_preparation(self.publisher, "remote", tag=choices[0]["tag"], asset=selected["source"]["asset"],
                                    archive_pin=selected["pin"], expected_revision=revision)
        replaced = release(payload, tag="v2.0-rc1", asset="game-2.0-rc1.zip", prerelease=True, asset_id=99)
        with self.response(replaced, payload) as fetch:
            work_preparations(self.publisher)
        fetch.assert_called_once()
        status = self.publisher.status()
        self.assertEqual(status["preparations"][0]["id"], request["id"])
        self.assertIn("selected GitHub archive changed", status["preparations"][0]["message"])
        self.assertNotIn("retry_source", status["preparations"][0])
        self.assertEqual(status["artifacts"], [])
        self.assertEqual(status["runs"], [])

        queue_preparation(self.publisher, "remote", tag=choices[0]["tag"], asset=selected["source"]["asset"],
                          archive_pin=selected["pin"], expected_revision=revision)
        with self.response(visible, payload):
            work_preparations(self.publisher)
        artifact, = self.publisher.status()["artifacts"]
        self.assertEqual(artifact["source"], selected["source"])

    def test_archive_pattern_suggestions_match_only_an_unambiguous_version(self):
        for name, tag, expected in (
            ("game-v1.2.3-rc.1-windows.zip", "v1.2.3-rc.1", "game-{tag}-windows.zip"),
            ("game_1.2.3_linux.tar.gz", "v1.2.3", "game_{version}_linux.tar.gz"),
            ("game-x64.zip", "v64", ""),
            ("game-21.2.3.zip", "v2.3", ""),
            ("game-1.2.3.zip", "v2.3", ""),
            ("game-v1.2.30.zip", "v1.2.3", ""),
            ("game-v1.2.3-v1.2.3.zip", "v1.2.3", ""),
            ("game-nightly.zip", "nightly", ""),
        ):
            with self.subTest(name=name, tag=tag):
                self.assertEqual(suggest_asset_pattern(name, tag), expected)

    def test_retrying_mapped_depots_rejects_a_replaced_archive_before_any_download(self):
        first, second = archive_bytes("Linux"), archive_bytes("Windows")
        metadata = release(first, asset="linux.zip")
        metadata["assets"] += release(second, asset="windows.zip", asset_id=43)["assets"]
        self.publisher.save_project("steam", "", "steamcmd", "123", depot="124", username="publisher",
                                    extra_depots="125", github_repository="example/game",
                                    github_depot_assets="124=linux.zip\n125=windows.zip")
        queue_preparation(self.publisher, "steam", latest=True)
        with self.response(metadata, first), patch("lib.publishing.preparation.download_release", side_effect=OSError):
            work_preparations(self.publisher)
        failed, = self.publisher.status()["preparations"]
        retry = retry_preparation(self.publisher, failed["id"])
        self.assertEqual(retry["source"]["tag"], "v1.2.3")
        self.assertEqual(set(retry["source"]["depots"]), {"124", "125"})

        metadata["assets"][1]["id"] = 44
        with self.response(metadata, first), patch("lib.publishing.preparation.download_release") as download:
            work_preparations(self.publisher)
        download.assert_not_called()
        snapshot = self.publisher.status()
        self.assertIn("selected depot archive changed", snapshot["preparations"][0]["message"])
        self.assertNotIn("retry_source", snapshot["preparations"][0])
        self.assertEqual(snapshot["artifacts"], [])
        self.assertEqual(snapshot["runs"], [])

    def test_steam_depots_are_reviewed_and_dispatched_as_one_app_build(self):
        first, second = archive_bytes("Linux"), archive_bytes("Windows")
        metadata = release(first, asset="linux.zip")
        metadata["assets"] += release(second, asset="windows.zip", asset_id=43)["assets"]
        for layout in ("local", "retained"):
            with self.subTest(layout=layout):
                mount = self.home / "mount"
                mount.mkdir(exist_ok=True)
                saved = self.publisher.save_project(layout, "", "steamcmd", "123" if layout == "local" else "223",
                    depot="124", username="publisher", extra_depots="125", github_repository="example/game",
                    github_storage=str(mount) if layout == "retained" else "")
                with self.response([metadata], first):
                    choice = release_archive_choices(self.home, "example/game", private=False)[0]
                values = {depot: item["pin"] + "|" + item["source"]["asset"]
                          for depot, item in zip(("124", "125"), choice["archives"])}
                revision = next(p["revision"] for p in self.publisher.status()["projects"] if p["id"] == saved["id"])
                with self.assertRaisesRegex(ValueError, "every Steam depot"):
                    queue_preparation(self.publisher, saved["id"], tag=choice["tag"], expected_revision=revision,
                                      depots={"124": values["124"]})
                with self.assertRaisesRegex(ValueError, "distinct archive"):
                    queue_preparation(self.publisher, saved["id"], tag=choice["tag"], expected_revision=revision,
                                      depots={"124": values["124"], "125": values["124"]})
                queue_preparation(self.publisher, saved["id"], tag=choice["tag"], expected_revision=revision, depots=values)

                @contextmanager
                def respond(path, accept, token, *, download=False, timeout=30):
                    body = (first if path.endswith("/42") else second) if download else json.dumps(metadata).encode()
                    yield BytesIO(body)

                def mount_id(fd):
                    return int(Path(os.readlink(f"/proc/self/fd/{fd}")).is_relative_to(mount))

                with patch("lib.publishing.github._response", side_effect=respond), \
                        patch("lib.publishing.handoff.mount_id", side_effect=mount_id):
                    work_preparations(self.publisher)
                    status = self.publisher.status()
                    artifact = next(item for item in status["artifacts"] if item["project"] == saved["id"])
                    self.assertEqual(artifact["file_count"], 2)
                    self.assertFalse(any(run["artifact"] == artifact["id"] for run in status["runs"]))
                    self.assertEqual(set(artifact["source"]["depots"]), {"124", "125"})

                    def check_script(command, *, preview):
                        script = Path(command[4])
                        app = script.read_text()
                        self.assertNotIn("SetLive", app)
                        self.assertEqual('"Preview" "1"' in app, preview)
                        for depot, contents in (("124", "Linux"), ("125", "Windows")):
                            depot_script = script.with_name(f"depot-{depot}.vdf")
                            self.assertIn(f'"{depot}" "{depot_script}"', app)
                            path = depot_script.read_text().split('"ContentRoot" "')[1].split('"')[0]
                            self.assertEqual((Path(path) / "index.html").read_text(), contents)

                    def check_preview(command, *, on_output, **kwargs):
                        check_script(command, preview=True)
                        on_output(f'Successfully finished AppID {saved["target"]} build preview.')
                        return 0

                    with patch("lib.publishing.steam_preview.executable", return_value="/fixture/steamcmd"), \
                            patch("lib.publishing.steam_preview.run_streamed", side_effect=check_preview) as preview:
                        if layout == "retained":
                            missing = artifact["depot_archives"]["125"]
                            (mount / ARCHIVE_DIRECTORY / (missing["id"] + ".archive")).unlink()
                            queue_steam_preview(self.publisher, artifact["id"])
                            work_preparations(self.publisher)
                            preview.assert_not_called()
                            failed = next(item for item in self.publisher.status()["artifacts"] if item["id"] == artifact["id"])
                            self.assertEqual(failed["steam_preview"]["state"], "failed")
                            self.assertTrue(failed["archive_needs_restore"])
                            queue_archive_restore(self.publisher, artifact["id"])
                            work_preparations(self.publisher)
                        queue_steam_preview(self.publisher, artifact["id"])
                        with file_lock(self.publisher.store.root / "steamcmd.lock"):
                            work_preparations(self.publisher)
                            preview.assert_not_called()
                        work_preparations(self.publisher)
                        preview.assert_called_once()
                        with self.publisher.store.transaction() as db:
                            checked = self.publisher.store.get(db, "artifacts", artifact["id"])
                        self.assertEqual(checked["steam_preview"]["state"], "verified")
                        self.assertFalse(any(run["artifact"] == artifact["id"] for run in self.publisher.status()["runs"]))

                    def check_command(publishing, run, command, **kwargs):
                        check_script(command, preview=False)
                        return {"state": "uploaded", "receipt": "456"}

                    run = self.publisher.upload(artifact["id"], principal="operator")
                    with patch("lib.publishing.worker.executable", return_value="/fixture/steamcmd"), \
                            patch("lib.publishing.worker.execute", side_effect=check_command) as execute:
                        work(self.publisher, queue="dispatch")
                    execute.assert_called_once()
                    with self.publisher.store.transaction() as db:
                        self.assertEqual(self.publisher.store.get(db, "runs", run["id"])["receipt"], "456")

    def test_steam_depot_schedule_waits_for_every_archive_and_skips_prepared_sets(self):
        payload = archive_bytes("fixture")
        project_args = {"depot": "124", "username": "publisher", "extra_depots": "125", "github_repository": "example/game"}
        self.publisher.save_project("multi", "", "steamcmd", "123", **project_args)
        with self.assertRaisesRegex(ValueError, "one GitHub archive filename"):
            self.publisher.schedule("multi", 60)
        mapping = "124=linux-{tag}.zip\n125=win-{version}.zip"
        with self.assertRaisesRegex(ValueError, "each configured Steam depot"):
            self.publisher.save_project("multi", "", "steamcmd", "123", github_depot_assets=mapping.partition("\n")[0], **project_args)
        linux = release(payload, asset="linux-v1.2.3.zip")
        both = {**linux, "assets": linux["assets"] + release(payload, asset="win-1.2.3.zip", asset_id=43)["assets"]}
        with self.response([both], payload):
            choice, = release_archive_choices(self.home, "example/game", private=False)
        revision = self.publisher.status()["projects"][0]["revision"]
        selected = {depot: item["pin"] + "|" + item["source"]["asset"]
                    for depot, item in zip(("124", "125"), choice["archives"])}
        request = queue_preparation(self.publisher, "multi", tag=choice["tag"], expected_revision=revision,
                                    depots=selected, remember="versioned")
        status = self.publisher.status()
        self.assertEqual(status["projects"][0]["github_depot_assets"], {"124": "linux-{tag}.zip", "125": "win-{version}.zip"})
        self.assertEqual(status["projects"][0]["revision"], request["project_revision"])
        self.assertEqual(status["runs"], [])
        with self.response(both, payload):
            work_preparations(self.publisher)
        self.assertEqual(self.publisher.status()["artifacts"][0]["source"]["depots"]["124"]["asset"], "linux-v1.2.3.zip")
        self.publisher.remove_artifact(self.publisher.status()["artifacts"][0]["id"])
        job = self.publisher.schedule("multi", 60)
        with self.response(linux, payload) as fetch:
            for _ in range(3):
                self.poll(job)
            self.assertFalse(any(call.kwargs.get("download") for call in fetch.call_args_list))
        status = self.publisher.status()
        self.assertEqual(status["jobs"][0]["state"], "enabled")
        self.assertIn("Steam depot 125", status["jobs"][0]["last_error"])
        self.assertEqual(status["artifacts"], [])
        linux["assets"] += release(payload, asset="win-1.2.3.zip", asset_id=43)["assets"]
        with self.response(linux, payload) as fetch:
            self.poll(job)
            self.poll(job)
            self.assertEqual(sum(bool(call.kwargs.get("download")) for call in fetch.call_args_list), 2)
        status = self.publisher.status()
        self.assertEqual(len(status["artifacts"]), 1)
        self.assertEqual(status["runs"], [])
        self.assertEqual(status["jobs"][0]["last_source"], status["artifacts"][0]["source"])

    def test_steam_depots_enforce_a_shared_unpacked_size_limit(self):
        payload = archive_bytes("123456")
        metadata = release(payload, asset="linux.zip")
        metadata["assets"] += release(payload, asset="windows.zip", asset_id=43)["assets"]
        self.publisher.save_project("multi", "", "steamcmd", "123", depot="124", username="publisher",
                                    extra_depots="125", github_repository="example/game")
        with self.response([metadata], payload):
            choice, = release_archive_choices(self.home, "example/game", private=False)
        values = {depot: item["pin"] + "|" + item["source"]["asset"]
                  for depot, item in zip(("124", "125"), choice["archives"])}
        revision = self.publisher.status()["projects"][0]["revision"]
        queue_preparation(self.publisher, "multi", tag=choice["tag"], expected_revision=revision, depots=values)
        with self.response(metadata, payload), patch("lib.publishing.preparation.MAX_BYTES", 10):
            work_preparations(self.publisher)
        status = self.publisher.status()
        self.assertIn("size limit", status["preparations"][0]["message"])
        self.assertEqual(status["artifacts"], [])
        self.assertEqual(status["runs"], [])

    def test_provenance_links_only_the_matching_run_and_uses_signed_claims_for_exact_run(self):
        commit = "a" * 40
        checksum = "b" * 64
        source = {"repository": "example/game", "tag": "v1", "sha256": checksum}
        project = {"github_workflow": "release.yml"}
        run = {"id": 42, "head_branch": "v1", "head_sha": commit, "conclusion": "success"}
        with patch("lib.publishing.provenance._metadata",
                   side_effect=[{"sha": commit}, {"total_count": 1, "workflow_runs": [run]}]) as metadata:
            self.assertEqual(release_provenance(self.home, source, project, "token"), {"commit": commit, "matched_run": 42})
        self.assertIn("head_sha=" + commit, metadata.call_args.args[0])
        with patch("lib.publishing.provenance._metadata",
                   side_effect=[{"sha": commit}, {"total_count": 2, "workflow_runs": [run, run]}]):
            self.assertEqual(release_provenance(self.home, source, project, ""), {"commit": commit})
        result = [{"verificationResult": {"signature": {"certificate": {
            "sourceRepositoryURI": "https://github.com/example/game", "sourceRepositoryDigest": commit,
            "runInvocationURI": "https://github.com/example/game/actions/runs/42/attempts/2"}},
            "statement": {"subject": [{"digest": {"sha256": checksum}}],
                          "predicate": {"runDetails": {"metadata": {"invocationId": "https://elsewhere.example.test"}}}}}}]
        with patch.dict(os.environ, {"GH_TOKEN": "ambient-token", "GH_CONFIG_DIR": "/other"}), \
                patch("lib.publishing.provenance.shutil.which", return_value="/fixture/gh"), \
                patch("lib.publishing.provenance.run_captured", return_value=subprocess.CompletedProcess([], 0, json.dumps(result))) as gh:
            self.assertEqual(verify_archive(self.home, self.home / "archive.zip", source, commit, "release.yml"),
                             ["42/attempts/2"])
            self.assertIn("example/game/.github/workflows/release.yml", gh.call_args.args[0])
            self.assertIn(commit, gh.call_args.args[0])
            self.assertNotIn("GH_TOKEN", gh.call_args.kwargs["env"])
            self.assertNotIn("GH_CONFIG_DIR", gh.call_args.kwargs["env"])
            with self.assertRaisesRegex(ReleaseImportError, "could not be verified"):
                verify_archive(self.home, self.home / "archive.zip", {**source, "sha256": "c" * 64}, commit, "release.yml")

    def test_required_provenance_retries_tag_lookup_with_current_login(self):
        source = {"repository": "example/game", "tag": "v1"}
        project = {"github_attest": True, "github_private": True}
        with patch("lib.publishing.provenance._metadata", side_effect=[GitHubSignInRequired(), {"sha": "a" * 40}]) as metadata, \
                patch("lib.publishing.github._github_token", return_value="fresh-token"):
            self.assertEqual(release_provenance(self.home, source, project, "old-token"), {"commit": "a" * 40})
        self.assertEqual([call.args[1] for call in metadata.call_args_list], ["old-token", "fresh-token"])

    def test_attestation_reports_login_and_retryable_errors_without_leaking_output(self):
        source = {"repository": "example/game", "sha256": "b" * 64}
        for diagnostic, error, message in (
            ("HTTP 401: Bad credentials", GitHubSignInRequired, "could not authenticate"),
            ("dial tcp: lookup api.github.com", GitHubRetry, "could not reach"),
            ('unknown command "attestation" for "gh"', ReleaseImportError, "Update GitHub CLI"),
            ("No attestations found", ReleaseImportError, "could not be verified"),
        ):
            with self.subTest(diagnostic=diagnostic), patch("lib.publishing.provenance.shutil.which", return_value="/fixture/gh"), \
                    patch("lib.publishing.provenance.run_captured", return_value=subprocess.CompletedProcess(
                        [], 1, "private-stdout", diagnostic + " private-stderr")), self.assertRaisesRegex(error, message) as caught:
                verify_archive(self.home, self.home / "archive.zip", source, "a" * 40, "release.yml")
            self.assertIs(type(caught.exception), error)
            self.assertNotIn("private-", str(caught.exception))

    def test_required_attestation_failure_prevents_preparation_and_reconfigured_signer_invalidates_it(self):
        self.configure(github_attest=True, github_workflow="release.yml", build_root=str(self.home))
        with self.assertRaisesRegex(ReleaseImportError, "requires a verified attestation"):
            queue_preparation(self.publisher, "remote")
        with self.assertRaises(ValueError):
            self.publisher.schedule("remote", 60, source="completed")
        payload = archive_bytes("Signed artifact")
        with self.response(release(payload), payload), \
                patch("lib.publishing.preparation.release_provenance", return_value={"commit": "a" * 40}), \
                patch("lib.publishing.preparation.verify_archive", side_effect=[ReleaseImportError("No verified attestation"), ["42/attempts/2"]]):
            queue_preparation(self.publisher, "remote", latest=True)
            work_preparations(self.publisher)
            self.assertEqual(self.publisher.status()["artifacts"], [])
            queue_preparation(self.publisher, "remote", latest=True)
            work_preparations(self.publisher)
        artifact, = self.publisher.status()["artifacts"]
        self.assertEqual(artifact["github_provenance"]["verified"], {"archive": ["42/attempts/2"]})
        with self.response(release(payload), payload) as response, \
                patch("lib.publishing.preparation.release_provenance", return_value={"commit": "b" * 40}):
            moved = queue_preparation(self.publisher, "remote", latest=True)
            work_preparations(self.publisher)
        response.assert_called_once()
        attempts = {item["id"]: item for item in self.publisher.status()["preparations"]}
        self.assertIn("tag moved", attempts[moved["id"]]["message"])
        self.publisher.save_project("next", "", "butler", "owner/game:next", github_repository="example/other",
                                    github_attest=True, github_workflow="release.yml")
        with self.assertRaisesRegex(ValueError, "configured repository and workflow"):
            self.publisher.prepare_itch_promotion(artifact["id"], "next")
        self.configure(github_attest=True, github_workflow="different.yml")
        with self.assertRaisesRegex(ValueError, "Project changed"):
            self.publisher.upload(artifact["id"])

    def test_schedule_deduplicates_and_prepares_a_replaced_asset_of_the_same_tag(self):
        self.configure()
        job = self.publisher.schedule("remote", 60)
        self.assertEqual(job["source"], "github")
        payload = archive_bytes("First build")
        with self.response(release(payload), payload) as fetch:
            self.poll(job)
            self.poll(job)
        self.assertEqual([call.args[0].rsplit("/", 1)[-1] for call in fetch.call_args_list], ["latest", "42", "latest"])
        status = self.publisher.status()
        self.assertEqual(len(status["preparations"]), 1)
        first, = status["artifacts"]
        self.assertEqual(status["jobs"][0]["last_source"], first["source"])
        newer = archive_bytes("Rebuilt release")
        with self.response(release(newer, asset_id=43), newer):
            self.poll(job)
        status = self.publisher.status()
        self.assertEqual({artifact["source"]["asset_id"] for artifact in status["artifacts"]}, {42, 43})
        self.assertEqual(status["runs"], [])

    def test_old_snapshot_is_reused_and_prerelease_schedule_waits_for_its_track(self):
        self.configure(github_prerelease=True, github_asset="game_{version}.zip")
        job = self.publisher.schedule("remote", 60, source="github")
        payload = archive_bytes("Prerelease")
        stable = release(payload, tag="v2.0.0", published_at="2026-10-10T12:00:00Z")
        draft = release(payload, tag="v3.0.0", draft=True, prerelease=True, published_at=None)
        with self.response([draft, stable], payload):
            for _ in range(3):
                self.poll(job)
        status = self.publisher.status()
        self.assertIn("Waiting for a published GitHub prerelease", status["jobs"][0]["last_error"])
        self.assertEqual(status["preparations"], [])
        current = release(payload, prerelease=True, asset="game_1.2.3.zip", published_at="2026-10-02T12:00:00Z")
        older = release(payload, prerelease=True, tag="v1.2.2", published_at="2026-10-01T12:00:00Z")
        with self.response([older, stable, current, draft], payload):
            queue_preparation(self.publisher, "remote", latest=True)
            work_preparations(self.publisher)
        artifact, = self.publisher.status()["artifacts"]
        with self.publisher.store.transaction() as db:
            legacy = self.publisher.store.get(db, "artifacts", artifact["id"])
            del legacy["source"]["size"]
            self.publisher.store.put(db, "artifacts", legacy)
        with self.response([older, stable, current, draft], payload) as fetch:
            self.poll(job)
            self.poll(job)
        self.assertEqual([call.args[0] for call in fetch.call_args_list], ["/repos/example/game/releases?per_page=30"] * 2)
        status = self.publisher.status()
        self.assertEqual([item["id"] for item in status["artifacts"]], [artifact["id"]])
        self.assertEqual(status["jobs"][0]["last_source"]["asset"], "game_1.2.3.zip")
        self.assertNotIn("last_error", status["jobs"][0])

    def test_pausing_a_schedule_during_download_invalidates_its_preparation(self):
        payload = archive_bytes("Build in progress")

        for layout in ("single", "multiple"):
            with self.subTest(layout=layout):
                metadata = release(payload)
                if layout == "single":
                    self.configure()
                    project = "remote"
                else:
                    project = "multi"
                    metadata["assets"] += release(payload, asset="windows.zip", asset_id=43)["assets"]
                    filename = metadata["assets"][0]["name"]
                    self.publisher.save_project(project, "", "steamcmd", "123", depot="124", username="publisher",
                        extra_depots="125", github_repository="example/game",
                        github_depot_assets=f"124={filename}\n125=windows.zip")
                job = self.publisher.schedule(project, 60)

                @contextmanager
                def respond(path, accept, token, *, download=False):
                    if download and path.endswith("/42"):
                        self.publisher.job_action(job["id"], "pause")
                    yield BytesIO(payload if download else json.dumps(metadata).encode())

                with patch("lib.publishing.github._response", side_effect=respond):
                    self.poll(job)
                status = self.publisher.status()
                saved_job = next(item for item in status["jobs"] if item["id"] == job["id"])
                self.assertEqual(saved_job["state"], "paused")
                self.assertEqual(status["artifacts"], [])
                self.assertEqual(status["preparations"], [])
                self.assertEqual(list((self.publisher.store.root / "artifacts").iterdir()), [])

    def test_single_archive_schedule_waits_for_actions_to_attach_the_build(self):
        self.configure()
        job = self.publisher.schedule("remote", 5)
        payload = archive_bytes("Build completed")
        metadata = release(payload)
        archive = metadata["assets"].pop()
        for asset in (None, {**archive, "state": "starter"}, None):
            metadata["assets"] = [asset] if asset is not None else []
            with self.response(metadata, payload) as fetch:
                self.poll(job)
            fetch.assert_called_once()
        saved, = self.publisher.status()["jobs"]
        self.assertEqual(saved["state"], "enabled")
        self.assertEqual(saved["failures"], 0)
        self.assertIn("Waiting for the configured archive", saved["last_error"])
        metadata["assets"] = [archive]
        with self.response(metadata, payload):
            self.poll(job)
        status = self.publisher.status()
        artifact, = status["artifacts"]
        self.assertEqual(status["jobs"][0]["last_build"], {"id": artifact["id"], "version": artifact["build_id"]})
        self.assertEqual(status["runs"], [])

    def test_temporary_github_failures_delay_polling_and_recover_without_resuming(self):
        self.configure()
        job = self.publisher.schedule("remote", 5)
        timestamp = 1_800_000_000
        response = Mock(status=403)
        headers = {"Retry-After": "800", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(timestamp + 900)}
        response.getheader.side_effect = headers.get
        connection = Mock()
        connection.getresponse.return_value = response
        with patch("lib.publishing.github.http.client.HTTPSConnection", return_value=connection), \
                patch("time.time", return_value=timestamp):
            self.poll(job)
            schedule, = self.publisher.status()["jobs"]
            self.assertEqual(schedule["next_at"], timestamp + 900)
            headers.clear()
            response.read.return_value = b'{"message":"You have exceeded a secondary rate limit."}'
            self.poll(job)
            self.assertIn("GitHub rate limited", self.publisher.status()["jobs"][0]["last_error"])
            response.status = 503
            for _ in range(2):
                self.poll(job)
            self.assertEqual(self.publisher.status()["jobs"][0]["next_at"], timestamp + 480)
            connection.request.side_effect = http.client.RemoteDisconnected()
            self.poll(job)
            schedule, = self.publisher.status()["jobs"]
            self.assertEqual(schedule["state"], "enabled")
            self.assertEqual(schedule["failures"], 0)
            self.assertIn("Could not reach GitHub", schedule["last_error"])
            self.assertEqual(self.publisher.status()["preparations"], [])
        payload = archive_bytes("Build following outage")
        with self.response(release(payload), payload):
            self.poll(job)
        status = self.publisher.status()
        self.assertEqual(status["artifacts"][0]["build_id"], "v1.2.3")
        self.assertNotIn("last_error", status["jobs"][0])
        self.assertNotIn("transient_failures", status["jobs"][0])
        self.assertEqual(status["runs"], [])

    def test_github_preparation_continues_after_storefront_logout_or_authentication_failure(self):
        self.configure()
        job = self.publisher.schedule("remote", 60)
        PublishingAuth(self.publisher).logout("butler")
        payload = archive_bytes("Ready for review after logout")
        with self.response(release(payload), payload):
            self.poll(job)
        artifact, = self.publisher.status()["artifacts"]
        self.publisher.upload(artifact["id"], principal="operator")
        with patch("lib.publishing.worker.upload_command", return_value=["mock-butler"]), \
                patch("lib.publishing.worker.execute", return_value={"state": "unknown", "needs_login": True}):
            work(self.publisher, queue="dispatch")
        newer = archive_bytes("Next build while signed out")
        with self.response(release(newer, tag="v1.2.4", asset_id=43), newer):
            self.poll(job)
        status = self.publisher.status()
        self.assertEqual(status["jobs"][0]["state"], "enabled")
        self.assertEqual(status["artifacts"][0]["build_id"], "v1.2.4")
        self.assertEqual([item["state"] for item in status["runs"]], ["unknown"])

    def test_mounted_archive_is_replayed_locally_after_review_and_removed_after_last_reference(self):
        mount = self.home / "mount"
        mount.mkdir()
        mounted = True

        def mount_id(fd):
            return int(mounted and Path(os.readlink(f"/proc/self/fd/{fd}")).is_relative_to(mount))

        self.configure(github_storage=str(mount))
        self.publisher.save_project("promote", "", "butler", "owner/game:web",
                                    github_repository="example/game", github_asset="game.zip")
        payload = archive_bytes("Reviewed build")
        with patch("lib.publishing.handoff.mount_id", side_effect=mount_id), self.response(release(payload), payload) as fetch:
            queue_preparation(self.publisher, "remote", latest=True)
            work_preparations(self.publisher)
            artifact, = self.publisher.status()["artifacts"]
            retained, = (mount / ".basaltwater-github-archives").iterdir()
            self.assertEqual(retained.read_bytes(), payload)
            self.assertFalse((self.publisher.store.root / "artifacts").exists())
            promoted = self.publisher.prepare_itch_promotion(artifact["id"], "promote")
            self.publisher.remove_artifact(artifact["id"])
            work_preparations(self.publisher)
            self.assertTrue(retained.exists())
            run = self.publisher.upload(promoted["id"], principal="panel-admin")
            retained.write_bytes(b"changed")
            with patch("lib.publishing.worker.upload_command") as command:
                work(self.publisher, queue="dispatch")
            command.assert_not_called()
            self.assertEqual(self.publisher.status()["runs"][0]["state"], "preflight-failed")
            retained.write_bytes(payload)
            retry = self.publisher.upload(promoted["id"], principal="panel-admin")
            self.assertNotEqual(run["id"], retry["id"])

            def upload_command(publisher, saved, build):
                snapshot = Path(build["snapshot"])
                self.assertTrue(snapshot.is_relative_to(self.publisher.store.root / "archive-work"))
                self.assertEqual((snapshot / "index.html").read_text(), "Reviewed build")
                return ["mock-butler"]

            with patch("lib.publishing.worker.upload_command", side_effect=upload_command), \
                    patch("lib.publishing.worker.execute", return_value={"state": "succeeded", "finished": now()}) as native:
                work(self.publisher, queue="dispatch")
            native.assert_called_once()
            self.assertFalse((self.publisher.store.root / "archive-work/butler").exists())
            self.publisher.remove_artifact(promoted["id"])
            mounted = False
            work_preparations(self.publisher)
            self.assertTrue(retained.exists())
            mounted = True
            with patch("lib.publishing.release_storage.now", return_value=now() + 300):
                work_preparations(self.publisher)
            self.assertFalse(retained.exists())
        self.assertEqual(fetch.call_count, 2)

    def test_missing_mount_never_downloads_to_the_root_disk(self):
        mount = self.home / "unmounted"
        mount.mkdir()
        self.configure(github_storage=str(mount))
        payload = archive_bytes("No mount")
        with self.response(release(payload), payload) as fetch:
            queue_preparation(self.publisher, "remote", latest=True)
            work_preparations(self.publisher)
        self.assertEqual(fetch.call_count, 1)
        self.assertIn("Mount the configured", self.publisher.status()["preparations"][0]["message"])
        self.assertFalse(list(mount.iterdir()))
        with self.publisher.store.transaction() as db:
            self.assertEqual(self.publisher.store.records(db, "archive_cleanup"), [])

    def test_schedule_waits_for_the_archive_mount_and_recovers_on_its_own(self):
        mount = self.home / "mount"
        mounted = False

        def mount_id(fd):
            return int(mounted and Path(os.readlink(f"/proc/self/fd/{fd}")).is_relative_to(mount))

        self.configure(github_storage=str(mount))
        job = self.publisher.schedule("remote", 5, source="github")
        payload = archive_bytes("Build following mount outage")
        with patch("lib.publishing.handoff.mount_id", side_effect=mount_id), self.response(release(payload), payload) as fetch:
            self.poll(job)
            mount.mkdir()
            for _ in range(3):
                self.poll(job)
            self.assertEqual(fetch.call_count, 4)
            status = self.publisher.status()
            schedule, = status["jobs"]
            self.assertEqual(schedule["state"], "enabled")
            self.assertEqual(schedule["failures"], 0)
            self.assertIn("Mount the configured", schedule["last_error"])
            self.assertEqual(status["preparations"], [])
            self.assertEqual(status["artifacts"], [])
            self.assertEqual(list(mount.iterdir()), [])
            with self.publisher.store.transaction() as db:
                self.assertEqual(self.publisher.store.records(db, "archive_cleanup"), [])
            mounted = True
            self.poll(job)
        self.assertEqual(fetch.call_count, 6)
        status = self.publisher.status()
        artifact, = status["artifacts"]
        stored, = (mount / ARCHIVE_DIRECTORY).iterdir()
        self.assertEqual(stored.read_bytes(), payload)
        self.assertEqual(artifact["archive_storage"]["mount"], str(mount))
        self.assertNotIn("last_error", status["jobs"][0])
        self.assertEqual(status["runs"], [])

    def test_configured_disk_is_used_for_new_destinations_with_a_root_owned_mount(self):
        mount = self.home / "mount"
        mount.mkdir()
        directory = mount / ARCHIVE_DIRECTORY
        directory.mkdir(mode=0o700)
        self.configure()
        self.configure(project_id="custom", github_storage=str(self.home / "other"))

        def mount_id(fd):
            return int(Path(os.readlink(f"/proc/self/fd/{fd}")).is_relative_to(mount))

        with patch("lib.publishing.handoff.mount_id", side_effect=mount_id):
            configure_archive_default(str(self.home), str(mount))
            self.configure()
            self.configure(project_id="custom")
            self.configure(project_id="local", github_storage="")
            self.configure(project_id="new")
            saved = {project["id"]: project for project in self.publisher.status()["projects"]}
            self.assertNotIn("github_storage", saved["remote"])
            self.assertNotIn("github_storage", saved["local"])
            self.assertEqual(saved["custom"]["github_storage"], str(self.home / "other"))
            self.assertEqual(saved["new"]["github_storage"], str(mount))

            payload = archive_bytes("Keep this on the configured disk")
            original_mkdir = os.mkdir

            def mkdir(path, *args, **kwargs):
                if path == ARCHIVE_DIRECTORY:
                    raise PermissionError("The publishing user cannot write to the mount root")
                return original_mkdir(path, *args, **kwargs)

            with self.response(release(payload), payload), patch("os.mkdir", side_effect=mkdir):
                queue_preparation(self.publisher, "new", latest=True)
                work_preparations(self.publisher)
        stored, = directory.iterdir()
        self.assertEqual(stored.read_bytes(), payload)
        artifact, = self.publisher.status()["artifacts"]
        self.assertEqual(artifact["archive_storage"]["mount"], str(mount))
        self.assertEqual(self.publisher.status()["runs"], [])
        configure_archive_default(str(self.home), "")
        self.configure(project_id="after-clear")
        status = self.publisher.status()
        saved = {project["id"]: project for project in status["projects"]}
        self.assertEqual(saved["new"]["github_storage"], str(mount))
        self.assertNotIn("github_storage", saved["after-clear"])
        self.assertEqual(stored.read_bytes(), payload)

    def test_restore_pins_original_asset_and_cannot_replace_archive_with_different_bytes(self):
        mount = self.home / "mount"
        mount.mkdir()

        def mount_id(fd):
            return int(Path(os.readlink(f"/proc/self/fd/{fd}")).is_relative_to(mount))

        self.configure(github_storage=str(mount))
        payload = archive_bytes("Build reviewed by publisher")
        with patch("lib.publishing.handoff.mount_id", side_effect=mount_id):
            with self.response(release(payload), payload):
                queue_preparation(self.publisher, "remote", latest=True)
                work_preparations(self.publisher)
            artifact, = self.publisher.status()["artifacts"]
            archive, = (mount / ".basaltwater-github-archives").iterdir()
            archive.unlink()
            self.publisher.upload(artifact["id"], principal="operator")
            with patch("lib.publishing.worker.upload_command") as upload:
                work(self.publisher, queue="dispatch")
            upload.assert_not_called()
            self.assertTrue(self.publisher.status()["artifacts"][0]["archive_needs_restore"])

            restore = queue_archive_restore(self.publisher, artifact["id"])
            self.assertEqual(queue_archive_restore(self.publisher, artifact["id"])["id"], restore["id"])
            with self.assertRaisesRegex(ValueError, "restore to finish"):
                self.publisher.remove_artifact(artifact["id"])
            with self.response(release(payload), bytes(len(payload))) as fetch:
                work_preparations(self.publisher)
            self.assertEqual(fetch.call_args.args[0], "/repos/example/game/releases/assets/42")
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(list(archive.parent.iterdir()), [])
            self.assertIn("SHA-256", self.publisher.status()["preparations"][0]["message"])

            queue_archive_restore(self.publisher, artifact["id"])
            with self.response(release(payload), payload) as fetch:
                work_preparations(self.publisher)
            self.assertEqual(fetch.call_args.args[0], "/repos/example/game/releases/assets/42")
            self.assertEqual(archive.read_bytes(), payload)
            state = self.publisher.status()
            self.assertNotIn("archive_needs_restore", state["artifacts"][0])
            self.assertEqual(state["preparations"][0]["artifact"], artifact["id"])
            self.assertEqual([item["state"] for item in state["runs"]], ["preflight-failed"])
            self.assertEqual(list(archive.parent.iterdir()), [archive])

    def test_itch_preview_offers_to_restore_a_missing_archive(self):
        mount = self.home / "mount"
        mount.mkdir()
        self.configure(github_storage=str(mount))
        identity = credential_paths("butler", self.home)
        identity.write_text("fixture-key")
        identity.chmod(0o600)
        payload = archive_bytes("Build reviewed by publisher")

        def mount_id(fd):
            return int(Path(os.readlink(f"/proc/self/fd/{fd}")).is_relative_to(mount))

        with patch("lib.publishing.handoff.mount_id", side_effect=mount_id), self.response(release(payload), payload):
            queue_preparation(self.publisher, "remote", latest=True)
            work_preparations(self.publisher)
            artifact, = self.publisher.status()["artifacts"]
            archive, = (mount / ARCHIVE_DIRECTORY).iterdir()
            archive.unlink()
            queue_preview(self.publisher, artifact["id"])
            with patch("lib.publishing.itch.run_streamed") as native:
                work_preparations(self.publisher)
            native.assert_not_called()
            failed, = self.publisher.status()["artifacts"]
            self.assertEqual(failed["itch_preview"]["state"], "failed")
            self.assertTrue(failed["archive_needs_restore"])
            queue_archive_restore(self.publisher, artifact["id"])
            work_preparations(self.publisher)
        restored, = self.publisher.status()["artifacts"]
        self.assertEqual(restored["id"], artifact["id"])
        self.assertNotIn("archive_needs_restore", restored)
        self.assertEqual(archive.read_bytes(), payload)
        self.assertEqual(self.publisher.status()["runs"], [])

    def test_tar_wrapper_and_gnu_long_name_preserve_executable_and_reject_links(self):
        name = "game-1.2.3-linux.tar.gz"
        member = "game-1.2.3/" + "directory" * 12 + "/launch"
        output = BytesIO()
        with tarfile.open(fileobj=output, mode="w:gz", format=tarfile.GNU_FORMAT) as packed:
            root = tarfile.TarInfo(".")
            root.type = tarfile.DIRTYPE
            packed.addfile(root)
            entry = tarfile.TarInfo("./" + member)
            entry.mode = 0o755
            entry.size = 4
            packed.addfile(entry, BytesIO(b"game"))
        payload = output.getvalue()
        self.configure(github_asset="game-{version}-linux.tar.gz", github_unwrap=True)
        with self.response(release(payload, asset=name), payload):
            queue_preparation(self.publisher, "remote", latest=True)
            work_preparations(self.publisher)
        artifact, = self.publisher.status()["artifacts"]
        binary = Path(artifact["snapshot"], member.split("/", 1)[1])
        self.assertEqual(binary.read_bytes(), b"game")
        self.assertEqual(binary.stat().st_mode & 0o777, 0o700)
        bad = self.home / "bad.tar.gz"
        with tarfile.open(bad, "w:gz") as packed:
            link = tarfile.TarInfo("alias")
            link.type = tarfile.SYMTYPE
            link.linkname = "/etc/passwd"
            packed.addfile(link)
        with self.assertRaisesRegex(ReleaseImportError, "regular files and directories"):
            extract_release_archive(bad, self.home, name)
