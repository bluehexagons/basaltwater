"""Automatic SMB handoff from the build recipe to publishing preparation."""

from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
import grp
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import call, patch

from common import publishing_handoff_steps as setup
from lib.arg_parser import create_setup_argument_parser
from lib.atomic_io import read_json_file, write_json_atomic
from lib.config import SetupConfig
from lib.publishing.workflow import Publishing
from lib.publishing.archive import ARCHIVE_RECORD, load_archive
from lib.publishing.build_recipe import build_and_complete, build_and_submit
from lib.publishing.build_reports import REPORT
from lib.publishing.cli import add_publishing_subparser, run_publishing_command
from lib.publishing.handoff import STATE_DIR, receive_inbox, submit_export
from lib.remote_utils import CommandTimeoutError
from plugins.post_setup import build_post_setup_steps


class PublishingHandoffTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.inbox = self.root / "inbox"
        self.releases = self.root / "builds"
        self.state = self.root / STATE_DIR
        self.export = self.root / "export"
        for path in (self.inbox, self.releases, self.state, self.export):
            path.mkdir(mode=0o700)
        (self.export / "game").write_bytes(b"completed game")
        (self.export / "game").chmod(0o755)
        self.group = grp.getgrgid(os.getgid()).gr_name
        self.releases.chmod(0o2750)

    def submit(self, version):
        with patch("lib.publishing.handoff.filesystem", return_value="cifs"):
            return submit_export(str(self.export), str(self.inbox), "game-linux", version)

    def receive(self, expected_mount="/"):
        return receive_inbox(str(self.inbox), str(self.releases), self.group, expected_mount=str(expected_mount))

    def test_builder_submission_reaches_publisher_awaiting_approval(self):
        first = self.submit("v1.2.3")
        self.assertEqual(self.receive(), 1)
        self.assertEqual(list(self.inbox.iterdir()), [])
        root = self.releases / "game-linux"
        version, source = load_archive(str(root))
        self.assertEqual((version, source["sha256"]), ("v1.2.3", first["sha256"]))
        self.assertEqual((root / source["archive"]).stat().st_mode & 0o777, 0o640)
        home = self.root / "publisher"
        home.mkdir()
        publishing = Publishing(str(home))
        publishing.save_project("linux", "", "butler", "owner/game:linux", archive_root=str(root))
        artifact = publishing.prepare("linux")
        self.assertTrue(artifact["entries"][0]["executable"])
        self.assertEqual(publishing.status()["runs"], [])

    def test_recipe_reports_success_and_waits_for_receiver_to_accept_bytes(self):
        with patch("lib.publishing.build_recipe.filesystem", return_value="cifs"), \
                patch("lib.publishing.handoff.filesystem", return_value="cifs"), \
                patch("lib.publishing.build_recipe.run_streamed", return_value=0), redirect_stderr(StringIO()):
            result = build_and_submit(str(self.export), str(self.inbox), "game-linux", "v1", ["./build"], timeout=60)
        root = self.releases / "game-linux"
        report = read_json_file(str(self.inbox / f"build-status-{result['build_job']}.json"))
        self.assertEqual(report["state"], "submitted")
        self.assertFalse((root / ARCHIVE_RECORD).exists())
        self.assertEqual(self.receive(), 1)
        self.assertEqual(read_json_file(str(root / REPORT))["state"], "received")
        self.assertEqual(load_archive(str(root))[0], "v1")
        self.assertEqual(list(self.inbox.iterdir()), [])

        # A delayed builder write cannot replace the verified receiver outcome.
        write_json_atomic(str(self.inbox / f"build-status-{report['job']}.json"), report)
        self.assertEqual(self.receive(), 0)
        self.assertEqual(read_json_file(str(root / REPORT))["state"], "received")

    def test_receiver_retries_terminal_reports_and_receipts_after_storage_error(self):
        with patch("lib.publishing.build_recipe.filesystem", return_value="cifs"), \
                patch("lib.publishing.handoff.filesystem", return_value="cifs"), redirect_stderr(StringIO()):
            with patch("lib.publishing.build_recipe.run_streamed", return_value=17):
                with self.assertRaisesRegex(ValueError, "exited with status 17"):
                    build_and_submit(str(self.export), str(self.inbox), "game-linux", "v1", ["./build"], timeout=60)
            with patch("lib.publishing.build_reports.store_report", side_effect=OSError("disk full")):
                self.assertEqual(self.receive(), 0)
            self.assertEqual(len(list(self.state.glob("build-status-*.json"))), 1)
            self.assertEqual(self.receive(), 0)
            root = self.releases / "game-linux"
            self.assertEqual(read_json_file(str(root / REPORT))["state"], "failed")
            with patch("lib.publishing.build_recipe.run_streamed", return_value=0):
                result = build_and_submit(str(self.export), str(self.inbox), "game-linux", "v2", ["./build"], timeout=60)
            self.assertTrue(result["submission"].startswith("build-submission-"))
            with patch("lib.publishing.build_reports.store_report", side_effect=OSError("disk full")):
                self.assertEqual(self.receive(), 1)
            self.assertFalse((self.state / result["submission"]).exists())
            self.assertEqual(len(list(self.state.glob("build-outcome-*.json"))), 1)
            self.assertEqual(load_archive(str(root))[0], "v2")
            with patch("lib.publishing.handoff._store_submission", side_effect=AssertionError("ZIP was already accepted")):
                self.assertEqual(self.receive(), 0)
            self.assertEqual(read_json_file(str(root / REPORT))["state"], "received")

    def test_failed_recipe_and_rejected_handoff_preserve_the_previous_completed_zip(self):
        self.submit("v1")
        self.assertEqual(self.receive(), 1)
        with patch("lib.publishing.build_recipe.filesystem", return_value="cifs"), redirect_stderr(StringIO()), \
                patch("lib.publishing.build_recipe.run_streamed", return_value=17):
            with self.assertRaisesRegex(ValueError, "exited with status 17"):
                build_and_submit(str(self.export), str(self.inbox), "game-linux", "v2", ["./build"], timeout=60)
        self.assertEqual(self.receive(), 0)
        root = self.releases / "game-linux"
        self.assertEqual(read_json_file(str(root / REPORT))["state"], "failed")
        self.assertEqual(load_archive(str(root))[0], "v1")
        with patch("lib.publishing.build_recipe.filesystem", return_value="cifs"), \
                patch("lib.publishing.handoff.filesystem", return_value="cifs"), \
                patch("lib.publishing.build_recipe.run_streamed", return_value=0), redirect_stderr(StringIO()):
            result = build_and_submit(str(self.export), str(self.inbox), "game-linux", "v3", ["./build"], timeout=60)
            (self.inbox / result["submission"] / "v3.zip").write_bytes(b"bad archive")
            self.assertEqual(self.receive(), 0)
        self.assertEqual(read_json_file(str(root / REPORT))["state"], "rejected")
        self.assertEqual(load_archive(str(root))[0], "v1")

    def test_advisory_reports_cannot_forge_receipt_or_displace_newer_build(self):
        stamp = time.time()
        current = {"schema": 1, "job": "1" * 32, "stream": "game-linux", "version": "v2",
                   "state": "building", "started": stamp, "updated": stamp}
        for report in (current, {**current, "job": "2" * 32, "started": stamp - 1, "version": "v1"},
                       {**current, "job": "3" * 32, "state": "received"},
                       {**current, "job": "4" * 32, "stream": "../unsafe"}):
            write_json_atomic(str(self.inbox / f"build-status-{report['job']}.json"), report)
        self.assertEqual(self.receive(), 0)
        root = self.releases / "game-linux"
        self.assertEqual(read_json_file(str(root / REPORT)), current)
        self.assertFalse((root / ARCHIVE_RECORD).exists())

    def test_local_recipe_records_only_successful_exports(self):
        record = ".basaltwater/publishing-complete.json"
        with redirect_stderr(StringIO()), patch("lib.publishing.build_recipe.run_streamed", return_value=0):
            result = build_and_complete(str(self.root), "export", "v1", ["./build"], record=record, timeout=60)
        path = self.root / (record + ".build-status.json")
        report = read_json_file(str(path))
        self.assertEqual((report["state"], report["job"]), ("completed", result["build_job"]))
        with redirect_stderr(StringIO()), patch("lib.publishing.build_recipe.run_streamed", return_value=2):
            with self.assertRaisesRegex(ValueError, "exited with status 2"):
                build_and_complete(str(self.root), "export", "v2", ["./build"], record=record, timeout=60)
        self.assertEqual(read_json_file(str(path))["state"], "failed")
        self.assertEqual(read_json_file(str(self.root / record))["build_id"], "v1")

    def test_local_recipes_sharing_a_completion_record_are_serialized(self):
        record = ".basaltwater/publishing-complete.json"
        def competing_build(*args, **kwargs):
            with self.assertRaisesRegex(RuntimeError, "busy"):
                build_and_complete(str(self.root), "export", "v2", ["./second"], record=record, timeout=60)
            return 0

        with redirect_stderr(StringIO()), patch("lib.publishing.build_recipe.run_streamed", side_effect=competing_build) as spawn:
            build_and_complete(str(self.root), "export", "v1", ["./first"], record=record, timeout=60)
        spawn.assert_called_once()
        self.assertEqual(read_json_file(str(self.root / record))["build_id"], "v1")

    def test_recipe_cli_preserves_job_id_and_exit_status_on_failure(self):
        parser = argparse.ArgumentParser()
        add_publishing_subparser(parser.add_subparsers())
        argv = ["publish", "build-local", str(self.root), "export", "v1", "--json", "--", "./build", "a b", "", "--json"]
        report_name = ".basaltwater/publishing-complete.json.build-status.json"
        for why, status, issue in ((17, 1, "build_failed"), (CommandTimeoutError("private-argument", 60), 124, "wait_timeout")):
            result = {"side_effect": why} if isinstance(why, Exception) else {"return_value": why}
            with self.subTest(issue=issue), redirect_stderr(StringIO()), redirect_stdout(StringIO()) as output, \
                    patch("lib.publishing.build_recipe.run_streamed", **result) as spawn:
                args = parser.parse_args(argv)
                self.assertTrue(args.json)
                self.assertEqual(run_publishing_command(args), status)
                self.assertEqual(spawn.call_args.args[0], ["./build", "a b", "", "--json"])
            document = json.loads(output.getvalue())
            report = read_json_file(str(self.root / report_name))
            self.assertEqual((document["issue"], document["build_job"]), (issue, report["job"]))
            self.assertEqual(report["state"], "failed")
            self.assertNotIn("private-argument", output.getvalue())
            if issue == "build_failed":
                self.assertEqual(document["child_exit_code"], 17)

    def test_schedule_waits_for_first_handoff_and_prepares_it_automatically(self):
        home = self.root / "publisher"
        home.mkdir()
        publishing = Publishing(str(home))
        publishing.save_project("linux", "", "butler", "owner/game:linux", archive_root=str(self.releases / "game-linux"))
        job = publishing.schedule("linux", 5)
        for poll_at in range(int(job["next_at"]) + 1, int(job["next_at"]) + 1201, 300):
            with patch("lib.publishing.workflow.now", return_value=poll_at):
                publishing.tick()
        current = publishing.status()["jobs"][0]
        self.assertEqual((current["state"], current["failures"]), ("enabled", 0))
        self.submit("v1")
        self.assertEqual(self.receive(), 1)
        with patch("lib.publishing.workflow.now", return_value=current["next_at"] + 1):
            publishing.tick()
        self.assertEqual(publishing.status()["artifacts"][0]["build_id"], "v1")
        self.assertEqual(publishing.status()["runs"], [])

    def test_retries_immutable_versions_and_leaves_latest_for_review(self):
        first = self.submit("v1")
        self.assertEqual(self.receive(), 1)
        (self.export / "game").write_bytes(b"next game")
        self.submit("v2")
        self.assertEqual(self.receive(), 1)
        root = self.releases / "game-linux"
        (root / "v1.zip").unlink()
        (self.export / "game").write_bytes(b"completed game")
        self.assertEqual(self.submit("v1")["sha256"], first["sha256"])
        self.assertEqual(self.receive(), 1)
        self.assertEqual(load_archive(str(root))[0], "v2")
        (self.export / "game").write_bytes(b"different")
        conflict = self.submit("v1")
        with redirect_stderr(StringIO()) as log:
            self.assertEqual(self.receive(), 0)
        self.assertIn("different ZIP", log.getvalue())
        self.assertTrue((self.state / (".rejected-" + conflict["submission"])).is_dir())
        self.assertEqual(load_archive(str(root))[0], "v2")

    def test_interrupted_intake_retries_without_exposing_a_partial_release(self):
        request = self.submit("v1")
        (self.inbox / (".submission-" + "0" * 32)).mkdir()
        with patch("lib.publishing.handoff._write_archive_record", side_effect=OSError("disk full")), \
                redirect_stderr(StringIO()):
            self.assertEqual(self.receive(), 0)
        self.assertTrue((self.state / request["submission"]).is_dir())
        self.assertFalse((self.releases / "game-linux" / ARCHIVE_RECORD).exists())
        self.assertEqual(self.receive(), 1)
        self.assertEqual(load_archive(str(self.releases / "game-linux"))[0], "v1")
        self.assertEqual(len(list(self.inbox.iterdir())), 1)

    def test_rejects_tampered_bytes_and_unsafe_submission_without_holding_up_next_build(self):
        first = self.submit("v1")
        (self.inbox / first["submission"] / "v1.zip").write_bytes(b"tampered")
        second = self.submit("v2")
        folder = self.inbox / second["submission"]
        (folder / "v2.zip").unlink()
        (folder / "v2.zip").symlink_to(self.export / "game")
        self.submit("v3")
        with redirect_stderr(StringIO()):
            self.assertEqual(self.receive(), 1)
        self.assertEqual(load_archive(str(self.releases / "game-linux"))[0], "v3")
        self.assertEqual((self.export / "game").read_bytes(), b"completed game")

    def test_unmounted_inbox_and_storage_disk_fail_before_writing(self):
        with self.assertRaisesRegex(ValueError, "Mount the publishing SMB inbox"):
            submit_export(str(self.export), str(self.inbox), "game-linux", "v1")
        self.assertEqual(list(self.inbox.iterdir()), [])
        request = self.submit("v1")
        with self.assertRaisesRegex(ValueError, "data disk is unavailable"):
            self.receive(expected_mount=self.root)
        self.assertTrue((self.inbox / request["submission"]).exists())
        self.assertEqual(list(self.releases.iterdir()), [])

    def test_receiver_requires_private_claimed_storage(self):
        request = self.submit("v1")
        self.state.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "accessible only to its owner"):
            self.receive()
        self.assertTrue((self.inbox / request["submission"]).exists())
        self.assertEqual(list(self.state.iterdir()), [])


