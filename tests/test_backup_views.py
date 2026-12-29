"""Tests for reading and restoring backups without root."""

from __future__ import annotations

import argparse
from contextlib import contextmanager, redirect_stdout
import io
import json
import os
from pathlib import Path
import pwd
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from lib import backup_views as client
from lib.agent import backups
from sync.service_tools import backup_views as service

OLD, NEW = "2026-01-14T030000Z", "2026-01-15T030000Z"


class Fixture(unittest.TestCase):
    """A real socket and real files. Only the mount and the switch of account need root."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(os.path.realpath(temporary.name))
        self.root, self.source, self.points, self.mirror = root, root / "repos", root / "points", root / "mirror"
        for copy, text in ((self.source, "now, longer"), (self.points / OLD, "old"), (self.points / NEW, "new one"),
                           (self.mirror, "mirrored")):
            (copy / "app").mkdir(parents=True)
            (copy / "app" / "main.py").write_text(text)
        (self.points / OLD / "app" / "lost.md").write_text("lost")
        (self.points / ".incomplete-2026-01-16T030000Z").mkdir()
        (self.source / "app" / "added.py").write_text("added")
        account = pwd.getpwuid(os.getuid())
        self.saved = {"username": account.pw_name, "system_type": "server_lite", "backup_specs": [
            [str(self.source), str(self.mirror), "weekly"],
            [str(self.source), str(self.points), "daily", "keep=2", "git=include"],
        ]}
        self.may_enter = True
        for target, value in (
            ("load_setup_config", lambda: self.saved),
            ("account_may", lambda *_arguments: self.may_enter),
            ("read_only_view", self.view),
        ):
            patcher = patch.object(service, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        quiet = patch.object(service.sys, "stderr", io.StringIO())
        self.log = quiet.start()
        self.addCleanup(quiet.stop)
        path = str(root / "socket")
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(path)
        listener.listen()
        for module, name, value in ((client, "BACKUP_SOCKET", path), (service, "IDLE_SECONDS", 0.05)):
            patcher = patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.stop = threading.Event()
        thread = threading.Thread(target=self.serve, args=(listener,))
        thread.start()
        self.addCleanup(listener.close)
        self.addCleanup(thread.join)
        self.addCleanup(self.stop.set)

    def serve(self, listener: socket.socket) -> None:
        while not self.stop.is_set():
            service.serve(listener)

    @staticmethod
    @contextmanager
    def view(directory: int):
        yield directory

    def request(self, message: bytes) -> dict:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.connect(client.BACKUP_SOCKET)
            connection.sendall(message)
            with connection.makefile("rb") as stream:
                return json.loads(stream.readline())

    def run_command(self, *arguments: str) -> tuple[int, dict]:
        parser = argparse.ArgumentParser()
        backups.add_backups_parser(parser.add_subparsers())
        results = []
        for extra in (["--json"], []) if arguments[0] != "restore" else (["--json"],):
            output = io.StringIO()
            with redirect_stdout(output):
                results.append((backups.run_backups_command(parser.parse_args(["backups", *arguments, *extra])),
                                output.getvalue()))
        self.assertEqual(len({code for code, _output in results}), 1)
        return results[0][0], json.loads(results[0][1])


class TestService(Fixture):
    def test_lists_complete_copies_of_reachable_sources(self) -> None:
        mirror, points = client.list_backups()
        self.assertEqual((points["copies"], points["keep"], points["git"]), ([OLD, NEW], 2, True))
        self.assertEqual((mirror["copies"], mirror["keep"], mirror["git"]), ([client.MIRROR], 0, False))
        self.may_enter = False
        self.assertEqual(client.list_backups(), [])
        with self.assertRaisesRegex(RuntimeError, "no longer available"), client.open_copy(str(self.points), NEW):
            pass

    def test_missing_destination_is_a_problem_of_that_backup(self) -> None:
        self.saved["backup_specs"][0][1] = str(self.root / "detached")
        mirror, points = client.list_backups()
        self.assertEqual(mirror["copies"], [])
        self.assertIn("disk is missing", mirror["problem"])
        self.assertEqual(points["copies"], [OLD, NEW])

    def test_opens_only_listed_copies(self) -> None:
        with client.open_copy(str(self.points), OLD) as view:
            self.assertEqual(os.listdir(view), ["app"])
            self.assertFalse(os.get_inheritable(view))
        for destination, copy in ((self.points, ".incomplete-2026-01-16T030000Z"), (self.points, "../repos"),
                                  (self.points, client.MIRROR), (self.source, client.MIRROR), (self.mirror, NEW)):
            with self.subTest(copy=copy), self.assertRaisesRegex(RuntimeError, "no longer available"), \
                    client.open_copy(str(destination), copy):
                pass

    def test_refuses_other_accounts_before_reading_the_request(self) -> None:
        with patch.object(service.struct, "unpack", return_value=(1, 4242, 4242)), \
                self.assertRaisesRegex(RuntimeError, f"Only {self.saved['username']} can read"):
            client.list_backups()

    def test_malformed_requests_get_an_answer(self) -> None:
        for message in (b"\n", b"[]\n", b"\xff\n", b"[" * 10_000 + b"\n", b'{"action":"open"}\n',
                        b'{"action":"open","destination":[],"copy":{}}\n', b'{"action":"list","copy":"x"}\n'):
            with self.subTest(message=message[:20]):
                self.assertFalse(self.request(message)["ok"])
        self.assertEqual(len(client.list_backups()), 2)

    def test_client_reads_whole_replies_and_rejects_partial_ones(self) -> None:
        def answer(*parts: bytes) -> None:
            connection, _address = listener.accept()
            with connection:
                connection.recv(1024)
                for part in parts:
                    connection.sendall(part)

        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(self.root / "other-socket"))
            listener.listen()
            for parts, expected in (((b'{"ok":true,"backups":', b"[]}\n"), []), ((b'{"ok":true',), "no complete answer"),
                                    ((b"x" * 2048,), "no complete answer"), ((b'{"ok":true}\n',), "did not open")):
                with self.subTest(parts=len(parts)), patch.object(client, "BACKUP_SOCKET", str(self.root / "other-socket")), \
                        patch.object(client, "MAX_REPLY", 1024):
                    thread = threading.Thread(target=answer, args=parts)
                    thread.start()
                    try:
                        if expected == []:
                            self.assertEqual(client.list_backups(), [])
                        else:
                            with self.assertRaisesRegex(RuntimeError, expected), client.open_copy("/srv/points", NEW):
                                pass
                    finally:
                        thread.join()

    def test_a_deleted_source_needs_its_parent(self) -> None:
        account = pwd.getpwuid(os.getuid())
        checked = []
        with patch.object(service, "account_may", lambda _permission, path, _uid: checked.append(path) or True):
            self.assertTrue(service.may_read_source(str(self.root / "gone"), account))
            self.assertTrue(service.may_read_source(str(self.root / "gone" / "deeper"), account))
            stranger = pwd.struct_passwd(("other", "x", os.getuid() + 1, 1, "", "/", "/bin/sh"))
            self.assertTrue(service.may_read_source(str(self.root / "gone"), stranger))
            self.assertFalse(service.may_read_source(str(self.root / "gone" / "deeper"), stranger))
        self.assertEqual(checked, [str(self.root)] * 3)

    def test_requires_one_systemd_listener(self) -> None:
        for uid, environment in ((1000, {"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "1"}), (0, {}),
                                 (0, {"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "2"})):
            with self.subTest(uid=uid, environment=environment), patch.object(service.os, "geteuid", return_value=uid), \
                    patch.dict(os.environ, environment, clear=True), self.assertRaises(SystemExit):
                service.main()


class TestReadOnlyView(unittest.TestCase):
    def test_unmounts_before_anyone_receives_the_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, patch.object(service, "RUNTIME_DIRECTORY", temporary), \
                patch.object(service, "_mount_call") as mount:
            directory = os.open(temporary, os.O_PATH)
            self.addCleanup(os.close, directory)
            state = os.statvfs_result((0,) * 8 + (os.ST_RDONLY, 255))
            with patch.object(service.os, "fstatvfs", return_value=state), service.read_only_view(directory):
                bind, protect, unmount = mount.call_args_list
                self.assertEqual((bind.args[0], bind.args[4]), ("mount", service._MS_BIND))
                self.assertTrue(protect.args[4] & service._MS_RDONLY and protect.args[4] & service._MS_REMOUNT)
                self.assertEqual((unmount.args[0], unmount.args[2]), ("umount2", service._MNT_DETACH))
                self.assertEqual(os.listdir(temporary), [])
            # Without a real mount the directory stays writable, which must never be passed on.
            with self.assertRaisesRegex(OSError, "read-only"), service.read_only_view(directory):
                self.fail("A writable directory was passed on")
            mount.side_effect = [None, OSError("refused"), None]
            with self.assertRaisesRegex(OSError, "refused"), service.read_only_view(directory):
                self.fail("An unprotected directory was passed on")
            self.assertEqual(mount.call_args.args[0], "umount2")
            self.assertEqual(os.listdir(temporary), [])


class TestCommand(Fixture):
    def test_lists_every_copy_of_a_path_with_restore_points_first(self) -> None:
        code, result = self.run_command("list", str(self.source / "app" / "lost.md"))
        self.assertEqual((code, result["current"]), (0, {"state": "missing"}))
        points, mirror = result["backups"]
        self.assertEqual([(copy["copy"], copy["state"]) for copy in points["copies"]], [(NEW, "missing"), (OLD, "file")])
        self.assertEqual(points["copies"][1]["bytes"], 4)
        self.assertEqual([copy["state"] for copy in mirror["copies"]], ["missing"])
        self.assertEqual(len(self.run_command("list")[1]["backups"]), 2)
        self.assertEqual(len(self.run_command("list", "--from", f"{self.mirror}/")[1]["backups"]), 1)

    def test_files_describes_one_copy(self) -> None:
        directory = str(self.source / "app")
        self.assertEqual([entry["name"] for entry in self.run_command("files", directory)[1]["entries"]], ["main.py"])
        old = self.run_command("files", directory, "--at", "2026-01-14")[1]
        self.assertEqual((old["copy"], [entry["name"] for entry in old["entries"]]), (OLD, ["lost.md", "main.py"]))
        self.assertEqual(self.run_command("files", f"{directory}/lost.md")[1]["copy"], OLD)

    def test_closed_target_suggests_another_place(self) -> None:
        with patch.object(backups.os, "access", return_value=False):
            code, result = self.run_command("restore", str(self.source / "app" / "lost.md"))
        self.assertEqual((code, result["issue"]), (1, "permission_denied"))
        self.assertIn("--to PATH", result["error"])

    def test_failed_copy_leaves_the_current_file(self) -> None:
        failed = subprocess.CompletedProcess([], 11, "", "rsync: write failed: No space left on device (28)\nrsync error: x\n")
        target = self.source / "app" / "main.py"
        with patch.object(backups.subprocess, "run", return_value=failed):
            code, result = self.run_command("restore", str(target), "--replace")
        self.assertEqual((code, target.read_text()), (1, "now, longer"))
        self.assertIn("No space left on device", result["error"])
        self.assertIn("same command again", result["error"])

    def test_explains_what_has_no_backup(self) -> None:
        for arguments, message in (
            (["restore", str(self.root / "other")], f"Directories with a backup: {self.source}"),
            (["restore", str(self.source / "never")], "No copy holds"),
            (["files", str(self.source / "app"), "--at", "2025"], "No copy from 2025 holds"),
        ):
            with self.subTest(arguments=arguments):
                code, result = self.run_command(*arguments)
                self.assertEqual(code, 2)
                self.assertIn(message, result["error"])
        with patch.object(client, "BACKUP_SOCKET", str(self.root / "absent")):
            self.assertIn("no backup service", self.run_command("list")[1]["error"])


@unittest.skipUnless(shutil.which("rsync"), "rsync is not installed")
class TestRestore(Fixture):
    def test_restores_the_newest_copy_that_holds_a_missing_file(self) -> None:
        target = self.source / "app" / "lost.md"
        code, result = self.run_command("restore", str(target))
        self.assertEqual((code, result["copy"], result["action"], result["files"]), (0, OLD, "restored", 1))
        self.assertEqual(target.read_text(), "lost")
        self.assertNotIn("note", result)

    def test_existing_file_needs_a_choice(self) -> None:
        target = self.source / "app" / "main.py"
        code, result = self.run_command("restore", str(target))
        self.assertEqual((code, result["issue"]), (2, "invalid_input"))
        self.assertIn("--replace", result["error"])
        self.assertEqual(self.run_command("restore", str(target), "--to", str(self.root / "new" / "main.py"))[0], 0)
        self.assertEqual((self.root / "new" / "main.py").read_text(), "new one")
        self.assertEqual(target.read_text(), "now, longer")
        code, result = self.run_command("restore", str(target), "--replace", "--at", "2026-01-14")
        self.assertEqual((code, result["action"], target.read_text()), (0, "replaced", "old"))
        self.assertEqual(Path(result["previous"]).read_text(), "now, longer")

    def test_existing_directory_only_gains_missing_files(self) -> None:
        directory = self.source / "app"
        directory.chmod(0o700)
        code, result = self.run_command("restore", str(directory), "--at", "2026-01-14")
        self.assertEqual((code, result["action"], result["files"]), (0, "added_missing_files", 1))
        self.assertEqual({path.name: path.read_text() for path in directory.iterdir()},
                         {"main.py": "now, longer", "added.py": "added", "lost.md": "lost"})
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)

    def test_deleted_directory_continues_an_interrupted_restore(self) -> None:
        self.source.rename(self.root / "aside")
        staged = self.root / f".repos.restoring-{NEW}"
        (staged / "stale").mkdir(parents=True)
        code, result = self.run_command("restore", str(self.source))
        self.assertEqual((code, result["restored_to"]), (0, str(self.source)))
        self.assertEqual([str(path.relative_to(self.source)) for path in sorted(self.source.rglob("*"))],
                         ["app", "app/main.py"])
        self.assertFalse(staged.exists())

    def test_link_keeps_a_directory_on_its_disk(self) -> None:
        disk = self.root / "disk"
        (self.source / "app").rename(disk)
        (self.source / "app").symlink_to(disk)
        code, result = self.run_command("restore", str(self.source / "app"), "--at", "2026-01-14")
        self.assertEqual((code, result["restored_to"], (disk / "lost.md").read_text()), (0, str(disk), "lost"))
        self.assertTrue((self.source / "app").is_symlink())
        # The path through the link finds the same backup when it names the real directory.
        self.saved["backup_specs"] = [[str(disk), str(self.points / OLD / "app"), "daily"]]
        self.assertEqual(self.run_command("files", str(self.source / "app" / "lost.md"))[0], 0)

    def test_does_not_follow_links_inside_a_copy(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "secret").write_text("secret")
        (self.points / NEW / "way").symlink_to(outside)
        code, result = self.run_command("restore", str(self.source / "way" / "secret"))
        self.assertEqual(code, 2)
        self.assertIn("No copy holds", result["error"])
        self.assertEqual(self.run_command("restore", str(self.source / "way"))[0], 0)
        self.assertTrue((self.source / "way").is_symlink())

    def test_unreadable_files_make_the_restore_incomplete(self) -> None:
        if os.getuid() == 0:
            self.skipTest("Root can read every file")
        closed = self.points / OLD / "app" / "lost.md"
        closed.chmod(0)
        self.addCleanup(closed.chmod, 0o600)
        code, result = self.run_command("restore", str(self.source / "app"), "--at", "2026-01-14", "--to",
                                        str(self.root / "partial"))
        self.assertEqual((code, result["issue"], result.get("files")), (1, "incomplete_restore", None))
        self.assertTrue(any("app/lost.md" in problem and "/proc" not in problem for problem in result["problems"]))
        self.assertEqual(os.listdir(self.root / "partial"), ["main.py"])

    def test_text_output_names_what_changed(self) -> None:
        parser = argparse.ArgumentParser()
        backups.add_backups_parser(parser.add_subparsers())

        def run(*arguments: str) -> str:
            output = io.StringIO()
            with redirect_stdout(output):
                backups.run_backups_command(parser.parse_args(["backups", *arguments]))
            return output.getvalue()

        directory = self.source / "app"
        text = run("restore", str(directory), "--from", str(self.points), "--at", "2026-01-14")
        self.assertIn(f"Added missing files to {directory} from {OLD} (1 file)", text)
        text = run("restore", str(directory), "--from", str(self.mirror), "--replace")
        self.assertIn(f"Restored {directory} from mirror (1 file)", text)
        self.assertIn(f"previous version is in {directory}.before-restore-", text)
        self.assertIn("leaves out .git", text)
        self.saved["backup_specs"] = [[str(self.source), str(self.root / "detached"), "daily"]]
        self.assertIn("no copy yet", run("list"))
        self.saved["backup_specs"] = []
        self.assertIn("No backups are configured", run("list"))

    def test_replacement_that_cannot_be_moved_puts_the_current_file_back(self) -> None:
        target, rename = self.source / "app" / "main.py", os.rename

        def refuse(source: str, destination: str) -> None:
            if ".restoring-" in source:
                raise OSError("Device or resource busy")
            rename(source, destination)

        with patch.object(backups.os, "rename", refuse):
            code, result = self.run_command("restore", str(target), "--replace")
        self.assertEqual((code, target.read_text()), (1, "now, longer"))
        self.assertIn("busy", result["error"])


if __name__ == "__main__":
    unittest.main()
