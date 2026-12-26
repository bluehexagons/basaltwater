"""Controller copies of a network, checked against a server stand-in."""

from __future__ import annotations

import argparse
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from common.service_tools import headscale_backup as service
from lib.headscale import backup, controller_backup as backups
from lib.headscale.management import ManagementBinding
from lib.headscale.management_cli import add_headscale_management_parser, run_headscale_management_command
from lib.headscale.transport import SSHBinding, TransportError

URL = "https://vpn.example.com"
SERVER = "e23c52b1-1e80-4f91-9a68-f15c530c1d21"


def snapshot(endpoint=URL):
    files = {name: name.encode() for name in backups.FILES}
    files["manifest.json"] = json.dumps({"schema": 1, "version": "0.29.9", "endpoint": endpoint,
                                         "base_domain": "mesh.example.com"}).encode()
    files["backup.json"] = json.dumps({"sha256": {
        name: hashlib.sha256(content).hexdigest() for name, content in files.items()
        if name not in {"backup.json", "RECOVERY.txt"}}}).encode()
    return files


class ControllerBackupTests(unittest.TestCase):
    def setUp(self):
        self.workspace = self.enterContext(tempfile.TemporaryDirectory())
        self.binding = ManagementBinding(SERVER, URL, SSHBinding("control.example.com", "/private/key", "/private/hosts"))
        self.files, self.nodes, self.reply, self.sent = snapshot(), [{"id": "1"}, {"id": "2"}], {"restored": True}, []
        self.requests = {"agent-1.mesh.example.com": b"request"}
        for name, value in {
            "resolve_management": lambda *args, **options: self.binding,
            "resource_lock": lambda *args, **options: nullcontext(),
            "_control": lambda *args: {"nodes": self.nodes},
            "exchange": self.exchange,
        }.items():
            self.enterContext(patch.object(backups, name, value))

    def exchange(self, ssh, name, request, timeout):
        self.assertEqual(("backup", URL), (name, request["endpoint"]))
        self.sent.append(request["action"])
        if request["action"] == "backup":
            return {"files": backup.pack(self.files), "certificates": backup.pack(self.requests)}
        if request["action"] == "certificates":
            if isinstance(self.requests, Exception):
                raise self.requests
            self.assertEqual(self.requests, backup.unpack(request["files"]))
            return {"registered": len(self.requests)}
        if request["action"] == "restore":
            self.assertEqual(self.files, backup.unpack(request["files"]))
            return self.reply
        return {"recorded": True}

    def test_backup_is_private_complete_and_knows_its_devices(self):
        self.assertIsNone(backups.unsaved_devices(SERVER, ["1"], workspace=self.workspace))
        path = backups.back_up("mesh", workspace=self.workspace)
        self.assertEqual(["backup", "confirm"], self.sent)
        self.assertEqual({*backups.FILES, backups.DEVICES, backups.CERTIFICATES}, {item.name for item in path.iterdir()})
        self.assertEqual({0o600}, {item.stat().st_mode & 0o777 for item in path.iterdir()})
        self.assertEqual({0o700}, {item.stat().st_mode & 0o777 for item in (path, path.parent, path.parent.parent)})
        self.assertEqual(self.files, backups.read_backup(path, URL)[0])
        self.assertEqual(1, backups.unsaved_devices(SERVER, ["1", "2", "3"], workspace=self.workspace))
        self.assertTrue(backups.backup_is_current(SERVER, ["1", "2"], workspace=self.workspace))
        old = path.with_name((datetime.now(timezone.utc) - timedelta(days=8)).strftime(backups.STAMP))
        path.rename(old)
        self.assertFalse(backups.backup_is_current(SERVER, ["1", "2"], workspace=self.workspace))

    def test_damaged_copy_is_never_kept_and_only_old_backups_are_dropped(self):
        root = Path(self.workspace, "headscale-backups", SERVER)
        kept = root / "my-notes"
        kept.mkdir(parents=True)
        for directory in (root.parent, root):
            directory.chmod(0o700)
        for day in range(1, 13):
            (root / f"202601{day:02}T000000Z").mkdir()
        self.files["noise.key"] = b"changed"
        with self.assertRaisesRegex(ValueError, "Damaged"):
            backups.back_up("mesh", workspace=self.workspace)
        self.assertEqual((["backup"], 13), (self.sent, len(list(root.iterdir()))))
        self.files = snapshot()
        path = backups.back_up("mesh", workspace=self.workspace)
        names = [item.name for item in backups.list_backups(SERVER, workspace=self.workspace)]
        self.assertEqual((backups.KEEP, "20260104T000000Z", path.name), (len(names), names[0], names[-1]))
        self.assertTrue(kept.is_dir())

    def command(self, *arguments):
        parser = argparse.ArgumentParser()
        add_headscale_management_parser(parser.add_subparsers())
        args = parser.parse_args(["headscale-manage", *arguments, "--workspace", self.workspace])
        output, errors = io.StringIO(), io.StringIO()
        with patch("lib.headscale.management.resolve_management", return_value=self.binding), \
                patch("lib.headscale.management.administer", return_value={"nodes": self.nodes}), \
                redirect_stdout(output), redirect_stderr(errors):
            return run_headscale_management_command(args), output.getvalue(), errors.getvalue()

    def _backed_up(self, days_ago, *devices):
        self.nodes = [{"id": device} for device in devices]
        path = backups.back_up("mesh", workspace=self.workspace)
        return path.rename(path.with_name((datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime(backups.STAMP)))

    def test_restore_prefers_the_newest_backup_that_holds_devices(self):
        self.assertIsNone(backups.default_backup(SERVER, workspace=self.workspace))
        empty = self._backed_up(40)
        self.assertEqual(empty, backups.default_backup(SERVER, workspace=self.workspace))
        network = self._backed_up(20, "1", "2")
        self._backed_up(1)
        self.assertEqual(network, backups.default_backup(SERVER, workspace=self.workspace))
        code, output, _ = self.command("restore", "mesh", "--dry-run")
        self.assertEqual(0, code)
        self.assertIn(f"Backup: {network} (Headscale 0.29.9, 2 enrolled systems)", output)

    def _keep(self, *devices, backup_time=1):
        from lib.headscale import setup

        status = {"side_effect": backup_time} if isinstance(backup_time, Exception) else {"return_value": {"backup": backup_time}}
        self.sent.clear()
        self.nodes = [{"id": device} for device in devices]
        with patch.object(setup, "administer", return_value={"nodes": self.nodes}), \
                patch.object(setup, "inspect_status", **status), redirect_stdout(io.StringIO()) as output:
            setup._keep_backup(SERVER, "mesh", workspace=self.workspace)
        return output.getvalue()

    def test_setup_never_backs_up_an_empty_server_over_a_saved_network(self):
        self._backed_up(20, "1", "2")
        output = self._keep(backup_time=None)
        self.assertIn("holds 2. Bring them back: basaltw headscale-manage restore mesh", output)
        self.assertEqual([], self.sent)

    def test_setup_backs_up_a_new_server_whose_device_numbers_repeat(self):
        self._backed_up(1, "1", "2")
        self.assertEqual("", self._keep("1"))
        self.assertEqual("", self._keep("1", backup_time=RuntimeError("an earlier server version")))
        self.assertIn("Network backed up to", self._keep("1", backup_time=None))
        self.assertEqual(["backup", "confirm"], self.sent)

    def test_restore_needs_a_matching_backup_and_consent(self):
        code, _, errors = self.command("restore", "mesh", "--yes")
        self.assertEqual((1, True), (code, "No backup of this network" in errors))
        self.assertEqual(0, self.command("backup", "mesh")[0])
        self.sent.clear()
        with patch("sys.stdin.isatty", return_value=False):
            code, output, _ = self.command("restore", "mesh")
        self.assertEqual((1, []), (code, self.sent))
        self.assertIn("has 2 enrolled systems now", output)
        self.assertEqual(0, self.command("restore", "mesh", "--yes")[0])
        self.assertEqual(["restore", "certificates"], self.sent)
        self.requests = TransportError("Unconfirmed")
        code, output, _ = self.command("restore", "mesh", "--yes")
        self.assertEqual((0, True), (code, "were not registered again" in output))
        self.requests = {}
        backups.list_backups(SERVER, workspace=self.workspace)[-1].joinpath(backups.CERTIFICATES).unlink()
        self.sent.clear()
        self.assertEqual(0, self.command("restore", "mesh", "--yes")[0])
        self.assertEqual(["restore"], self.sent, "Backups from earlier versions have no requests")
        self.reply = {"restored": False, "reason": "version"}
        code, _, errors = self.command("restore", "mesh", "--yes")
        self.assertEqual((1, True), (code, "Nothing changed: the server's Headscale version" in errors))
        self.binding = ManagementBinding(SERVER, "https://other.example.com", self.binding.ssh)
        code, _, errors = self.command("restore", "mesh", "--yes")
        self.assertEqual((1, True), (code, "belongs to another Headscale server" in errors))


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(service.os, "geteuid", return_value=0))
        self.enterContext(patch.object(service, "NativeAdmin")).return_value.endpoint = URL

    def request(self, action, files=None, endpoint=URL):
        return service.execute_request(json.dumps({"endpoint": endpoint, "action": action, "files": files}).encode())

    def test_each_action_answers_without_private_detail(self):
        with patch.object(service, "export_snapshot", return_value={"noise.key": b"key"}):
            self.assertEqual({"noise.key": b"key"}, backup.unpack(self.request("backup")["result"]["files"]))
            self.assertFalse(self.request("backup", endpoint="https://other.example.com")["ok"])
        with patch.object(service, "import_snapshot", side_effect=backup.RestoreRefused("name")):
            self.assertEqual({"restored": False, "reason": "name"}, self.request("restore", backup.pack({}))["result"])
        with patch.object(service, "import_snapshot", side_effect=RuntimeError("secret detail")):
            self.assertNotIn("secret", json.dumps(self.request("restore", {})))
        self.assertFalse(self.request("other")["ok"])

    def test_certified_machines_follow_the_network(self):
        requests = {"agent-1.mesh.example.com": b"request"}
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        adapter = service.NativeAdmin.return_value
        adapter.config = {"dns": {"base_domain": "mesh.example.com"}}
        with patch.object(service.issuer, "DIRECTORY", directory), patch.object(service, "run") as run, \
                patch.object(service.issuer, "register") as register, \
                patch.object(service.issuer, "saved_requests", return_value=requests), \
                patch.object(service, "export_snapshot", return_value={}):
            saved = self.request("backup")["result"]["certificates"]
            self.assertEqual({"registered": 1}, self.request("certificates", saved)["result"])
            register.assert_called_once_with("agent-1.mesh.example.com", "request")
            self.assertIn("basaltwater-headscale-certificates.service", run.call_args.args[0])
            other = backup.pack({"agent-1.other.example.com": b"request"})
            self.assertEqual({"registered": 0}, self.request("certificates", other)["result"])
            directory.rmdir()
            self.assertEqual({"registered": 0}, self.request("certificates", saved)["result"])
            directory.mkdir()
            register.assert_called_once()

    def test_compressed_content_is_bounded(self):
        with patch.object(backup, "MAX_FILE_BYTES", 10), self.assertRaises(ValueError):
            backup.unpack(backup.pack({"db.sqlite": b"0" * 11}))
        for value in ("not base64!", "AAAA", None):
            with self.subTest(value=value), self.assertRaises(Exception):
                backup.unpack({"db.sqlite": value})


if __name__ == "__main__":
    unittest.main()
