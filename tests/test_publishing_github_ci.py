"""GitHub publishing schedules and mounted release retention."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from lib.publishing import Publishing
from lib.publishing_github import ReleaseImportError, extract_release_archive
from lib.publishing_preparation import queue_preparation, work_preparations
from lib.publishing_store import now
from lib.publishing_worker import work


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
        self.enterContext(patch("lib.publishing_worker.os.geteuid", return_value=1000))

    def configure(self, **options):
        self.publisher.save_project("remote", "", "butler", "owner/game:test",
                                    github_repository="example/game", **{"github_asset": "game.zip", **options})

    def response(self, metadata, payload: bytes):
        @contextmanager
        def respond(path, accept, token, *, download=False):
            yield BytesIO(payload if download else json.dumps(metadata).encode())

        return patch("lib.publishing_github._response", side_effect=respond)

    def poll(self, job):
        with self.publisher.store.transaction() as db:
            current = self.publisher.store.get(db, "jobs", job["id"])
            current["next_at"] = 0
            self.publisher.store.put(db, "jobs", current)
        self.publisher.tick()
        work_preparations(self.publisher)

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
        self.configure()
        job = self.publisher.schedule("remote", 60)
        payload = archive_bytes("Build in progress")

        @contextmanager
        def respond(path, accept, token, *, download=False):
            if download:
                self.publisher.job_action(job["id"], "pause")
            yield BytesIO(payload if download else json.dumps(release(payload)).encode())

        with patch("lib.publishing_github._response", side_effect=respond):
            self.poll(job)
        status = self.publisher.status()
        self.assertEqual(status["jobs"][0]["state"], "paused")
        self.assertEqual(status["artifacts"], [])
        self.assertEqual(status["preparations"], [])
        self.assertEqual(list((self.publisher.store.root / "artifacts").iterdir()), [])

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
        with patch("lib.publishing_handoff.mount_id", side_effect=mount_id), self.response(release(payload), payload) as fetch:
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
            with patch("lib.publishing_worker.upload_command") as command:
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

            with patch("lib.publishing_worker.upload_command", side_effect=upload_command), \
                    patch("lib.publishing_worker.execute", return_value={"state": "succeeded", "finished": now()}) as native:
                work(self.publisher, queue="dispatch")
            native.assert_called_once()
            self.assertFalse((self.publisher.store.root / "archive-work/butler").exists())
            self.publisher.remove_artifact(promoted["id"])
            mounted = False
            work_preparations(self.publisher)
            self.assertTrue(retained.exists())
            mounted = True
            with patch("lib.publishing_release_storage.now", return_value=now() + 300):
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
