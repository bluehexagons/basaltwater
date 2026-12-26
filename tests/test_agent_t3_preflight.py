"""Keep Debian T3 service reconciliation behind the candidate's database check."""

from __future__ import annotations

from contextlib import closing, nullcontext
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from common import t3code_steps as t3


class T3InstallPreflightTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="t3 setup ")))
        self.database = self.home / ".t3/userdata/statev2.sqlite"
        self.database.parent.mkdir(parents=True)
        relocated = self.home / "relocated.sqlite"
        with closing(sqlite3.connect(relocated)) as connection:
            connection.execute("CREATE TABLE history (id INTEGER)")
        self.database.symlink_to(relocated)
        self.binary = str(self.home / ".t3/runtime/versions/0.1.15/t3")
        completed = subprocess.CompletedProcess([], 0, "", "")
        self.missing_packages = self.enterContext(patch.object(t3, "missing_packages", return_value=[]))
        self.enterContext(patch.object(t3, "_ensure_user_manager"))
        self.enterContext(patch.object(t3, "_node_bin_directory", return_value="/tools/node/bin"))
        self.enterContext(patch.object(t3, "_active_t3_binary", side_effect=[None, self.binary]))
        self.enterContext(patch.object(
            t3, "_temporary_t3_loginctl_shim", return_value=nullcontext("/tools/shim"),
        ))
        self.enterContext(patch.object(t3, "_t3_native_runtime_healthy", return_value=True))
        self.enterContext(patch.object(t3, "_wait_for_t3_service"))
        self.enterContext(patch.object(t3, "LEGACY_T3_SERVICE_FILE", str(self.home / "legacy.service")))
        self.npm_shim = self.enterContext(patch.object(
            t3, "_install_t3_npm_shim", return_value=("/tools/npm", False),
        ))
        self.drop_in = self.enterContext(patch.object(
            t3, "_configure_t3_service_drop_in", return_value=False,
        ))
        self.systemctl = self.enterContext(patch.object(t3, "_user_systemctl", return_value=completed))
        self.user_run = self.enterContext(patch.object(t3, "_run_as_login_user", return_value=completed))

    def install(self):
        return t3._install_locked_t3_service(
            str(self.home), "fixture", os.getuid(), os.getgid(), str(self.home), "127.0.0.1",
            3773, str(self.home / "reconcile.json"), refresh=True,
        )

    def test_install_stops_if_apt_succeeds_but_a_dependency_is_still_missing(self):
        self.missing_packages.side_effect = [["dbus-user-session", "build-essential"], ["build-essential"]]
        with (
            patch.dict(os.environ),
            patch.object(t3, "run", return_value=subprocess.CompletedProcess([], 0)) as run,
            self.assertRaisesRegex(RuntimeError, "Could not install build-essential"),
        ):
            self.install()
        run.assert_called_once_with(
            ["apt-get", "install", "-y", "-qq", "dbus-user-session", "build-essential"], check=False,
        )
        self.assertEqual(self.missing_packages.call_count, 2)
        self.user_run.assert_not_called()
        self.systemctl.assert_not_called()

    def test_reinstall_checks_the_symlink_and_installs_the_verified_stable_release(self):
        legacy = self.database.with_name("state.sqlite")
        legacy.write_bytes(b"retained V1 data")
        snapshot = self.database.read_bytes()
        ready = subprocess.CompletedProcess([], 0, json.dumps({
            "status": "ready", "version": "0.1.15", "launcherProtocol": 4,
        }), "")
        self.user_run.side_effect = [ready, self.user_run.return_value]
        self.assertEqual(self.install(), self.binary)

        preflight, install = [
            shlex.split(call.args[2].rsplit(" && ", 1)[1])
            for call in self.user_run.call_args_list
        ]
        self.assertEqual(preflight[:4], ["npx", "--yes", "--package=t3@latest", "-c"])
        self.assertEqual(shlex.split(preflight[4])[-5:], [
            "__service-preflight", "--database-path", str(self.database), "--launcher-protocol", "4",
        ])
        self.assertEqual(install[:4], ["npx", "--yes", "--package=t3@0.1.15", "-c"])
        self.assertEqual(shlex.split(install[4])[-5:], [
            "t3", "service", "install", "--base-dir", str(self.home / ".t3"),
        ])
        self.assertEqual(self.database.read_bytes(), snapshot)
        self.assertEqual(legacy.read_bytes(), b"retained V1 data")

    def test_preflight_refusal_preserves_the_service_configuration(self):
        self.user_run.return_value.stdout = json.dumps({
            "status": "blocked", "version": "0.1.15", "reason": "private migration detail",
        })
        with self.assertRaisesRegex(
            RuntimeError, r"^T3 Code 0\.1\.15 preflight refused the existing V2 database\..*v2\.0\.0-rc\.7",
        ):
            self.install()
        self.user_run.assert_called_once()
        self.npm_shim.assert_not_called()
        self.drop_in.assert_not_called()
        self.systemctl.assert_not_called()

    def test_unreviewed_launcher_protocol_blocks_install(self):
        self.user_run.return_value.stdout = json.dumps({
            "status": "ready", "version": "0.2.0", "launcherProtocol": 5,
        })
        with self.assertRaisesRegex(RuntimeError, "Could not verify T3 Code compatibility"):
            self.install()
        self.user_run.assert_called_once()
        self.drop_in.assert_not_called()
        self.systemctl.assert_not_called()

    def test_unreadable_symlink_target_blocks_install(self):
        self.database.resolve().unlink()
        with self.assertRaisesRegex(RuntimeError, "T3 data layout could not be inspected"):
            self.install()
        self.missing_packages.assert_not_called()
        self.user_run.assert_not_called()
        self.drop_in.assert_not_called()
        self.systemctl.assert_not_called()
