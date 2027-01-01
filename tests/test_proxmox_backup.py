"""Tests for lib/proxmox/backup.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from io import StringIO
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from lib.proxmox.hosts import ProxmoxHost
from lib.proxmox.backup import (
    BackupInfo,
    DEFAULT_BACKUP_TIMEOUT,
    ProxmoxBackupError,
    create_backup,
    list_backups,
)


def _host(**kw) -> ProxmoxHost:
    return ProxmoxHost(name="pve1", address="10.0.0.10", **kw)


def _ok(stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], 0, stdout, stderr)


def _fail(stderr: str = "error") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], 1, "", stderr)


_STORAGE_JSON = json.dumps([
    {"storage": "local", "content": "backup,iso", "active": 1, "type": "nfs"},
    {"storage": "local-lvm", "content": "images,rootdir", "active": 1},
])

_CONTENT_JSON = json.dumps([
    {
        "volid": "local:backup/vzdump-qemu-100-2024_01_01-00_00_00.vma.zst",
        "vmid": 100,
        "size": 1_073_741_824,
        "ctime": 1704067200,
        "format": "vma.zst",
        "notes": "",
    },
    {
        "volid": "local:backup/vzdump-qemu-200-2024_01_01-00_00_00.vma.zst",
        "vmid": 200,
        "size": 512_000_000,
        "ctime": 1704067300,
        "format": "vma.zst",
        "notes": "",
    },
])

_BACKUP_UPID = "UPID:pve1:00000001:00000002:67800000:vzdump:100:root@pam:"


def _task_status(**fields: str) -> subprocess.CompletedProcess:
    return _ok(json.dumps({"upid": _BACKUP_UPID, "status": "stopped", "exitstatus": "OK", **fields}))


class TestListBackups(unittest.TestCase):
    def test_shell_reports_backup_and_migration_errors_and_continues(self):
        from lib.proxmox.migrate import ProxmoxMigrateError
        from lib.proxmox.shell import ProxmoxShell

        for error_type in (ProxmoxBackupError, ProxmoxMigrateError):
            with self.subTest(error_type=error_type):
                inputs = iter(["backups 100", "help", "quit"])
                output = []
                shell = ProxmoxShell(
                    input_func=lambda _prompt: next(inputs), output_func=output.append
                )
                with patch.object(shell, "dispatch", side_effect=[error_type("lookup failed"), None]) as dispatch:
                    self.assertEqual(shell.run(), 0)
                self.assertEqual(dispatch.call_count, 2)
                self.assertIn("Error: lookup failed", output)

    @patch("lib.proxmox.backup._ssh_run")
    def test_returns_backups_for_vmid(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _ok(_STORAGE_JSON),
            _ok(_CONTENT_JSON),
        ]
        backups = list_backups(_host(), 100)
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].vmid, 100)
        self.assertEqual(backups[0].size, 1_073_741_824)

    @patch("lib.proxmox.backup._ssh_run")
    def test_returns_empty_when_no_backup_storage(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _ok("[]")
        backups = list_backups(_host(), 100)
        self.assertEqual(backups, [])

    @patch("lib.proxmox.backup._ssh_run")
    def test_reports_pvesh_failure(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _fail()
        with self.assertRaises(ProxmoxBackupError):
            list_backups(_host(), 100)

    @patch("lib.proxmox.backup._ssh_run")
    def test_failed_pool_listing_does_not_return_partial_inventory(self, mock_run):
        pools = json.dumps([
            {"storage": name, "content": "backup", "active": 1}
            for name in ("local", "nas")
        ])
        mock_run.side_effect = [_ok(pools), _ok(_CONTENT_JSON), _fail("NAS offline")]
        with self.assertRaisesRegex(ProxmoxBackupError, "NAS offline"):
            list_backups(_host(), 100)

    @patch("lib.proxmox.backup._ssh_run")
    def test_invalid_inventory_is_reported(self, mock_run):
        for payload in ("", "null", "{}", "[null]", '[{"vmid":"invalid"}]'):
            with self.subTest(payload=payload):
                mock_run.side_effect = [_ok(_STORAGE_JSON), _ok(payload)]
                with self.assertRaises(ProxmoxBackupError):
                    list_backups(_host(), 100)

    @patch("lib.proxmox.backup._ssh_run")
    def test_filters_other_vmids(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [_ok(_STORAGE_JSON), _ok(_CONTENT_JSON)]
        backups = list_backups(_host(), 999)
        self.assertEqual(backups, [])

    @patch("lib.proxmox.backup._ssh_run")
    def test_storage_states_are_validated_and_disabled_pools_skipped(self, mock_run):
        base = {"storage": "local", "content": "backup", "active": 1}
        for update in ({"active": "0"}, {"active": 2}, {"enabled": "false"}, {"enabled": None}):
            with self.subTest(update=update):
                mock_run.side_effect = [_ok(json.dumps([{**base, **update}]))]
                with self.assertRaisesRegex(ProxmoxBackupError, "Invalid backup storage"):
                    list_backups(_host(), 100)
        mock_run.side_effect = [_ok(json.dumps([base, base]))]
        with self.assertRaisesRegex(ProxmoxBackupError, "Invalid backup storage"):
            list_backups(_host(), 100)
        for update in ({"active": 0}, {"enabled": 0}, {"active": False}):
            with self.subTest(update=update):
                mock_run.side_effect = [_ok(json.dumps([{**base, **update}]))]
                self.assertEqual(list_backups(_host(), 100), [])
                self.assertIn("--enabled 1", mock_run.call_args.args[3])

    def test_backup_info_storage_property(self) -> None:
        b = BackupInfo(volid="local:backup/foo.vma.zst", vmid=100, size=0)
        self.assertEqual(b.storage, "local")
        self.assertEqual(b.filename, "backup/foo.vma.zst")


class TestCreateBackup(unittest.TestCase):
    def setUp(self) -> None:
        self.inspect = self.enterContext(patch("lib.proxmox.backup._ssh_run"))
        self.execute = self.enterContext(patch("lib.proxmox.backup.subprocess.run", side_effect=self.backup_command))
        # Do not touch SSH trust/control-path state in these offline tests.
        self.ssh = self.enterContext(patch(
            "lib.proxmox.backup._proxmox_ssh_command",
            side_effect=lambda address, user, opts, cmd: ["ssh", f"{user}@{address}", cmd],
        ))
        self.enterContext(patch("lib.proxmox.backup._ssh_opts", return_value=[]))
        self.archive = {
            "volid": "local:backup/vzdump-qemu-100-2026_10_23-00_00_00.vma.zst",
            "vmid": 100, "size": 4096, "ctime": 1792713600,
        }
        self.preflight = [
            _ok('[{"vmid":100}]'), _ok("[]"), _ok(_STORAGE_JSON), _ok(_CONTENT_JSON),
        ]
        self.inspect.side_effect = [*self.preflight, _ok(json.dumps([self.archive]))]

    def backup_command(self, argv, **_kwargs) -> subprocess.CompletedProcess:
        if f"/tasks/{_BACKUP_UPID}/status" in argv[-1]:
            return _task_status()
        return _ok(f"INFO: Backup finished\n{json.dumps(_BACKUP_UPID)}\n")

    def test_success_requires_new_archive_and_uses_default_bounded_wait(self) -> None:
        # Even an interactive terminal must receive a finite timeout.
        with patch("sys.stdin.isatty", return_value=True):
            create_backup(_host(), 100)
        create, status = self.execute.call_args_list
        self.assertEqual(create.kwargs["timeout"], DEFAULT_BACKUP_TIMEOUT)
        self.assertEqual(create.args[0][-1], 'pvesh create "/nodes/$(hostname -s)/vzdump" '
                         "--vmid 100 --storage local --mode snapshot --compress zstd --remove 0 --output-format json")
        self.assertEqual(status.kwargs["timeout"], 50)
        self.assertIn(f"/tasks/{_BACKUP_UPID}/status", status.args[0][-1])
        commands = [call.args[3] for call in self.inspect.call_args_list]
        self.assertIn("/qemu --output-format json", commands[0])
        self.assertIn("/lxc --output-format json", commands[1])
        self.assertEqual(commands[3], commands[4])

    def test_lxc_guest_is_supported(self) -> None:
        archive = {**self.archive, "volid": "local:backup/vzdump-lxc-100-2026_10_23-00_00_00.tar.zst"}
        self.inspect.side_effect = [_ok("[]"), _ok('[{"vmid":100}]'),
                                    *self.preflight[2:], _ok(json.dumps([archive]))]
        create_backup(_host(), 100)
        self.assertEqual(self.execute.call_count, 2)

    def test_new_archive_must_match_the_local_guest_type(self) -> None:
        for kind in ("lxc", "qemu"):
            with self.subTest(kind=kind):
                rows = self.preflight.copy()
                if kind == "lxc":
                    rows[:2] = rows[:2][::-1]
                other = "lxc" if kind == "qemu" else "qemu"
                archive = {**self.archive, "volid": f"local:backup/vzdump-{other}-100-new"}
                self.inspect.side_effect = [*rows, _ok(json.dumps([archive]))]
                with self.assertRaisesRegex(ProxmoxBackupError, "no new nonempty backup archive"):
                    create_backup(_host(), 100)

    def _directory_checks(self, *, flags="rw", smart=None, config=None):
        return [
            *self.preflight[:2],
            _ok('[{"storage":"local","content":"backup","active":1,"type":"dir"},'
                '{"storage":"other","content":"backup","active":1,"type":"pbs"}]'),
            smart or _ok('{"PRIORITY":"3","MESSAGE":"Device: /dev/sdb, 3 Offline uncorrectable sectors"}'),
            _ok(json.dumps(config or {"type": "dir", "path": "/mnt/archive"})),
            _ok(json.dumps({"filesystems": [{"source": "/dev/sdb2", "options": flags}]})),
        ]

    def test_automatic_selection_stops_on_affected_parent_without_fallback(self) -> None:
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                self.inspect.side_effect = [*self._directory_checks(), _ok("/dev/sdb2\n/dev/sdb\n")]
                with self.assertRaisesRegex(ProxmoxBackupError, "local uses /dev/sdb.*--storage"):
                    create_backup(_host(), 100, dry_run=dry_run)
        self.assertFalse(any("/content" in c.args[3] for c in self.inspect.call_args_list))
        self.execute.assert_not_called()

    def test_explicit_selection_warns_but_unrelated_media_do_not(self) -> None:
        for storage, parent in (("local", "/dev/sdb"), (None, "/dev/sda")):
            with self.subTest(storage=storage), patch("sys.stderr", new_callable=StringIO) as errors:
                self.inspect.side_effect = [
                    *self._directory_checks(), _ok(f"/dev/sdb2\n{parent}\n"), _ok("[]"), _ok(),
                ]
                create_backup(_host(), 100, storage=storage, dry_run=True)
                self.assertEqual("media errors" in errors.getvalue(), storage is not None)
                self.assertTrue(self.inspect.call_args.kwargs["dry_run"])
        self.execute.assert_not_called()

    def test_read_only_and_unknown_mounts_block_even_explicit_writes(self) -> None:
        for flags in ("ro,noatime", "rw,emergency_ro", ""):
            with self.subTest(flags=flags):
                self.inspect.side_effect = self._directory_checks(flags=flags, smart=_fail())
                with self.assertRaisesRegex(ProxmoxBackupError, "read-only|mount options"):
                    create_backup(_host(), 100, storage="local")
        self.execute.assert_not_called()

    def test_quoted_custom_backup_subdirectory_and_unavailable_smartd(self) -> None:
        config = {"type": "dir", "path": "/mnt/back ups", "content-dirs": "iso=images,backup=copies"}
        self.inspect.side_effect = [
            *self._directory_checks(config=config, smart=_fail()), _ok("[]"), _ok(),
        ]
        create_backup(_host(), 100, dry_run=True)
        self.assertIn("target='/mnt/back ups/copies'", self.inspect.call_args_list[5].args[3])
        self.execute.assert_not_called()

    def test_incomplete_directory_preflight_never_submits(self) -> None:
        checks = self._directory_checks()
        for results in (
            [*checks[:2], _ok('[{"storage":"local","content":"backup","active":1}]')],
            [*checks[:4], _ok('{"type":"pbs"}')],
            [*checks[:4], _ok('{"type":"dir","path":"relative"}')],
            [*checks[:4], _ok('{"type":"dir","path":"/mnt/data","content-dirs":"backup=../other"}')],
            [*checks[:5], _ok('{"filesystems":[]}')],
            [*checks[:5], _fail("mount unavailable")],
            [*checks, _fail("lsblk unavailable")],
        ):
            with self.subTest(results=results):
                self.inspect.side_effect = results
                with self.assertRaises(ProxmoxBackupError):
                    create_backup(_host(), 100)
        self.execute.assert_not_called()

    def test_missing_or_other_node_guest_never_starts_backup(self) -> None:
        for guests in ("[]", '[{"vmid":200}]'):
            with self.subTest(guests=guests):
                self.inspect.side_effect = [_ok(guests), _ok("[]")]
                with self.assertRaisesRegex(ProxmoxBackupError, "owning host"):
                    create_backup(_host(), 100)
                self.execute.assert_not_called()

    def test_invalid_or_failed_guest_inventory_never_starts_backup(self) -> None:
        for result in (_ok("null"), _ok('[{}]'), _ok('[{"vmid":0}]'), _fail("permission denied")):
            with self.subTest(result=result):
                self.inspect.side_effect = [result]
                with self.assertRaises(ProxmoxBackupError):
                    create_backup(_host(), 100)
                self.execute.assert_not_called()

    def test_zero_exit_without_new_nonempty_guest_archive_is_failure(self) -> None:
        other_guest = {**self.archive, "vmid": 200}
        empty_archive = {**self.archive, "size": 0}
        for contents in ("[]", _CONTENT_JSON, json.dumps([other_guest]), json.dumps([empty_archive])):
            with self.subTest(contents=contents):
                self.inspect.side_effect = [*self.preflight, _ok(contents)]
                with self.assertRaisesRegex(ProxmoxBackupError, "no new nonempty backup archive"):
                    create_backup(_host(), 100)
        self.assertEqual(self.execute.call_count, 8)

    def test_skipped_or_mismatched_task_cannot_claim_a_concurrent_archive(self) -> None:
        for response in ("OK", _BACKUP_UPID.replace(":100:", ":101:"), _BACKUP_UPID.replace(":vzdump:", ":start:")):
            with self.subTest(response=response):
                self.inspect.reset_mock(side_effect=False)
                self.inspect.side_effect = [*self.preflight, _ok(json.dumps([self.archive]))]
                self.execute.reset_mock()
                self.execute.side_effect = [_ok(json.dumps(response))]
                with self.assertRaisesRegex(ProxmoxBackupError, "no valid native task ID"):
                    create_backup(_host(), 100)
                self.execute.assert_called_once()
                self.assertEqual(self.inspect.call_count, 4)

    def test_failed_running_or_mismatched_task_cannot_verify_success(self) -> None:
        for outcome, message in (
            (_task_status(exitstatus="lock failed"), "vzdump 100 failed.*lock failed"),
            (_task_status(status="running"), "no final outcome"),
            (_task_status(upid="other"), "mismatched task"),
            (subprocess.TimeoutExpired(["ssh"], 50), "Could not verify.*before retrying"),
        ):
            with self.subTest(message=message):
                self.inspect.reset_mock()
                self.inspect.side_effect = self.preflight
                self.execute.reset_mock()
                self.execute.side_effect = [_ok(json.dumps(_BACKUP_UPID)), outcome]
                with self.assertRaisesRegex(ProxmoxBackupError, message):
                    create_backup(_host(), 100)
                self.assertEqual(self.execute.call_count, 2)
                self.assertEqual(self.inspect.call_count, 4)

    def test_task_warnings_are_reported_after_archive_verification(self) -> None:
        self.execute.side_effect = [_ok(json.dumps(_BACKUP_UPID)), _task_status(exitstatus="WARNINGS: 1")]
        with patch("sys.stderr", new_callable=StringIO) as stderr:
            create_backup(_host(), 100)
        self.assertIn("WARNINGS: 1", stderr.getvalue())

    def test_failed_or_invalid_completion_inventory_is_not_success(self) -> None:
        foreign_storage = {**self.archive, "volid": "other:backup/new.vma.zst"}
        invalid_vmid = {**self.archive, "vmid": 100.5}
        for result in (_fail("storage offline"), _ok("{}"), _ok(json.dumps([foreign_storage])),
                       _ok(json.dumps([invalid_vmid]))):
            with self.subTest(result=result):
                self.inspect.side_effect = [*self.preflight, result]
                with self.assertRaisesRegex(ProxmoxBackupError, "Could not verify.*before retrying"):
                    create_backup(_host(), 100)

    def test_malformed_archive_measurements_and_duplicates_cannot_verify_success(self) -> None:
        for field, value in (("size", True), ("size", 1.5), ("size", "4096"),
                             ("size", -1), ("ctime", False), ("ctime", 1.5), ("ctime", -1)):
            with self.subTest(field=field, value=value):
                archive = {**self.archive, field: value}
                self.inspect.side_effect = [*self.preflight, _ok(json.dumps([archive]))]
                with self.assertRaisesRegex(ProxmoxBackupError, "Could not verify.*before retrying"):
                    create_backup(_host(), 100)
        self.inspect.side_effect = [*self.preflight, _ok(json.dumps([self.archive, self.archive]))]
        with self.assertRaisesRegex(ProxmoxBackupError, "Could not verify.*before retrying"):
            create_backup(_host(), 100)

    def test_failed_initial_archive_inventory_blocks_mutation(self) -> None:
        for result in (_fail("storage offline"), _ok("{}")):
            with self.subTest(result=result):
                self.inspect.side_effect = [*self.preflight[:3], result]
                with self.assertRaises(ProxmoxBackupError):
                    create_backup(_host(), 100)
                self.execute.assert_not_called()

    def test_completion_inventory_timeout_is_unverified(self) -> None:
        self.inspect.side_effect = [*self.preflight, subprocess.TimeoutExpired(["ssh"], 120)]
        with self.assertRaisesRegex(ProxmoxBackupError, "Could not verify.*inspection timed out.*before retrying"):
            create_backup(_host(), 100)
        self.assertEqual(self.execute.call_count, 2)

    def test_explicit_pool_and_valid_options(self) -> None:
        pool = _ok('[{"storage":"nas","content":"backup","active":1,"type":"nfs"}]')
        archive = {**self.archive, "volid": "nas:backup/vzdump-qemu-100-2026_10_23-00_00_00.vma.zst"}
        for mode, compress, timeout in (("snapshot", "zstd", 1), ("suspend", "gzip", 14400),
                                        ("stop", "lzo", 604800), ("snapshot", "0", 86400)):
            with self.subTest(mode=mode, compress=compress, timeout=timeout):
                self.inspect.side_effect = [*self.preflight[:2], pool, _ok("[]"), _ok(json.dumps([archive]))]
                create_backup(_host(), 100, storage="nas", mode=mode, compress=compress, timeout=timeout)
                create = self.execute.call_args_list[-2]
                self.assertIn(f"--storage nas --mode {mode} --compress {compress}", create.args[0][-1])
                self.assertEqual(create.kwargs["timeout"], timeout)

    def test_no_backup_storage_or_unavailable_explicit_pool(self) -> None:
        for pool, storage in ((_ok("[]"), None), (_ok(_STORAGE_JSON), "missing")):
            with self.subTest(storage=storage):
                self.inspect.side_effect = [*self.preflight[:2], pool]
                with self.assertRaises(ProxmoxBackupError):
                    create_backup(_host(), 100, storage=storage)
                self.execute.assert_not_called()

    def test_command_failure_is_reported_without_replay(self) -> None:
        self.execute.side_effect = [_fail("lock failed")]
        with self.assertRaisesRegex(ProxmoxBackupError, "vzdump 100 failed.*lock failed"):
            create_backup(_host(), 100)
        self.execute.assert_called_once()
        self.assertEqual(self.inspect.call_count, 4)

    def test_timeout_reports_uncertainty_without_replay_or_cleanup(self) -> None:
        self.execute.side_effect = subprocess.TimeoutExpired(["ssh"], 14400)
        with patch("sys.stdin.isatty", return_value=False):
            with self.assertRaisesRegex(ProxmoxBackupError, "timed out after 14400s.*remote completion is uncertain"):
                create_backup(_host(), 100, timeout=14400)
        self.execute.assert_called_once()
        self.assertEqual(self.execute.call_args.kwargs["timeout"], 14400)
        self.assertEqual(self.inspect.call_count, 4)

    def test_inspection_timeout_is_a_domain_error(self) -> None:
        self.inspect.side_effect = subprocess.TimeoutExpired(["ssh"], 120)
        with self.assertRaisesRegex(ProxmoxBackupError, "inspection timed out"):
            create_backup(_host(), 100)
        self.execute.assert_not_called()

    def test_invalid_options_fail_before_inspection(self) -> None:
        for options in ({"mode": "live"}, {"compress": "bzip2"}, {"storage": "bad/pool"},
                        {"storage": ""}, {"timeout": 0}, {"timeout": -1},
                        {"timeout": 604801}, {"timeout": "nan"}, {"timeout": 1.5}):
            with self.subTest(options=options):
                with self.assertRaises(ValueError):
                    create_backup(_host(), 100, **options)
        for vmid in (0, -1, "bad"):
            with self.subTest(vmid=vmid):
                with self.assertRaises(ValueError):
                    create_backup(_host(), vmid)
        self.inspect.assert_not_called()
        self.execute.assert_not_called()

    def test_dry_run_only_reads_preflight_and_prints_command(self) -> None:
        self.inspect.side_effect = [*self.preflight, _ok()]
        create_backup(_host(), 100, dry_run=True)
        self.execute.assert_not_called()
        self.ssh.assert_not_called()
        self.assertEqual(self.inspect.call_count, 5)
        self.assertTrue(self.inspect.call_args.kwargs["dry_run"])
        self.assertTrue(self.inspect.call_args.args[3].startswith('pvesh create "/nodes/$(hostname -s)/vzdump" --vmid 100 '))


if __name__ == "__main__":
    unittest.main()
