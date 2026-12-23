"""Shared ZIP source, pinned upload bytes and workspace recovery."""

from __future__ import annotations

import argparse
from contextlib import contextmanager, redirect_stdout
import grp
from io import StringIO
import json
import os
from pathlib import Path
import stat
import unittest
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo

from lib.publishing import steam
from lib.publishing.archive import ARCHIVE_RECORD, complete_archive, load_archive, transfer_archive, unpack_archive
from lib.publishing.artifacts import scan
from lib.publishing.auth import credential_paths
from lib.publishing.cli import add_publishing_subparser, run_publishing_command
from lib.publishing.preparation import queue_preparation
from lib.publishing.store import file_lock, private_directory
from lib.publishing.worker import work
from tests import test_publishing as fixtures


class PublishingArchiveTests(unittest.TestCase):
    complete = fixtures.PublishingTests.complete

    def setUp(self):
        fixtures.PublishingTests.setUp(self)
        # Simulate a non-root worker without changing the archive's filesystem identity.
        worker_os = self.enterContext(patch("lib.publishing.worker.os", wraps=os))
        worker_os.geteuid.return_value = 1000
        self.share = self.home / "read-only-share"
        self.share.mkdir()
        self.workspace = self.publisher.store.root / "archive-work"
        self.publisher.save_project("shared", "", "butler", "owner/game:web", archive_root=str(self.share))

    def complete_archive(self, version, body):
        name = f"game-{version}.zip"
        executable = ZipInfo("game")
        executable.external_attr = (stat.S_IFREG | 0o755) << 16
        with ZipFile(self.share / name, "w") as archive:
            archive.writestr(executable, body)
        return complete_archive(str(self.share), name, version)

    def test_each_native_tool_gets_reviewed_version_after_completion_record_advances(self):
        first = self.complete_archive("v1", "Old version")
        self.publisher.save_project("steam", "", "steamcmd", "123", depot="124", username="publisher", archive_root=str(self.share))
        for project in ("shared", "steam"):
            self.assertEqual(queue_preparation(self.publisher, project)["source"], {"kind": "archive"})
        work(self.publisher, queue="preparation")
        status = self.publisher.status()
        self.assertEqual(status["runs"], [])
        self.assertEqual(len(status["artifacts"]), 2)
        self.assertFalse((self.workspace / "preparation").exists())
        for artifact in status["artifacts"]:
            self.assertNotIn("snapshot", artifact)
            self.assertEqual(artifact["source"]["sha256"], first["sha256"])
            self.publisher.upload(artifact["id"], principal="operator")
        self.complete_archive("v2", "New version")
        native = credential_paths("butler", self.home)
        native.touch(mode=0o600)

        def upload(publishing, run, command, **kwargs):
            service = run["project_config"]["provider"]
            payload = self.workspace / service / "payload"
            self.assertEqual((payload / "game").read_text(), "Old version")
            self.assertEqual((payload / "game").stat().st_mode & 0o777, 0o700)
            if service == "butler":
                self.assertIn(str(payload), command)
                self.assertIn("v1", command)
            else:
                app = Path(command[command.index("+run_app_build") + 1])
                self.assertEqual(app.parent, self.workspace / service / "steam")
                self.assertIn(f'"Desc" "v1 ({run["id"]})"', app.read_text())
                self.assertIn(f'"BuildOutput" "{app.parent / "output"}"', app.read_text())
                self.assertIn(f'"ContentRoot" "{payload}"', app.read_text())
                self.assertNotIn("SetLive", app.read_text())
            return {"state": "uploaded", "receipt": "456"}

        with patch("lib.publishing.worker.executable", return_value="/fake/publisher"), \
                patch("lib.publishing.worker.execute", side_effect=upload) as execute:
            work(self.publisher, queue="dispatch")
        self.assertEqual(execute.call_count, 2)
        self.assertEqual(list(self.workspace.iterdir()), [])
        self.assertEqual({(run["build_id"], run["state"], run["approved_by"]) for run in self.publisher.status()["runs"]},
                         {("v1", "uploaded", "operator")})

        steam_upload = next(run for run in self.publisher.status()["runs"] if run["project"] == "steam")
        (self.share / first["archive"]).unlink()
        current = {"betas": {"public": {"buildid": "10"}, "test": {"buildid": "100"}}}
        live = {"betas": {"public": {"buildid": "10"}, "test": {"buildid": "456"}}}
        builds = {"builds": [{"buildid": "456"}]}
        with patch.object(steam, "request", side_effect=[builds, current, builds, current, {}, live]) as request:
            release = steam.prepare_beta(self.publisher, steam_upload["id"], "test")
            self.assertTrue(all(run["operation"] == "upload" for run in self.publisher.status()["runs"]))
            promotion = steam.queue_beta(self.publisher, release["id"], principal="operator")
            work(self.publisher, queue="dispatch")
        self.assertEqual(request.call_args_list[-2].args[1], "SetAppBuildLive")
        with self.publisher.store.transaction() as db:
            self.assertEqual(self.publisher.store.get(db, "runs", promotion["id"])["state"], "promoted")

    def test_modified_zip_blocks_upload_and_same_bytes_can_be_reapproved(self):
        self.complete_archive("v1", "Version one")
        artifact = self.publisher.prepare("shared")
        self.publisher.save_project("next", "", "butler", "owner/game:next", build_root=str(self.repo))
        promoted = self.publisher.prepare_itch_promotion(artifact["id"], "next")
        self.assertEqual(promoted["source"], artifact["source"])
        run = self.publisher.upload(promoted["id"], principal="operator")
        path = self.share / "game-v1.zip"
        original = path.read_bytes()
        path.write_bytes(original.replace(b"Version one", b"Version two"))
        with patch("lib.publishing.worker.execute") as execute:
            work(self.publisher, queue="dispatch")
        execute.assert_not_called()
        with self.publisher.store.transaction() as db:
            failed = self.publisher.store.get(db, "runs", run["id"])
            self.assertEqual(failed["state"], "preflight-failed")
            self.assertIn("SHA-256", failed["message"])
        self.assertEqual(list(self.workspace.iterdir()), [])
        path.write_bytes(original)
        retry = self.publisher.upload(promoted["id"], principal="operator")
        self.assertNotEqual(retry["id"], run["id"])

    def test_shared_upload_can_be_cancelled_during_staging(self):
        self.complete_archive("v1", "Game")
        artifact = self.publisher.prepare("shared")
        run = self.publisher.upload(artifact["id"], principal="operator")

        @contextmanager
        def cancel_before_unpack(source, workspace):
            with file_lock(self.publisher.store.root / "state.lock"):
                pass
            self.publisher.cancel(run["id"])
            with unpack_archive(source, workspace) as payload:
                yield payload

        with patch("lib.publishing.archive.unpack_archive", side_effect=cancel_before_unpack), \
                patch("lib.publishing.worker.upload_command") as command:
            work(self.publisher, queue="dispatch")
        command.assert_not_called()
        self.assertEqual(self.publisher.status()["runs"][0]["state"], "cancelled")
        self.assertFalse((self.workspace / "butler").exists())

    def test_copying_local_itch_build_rechecks_source_while_leaving_state_available(self):
        source = self.publisher.prepare("game")
        self.publisher.save_project("next", "", "butler", "owner/game:next", build_root=str(self.repo))

        def copy_then_change_project(*args):
            with file_lock(self.publisher.store.root / "state.lock"):
                pass
            entries = scan(*args)
            self.publisher.save_project("game", str(self.repo), "butler", "owner/game:changed")
            return entries

        with patch("lib.publishing.workflow.scan", side_effect=copy_then_change_project), \
                self.assertRaisesRegex(ValueError, "Project changed after preparation"):
            self.publisher.prepare_itch_promotion(source["id"], "next")
        self.assertEqual(list((self.publisher.store.root / "artifacts").iterdir()), [Path(source["snapshot"])])
        self.assertEqual([artifact["id"] for artifact in self.publisher.status()["artifacts"]], [source["id"]])

    def test_itch_promotion_keeps_its_copy_after_the_source_is_removed(self):
        source = self.publisher.prepare("game")
        self.publisher.save_project("next", "", "butler", "owner/game:next", build_root=str(self.repo))
        promoted = self.publisher.prepare_itch_promotion(source["id"], "next")
        self.publisher.remove_artifact(source["id"])
        self.publisher.verify_snapshot(promoted)
        self.assertEqual(promoted["digest"], source["digest"])
        self.assertEqual(self.publisher.status()["runs"], [])

    def test_schedule_skips_known_manifest_and_prepares_next_version(self):
        self.complete_archive("v1", "Version one")
        self.publisher.prepare("shared")
        job = self.publisher.schedule("shared", 60)
        with patch("lib.publishing.workflow.unpack_archive") as unpack:
            self.publisher.tick()
        unpack.assert_not_called()
        self.complete_archive("v2", "Version two")
        with patch("lib.publishing.workflow.now", return_value=job["next_at"] + 3601):
            self.publisher.tick()
        self.assertEqual({artifact["build_id"] for artifact in self.publisher.status()["artifacts"]}, {"v1", "v2"})
        self.assertEqual(self.publisher.status()["runs"], [])

    def test_destination_can_be_configured_before_its_first_handoff(self):
        first_release = self.home / "releases" / "web"
        self.publisher.save_project("new", "", "butler", "owner/game:web", archive_root=str(first_release))
        queue_preparation(self.publisher, "new")
        work(self.publisher, queue="preparation")
        request = self.publisher.status()["preparations"][0]
        self.assertEqual(request["state"], "failed")
        self.assertIn("submit a completed build first", request["message"])

        self.complete_archive("v1", "Game")
        transfer_archive(str(self.share), str(first_release))
        queue_preparation(self.publisher, "new")
        work(self.publisher, queue="preparation")
        self.assertEqual(self.publisher.status()["artifacts"][0]["build_id"], "v1")

    def test_cli_reports_missing_archive_completion_record(self):
        output = StringIO()
        parser = argparse.ArgumentParser()
        add_publishing_subparser(parser.add_subparsers())
        args = parser.parse_args(["publish", "prepare", "shared"])
        with patch("lib.publishing.cli.Publishing", return_value=self.publisher), redirect_stdout(output):
            self.assertNotEqual(run_publishing_command(args), 0)
        self.assertIn("No completed shared ZIP was found", json.loads(output.getvalue())["error"])

    def test_invalid_archive_sources_leave_the_previous_completion_record_intact(self):
        self.complete_archive("v1", "Game")
        old = (self.share / ARCHIVE_RECORD).read_bytes()
        (self.share / "alias.zip").symlink_to("game-v1.zip")
        os.link(self.share / "game-v1.zip", self.share / "hard.zip")
        for name in ("../game-v1.zip", "bad:stream.zip", "alias.zip", "hard.zip"):
            with self.subTest(name=name), self.assertRaises((OSError, ValueError)):
                complete_archive(str(self.share), name, "v2")
        self.assertEqual((self.share / ARCHIVE_RECORD).read_bytes(), old)

    def test_transfer_creates_group_readable_release_and_recovers_a_missing_record(self):
        source = self.complete_archive("v1", "Game")
        target = self.home / "releases" / "web"
        group = grp.getgrgid(os.getgid()).gr_name
        with patch("lib.publishing.archive.write_json_atomic", side_effect=OSError("write interrupted")):
            with self.assertRaises(OSError):
                transfer_archive(str(self.share), str(target), group=group)
        archive = target / source["archive"]
        original = archive.stat().st_ino
        self.assertFalse((target / ARCHIVE_RECORD).exists())
        partial = target / ".publishing-transfer.part"
        partial.write_bytes(b"Interrupted newer transfer")
        self.assertEqual(transfer_archive(str(self.share), str(target), group=group), source)
        self.assertFalse(partial.exists())
        self.assertEqual(archive.stat().st_ino, original)
        self.assertEqual(load_archive(str(target))[0], "v1")
        for path, mode in ((target.parent, 0o2750), (target, 0o2750),
                           (archive, 0o640), (target / ARCHIVE_RECORD, 0o640)):
            self.assertEqual(path.stat().st_gid, os.getgid())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)

    def test_transfer_leaves_previous_record_on_changed_source_or_conflicting_filename(self):
        self.complete_archive("v1", "Game")
        target = self.home / "releases"
        transfer_archive(str(self.share), str(target))
        old = (target / ARCHIVE_RECORD).read_bytes()

        source = self.complete_archive("v2", "Good")
        archive = self.share / source["archive"]
        data = archive.read_bytes()
        archive.write_bytes(data.replace(b"Good", b"Bad!"))
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            transfer_archive(str(self.share), str(target))
        self.assertFalse((target / archive.name).exists())

        archive.write_bytes(data)
        wrong = data.replace(b"Good", b"Bad!")
        (target / archive.name).write_bytes(wrong)
        with self.assertRaisesRegex(ValueError, "different ZIP"):
            transfer_archive(str(self.share), str(target))
        self.assertEqual((target / archive.name).read_bytes(), wrong)
        self.assertEqual((target / ARCHIVE_RECORD).read_bytes(), old)
        self.assertEqual(sorted(path.name for path in target.iterdir()),
                         ["game-v1.zip", "game-v2.zip", ARCHIVE_RECORD])

    def test_transfer_rejects_linked_directories(self):
        self.complete_archive("v1", "Game")
        alias = self.home / "alias"
        alias.symlink_to(self.share, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "linked ancestors"):
            transfer_archive(str(alias), str(self.home / "releases"))
        with self.assertRaisesRegex(ValueError, "symlink"):
            transfer_archive(str(self.share), str(alias / "releases"))
        self.assertFalse((self.share / "releases").exists())

    def test_interrupted_workspaces_are_reclaimed_under_their_own_leases(self):
        preparation = private_directory(self.workspace / "preparation")
        old_upload = private_directory(self.workspace / "steamcmd")
        with file_lock(self.publisher.store.root / "steamcmd.lock"):
            work(self.publisher)
            self.assertTrue(old_upload.is_dir())
        self.assertFalse(preparation.exists())
        work(self.publisher, queue="dispatch")
        self.assertFalse(old_upload.exists())

    def test_archive_project_cli_accepts_no_checkout_and_preserves_positional_checkout(self):
        parser = argparse.ArgumentParser()
        add_publishing_subparser(parser.add_subparsers())
        args = parser.parse_args(["publish", "project", "shared", "butler", "owner/game:web", "--archive-root", str(self.share)])
        self.assertEqual((args.repository, args.archive_root, args.provider), ("", str(self.share), "butler"))
        args = parser.parse_args(["publish", "project", "game", str(self.repo), "butler", "owner/game:web"])
        self.assertEqual(args.repository, str(self.repo))