class PublishingInboxSetupTests(unittest.TestCase):
    def test_builder_setup_installs_and_verifies_the_managed_client(self):
        parser = create_setup_argument_parser("Setup", for_remote=True)
        args = parser.parse_args(["--system-type", "server_dev", "--username", "builder", "--publishing-client"])
        args.host = "localhost"
        config = SetupConfig.from_args(args, "server_dev")
        restored = SetupConfig.from_dict(config.host, config.system_type, config.to_dict())
        self.assertIn("--publishing-client", restored.to_remote_args())
        self.assertIn("--publishing-client", restored.to_setup_command())
        steps = dict(build_post_setup_steps(restored, lambda *args: ("", "")))
        with patch.object(setup, "is_dry_run", return_value=False), \
                patch.object(setup, "install_launcher", return_value="/usr/local/bin/basaltw") as install, \
                patch.object(setup, "run") as run:
            steps["Installing the command for game build recipes"](restored)
        install.assert_called_once_with("/opt/basaltwater/basaltwater.py", target_dir="/usr/local/bin")
        self.assertEqual(run.call_args_list, [
            call(["/usr/local/bin/basaltw", "publish", command, "--help"], capture_output=True, timeout=30)
            for command in ("submit", "build")
        ])

    def test_setup_parses_round_trips_and_orders_receiver_after_samba(self):
        parser = create_setup_argument_parser("Setup", for_remote=True)
        spec = ["/srv/release-data/incoming", "/srv/release-data/builds", "publisher"]
        args = parser.parse_args(["--system-type", "server_lite", "--username", "publisher", "--samba",
                                  "--share", "write", "incoming", spec[0], "writer", "--publishing-inbox", *spec])
        args.host = "localhost"
        config = SetupConfig.from_args(args, "server_lite")
        restored = SetupConfig.from_dict(config.host, config.system_type, config.to_dict())
        self.assertEqual(restored.publishing_inbox, spec)
        self.assertIn("--publishing-inbox", " ".join(restored.to_setup_command()))
        labels = [label for label, _ in build_post_setup_steps(restored, lambda *args: ("", ""))]
        self.assertLess(labels.index("Configuring Samba and reconciling shares"),
                        labels.index("Configuring automatic game build handoff"))

    def test_declared_release_share_must_be_read_only_and_match_read_group(self):
        spec = ["/srv/releases/incoming", "/srv/releases/builds", "smb_builds_read"]
        for mode, root in (("write", spec[1]), ("read", "/srv/releases")):
            with self.subTest(mode=mode, root=root), self.assertRaisesRegex(ValueError, "stay private"):
                SetupConfig(host="localhost", system_type="server_lite", username="publisher", enable_samba=True,
                            samba_shares=[["write", "incoming", spec[0], "build-writer"],
                                          [mode, "builds", root, "reader"]], publishing_inbox=spec)

    def test_storage_setup_installs_receiver_and_enables_only_the_timer(self):
        data = "/srv/release-data"
        spec = [data + "/incoming", data + "/builds", "publisher"]
        config = SetupConfig(host="localhost", system_type="server_lite", username="publisher",
                             enable_samba=True, machine_type="vm", publishing_inbox=spec,
                             samba_shares=[["write", "incoming", spec[0], "writer"]])
        with patch.object(setup, "is_dry_run", return_value=False), \
                patch.object(setup, "storage_mounts", return_value=[SimpleNamespace(path=data)]), \
                patch.object(setup, "assert_declared_storage_mount") as mount, \
                patch.object(setup, "directory_fd") as directory, \
                patch.object(setup.os, "fstat", return_value=SimpleNamespace(st_uid=0, st_mode=0o755)), \
                patch.object(setup.grp, "getgrnam", return_value=SimpleNamespace(gr_gid=1000)), \
                patch.object(setup, "snapshot_unit_file", return_value=None), \
                patch.object(setup, "_archive_destination"), \
                patch.object(setup, "replace_units") as units:
            directory.return_value.__enter__.return_value = 42
            setup.configure_publishing_inbox(config)
        self.assertEqual([call.args[1] for call in mount.call_args_list], spec[:2])
        files = units.call_args.args[0]
        self.assertIn(f"RequiresMountsFor={data}", files[setup.SERVICE])
        self.assertIn(f"ConditionPathIsMountPoint={data}", files[setup.SERVICE])
        self.assertIn(f"--mount {data}", files[setup.SERVICE])
        self.assertIn("publish inbox-receive", files[setup.SERVICE])
        self.assertEqual(units.call_args.kwargs["activate"], (setup.TIMER,))
