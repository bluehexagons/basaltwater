"""Panel management uses the installer's durable state and convenience alias."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lib import machine_state
from lib.privilege_policy import protected_path


class InstalledStateTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = root / "persistent"
        self.state.mkdir(mode=0o700)
        self.alias = root / "runtime-state"
        self.alias.symlink_to(self.state, target_is_directory=True)
        self.setup = self.state / "setup.json"
        self.saved = {"username": "operator", "system_type": "server_lite",
                      "enable_samba": True, "samba_shares": None}
        self.setup.write_text(json.dumps(self.saved))
        self.setup.chmod(0o600)
        (self.state / "setup-operation.json.lock").touch(mode=0o600)
        for name, value in (
            ("STATE_DIR", str(self.alias)), ("SETUP_CONFIG_FILE", str(self.alias / "setup.json")),
            ("PERSISTENT_STATE_DIR", str(self.state)), ("PERSISTENT_SETUP_CONFIG_FILE", str(self.setup)),
        ):
            self.enterContext(patch.object(machine_state, name, value))
        # Model root-owned protected ancestors without changing host ownership.
        original = Path.lstat
        def metadata(path, *args, **kwargs):
            values = list(original(path, *args, **kwargs))
            values[4] = 0
            if stat.S_ISDIR(values[0]):
                values[0] &= ~0o022
            return os.stat_result(values)
        self.enterContext(patch.object(Path, "lstat", metadata))

    def module(self, name):
        source = Path(__file__).resolve().parents[1] / (name.replace(".", "/") + ".py")
        spec = importlib.util.spec_from_file_location("installed_test_" + name.replace(".", "_"), source)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_share_and_routine_exports_use_durable_state_and_share_setup_guard(self):
        with self.assertRaises(ValueError):
            protected_path(str(self.alias), directory=True)
        share = self.module("smb.share_management")
        routine = self.module("sync.routine_management")
        for module in (share, routine):
            self.enterContext(patch.object(module, "load_setup_config", return_value=self.saved))
        with patch.object(share, "_revision", return_value="a" * 64):
            self.assertTrue(share.collect_share_snapshot(self.saved)["available"])
        with patch.object(routine, "CONTROLS_FILE", str(self.state / "absent-controls")), \
             patch.object(routine, "_history", return_value={"available": True, "routines": {}}):
            self.assertTrue(routine.collect_routine_snapshot(self.saved)["available"])
            from lib.operation_state import OperationStateStore
            with OperationStateStore(str(self.state / "setup-operation.json")).ownership() as owner:
                owner.begin("target_setup", "server_lite", "applying")
            self.assertFalse(routine.collect_routine_snapshot(self.saved)["available"])
            self.assertFalse(share.collect_share_snapshot(self.saved)["available"])

    def test_account_execution_and_lifecycle_revision_accept_installed_layout(self):
        account = self.module("smb.account_management")
        row = {"username": "alice", "manageable": True, "uid": 1001,
               "revision": "a" * 64, "disabled": False}
        with patch.object(account.os, "geteuid", return_value=0), \
             patch.object(account, "load_setup_config", return_value=self.saved), \
             patch.object(account, "_accounts", return_value=[row]), \
             patch.object(account, "_reset_password") as reset:
            account.change_account({"action": "reset-password", "username": "alice",
                                    "revision": "a" * 64, "job_id": "b" * 32})
            reset.assert_called_once()
        lifecycle = self.module("smb.account_lifecycle")
        with patch.object(lifecycle, "password_binding", return_value="a" * 64):
            first = lifecycle._creation_revision()
            self.setup.write_text(json.dumps({**self.saved, "friendly_name": "changed"}))
            self.assertNotEqual(first, lifecycle._creation_revision())

    def test_job_status_and_refresh_use_durable_state_with_alias_present(self):
        for name in ("smb.share_job", "common.service_tools.data_job"):
            module = self.module(name)
            with self.subTest(name=name), patch.object(module, "_record", return_value={}), \
                 patch.object(module.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="inactive\n")), \
                 patch.object(module, "can_manage_system_services", return_value=True):
                self.assertEqual(module.job_status(), {"available": True, "unit_state": "inactive",
                                                      "latest": {}, "blocked": False})
        refresh = self.module("lib.refresh")
        first = refresh.saved_setup_revision()
        self.setup.write_text(json.dumps({**self.saved, "friendly_name": "changed"}))
        self.assertNotEqual(first, refresh.saved_setup_revision())

    def test_recovery_owns_durable_setup_with_runtime_alias_present(self):
        from lib.operation_state import OperationStateStore

        recovery = self.module("common.service_tools.data_job")
        with recovery._setup_owner():
            with self.assertRaisesRegex(ValueError, "owned"):
                with OperationStateStore(str(self.state / "setup-operation.json")).ownership():
                    self.fail("Recovery must exclude concurrent setup through the durable path")

    def test_observation_works_without_write_opens_and_excludes_mutation(self):
        from lib import operation_state
        marker = str(self.state / "setup-operation.json")
        original = os.open
        def read_only(path, flags, *args, **kwargs):
            self.assertFalse(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT))
            return original(path, flags, *args, **kwargs)
        observer = operation_state.OperationStateStore(marker)
        with patch.object(operation_state.os, "open", side_effect=read_only):
            with observer.observation():
                self.assertIsNone(observer.load())
                with operation_state.OperationStateStore(marker).observation():
                    pass
                with patch.object(operation_state.os, "open", original):
                    with self.assertRaisesRegex(ValueError, "owned"):
                        operation_state.OperationStateStore(marker).acquire()
        with operation_state.OperationStateStore(marker).ownership():
            with self.assertRaisesRegex(ValueError, "owned"):
                with observer.observation():
                    pass
        os.unlink(marker + ".lock")
        with self.assertRaises(FileNotFoundError):
            with observer.observation():
                pass
        self.assertFalse(Path(marker + ".lock").exists())

    def test_samba_inspection_copies_are_private_bounded_and_removed(self):
        from smb import account_management as account
        private = self.state / "samba"
        private.mkdir(mode=0o700)
        for name in ("passdb.tdb", "secrets.tdb"):
            (private / name).write_bytes(b"PRIVATE-DATABASE")
            (private / name).chmod(0o600)
        with account._inspection_database(str(private)) as temporary:
            copy = Path(temporary)
            self.assertEqual(copy.stat().st_mode & 0o777, 0o700)
            for name in ("passdb.tdb", "secrets.tdb"):
                self.assertEqual((copy / name).stat().st_mode & 0o777, 0o600)
                self.assertEqual((copy / name).read_bytes(), (private / name).read_bytes())
                (copy / name).write_bytes(b"DISPOSABLE-WRITE")
        self.assertFalse(copy.exists())
        self.assertEqual((private / "passdb.tdb").read_bytes(), b"PRIVATE-DATABASE")
        with patch.object(account, "MAX_DATABASE_BYTES", 8), self.assertRaisesRegex(ValueError, "limit"):
            with account._inspection_database(str(private)):
                self.fail("Oversized databases must not reach Samba")
        with self.assertRaisesRegex(RuntimeError, "tool failed"):
            with account._inspection_database(str(private)) as temporary:
                failed_copy = Path(temporary)
                raise RuntimeError("tool failed")
        self.assertFalse(failed_copy.exists())
        with patch.object(account, "protected_file_stamp", side_effect=[(1,), (1,), (2,), (1,)]):
            with self.assertRaisesRegex(ValueError, "changed"):
                with account._inspection_database(str(private)):
                    self.fail("Changed databases must not reach Samba")
