"""Tests for read-only Proxmox maintenance preflight reporting."""

from __future__ import annotations

import json
from itertools import product
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from lib.proxmox.hosts import ProxmoxHost
from lib.proxmox.maintenance import (
    ProxmoxMaintenanceReport,
    collect_maintenance_report,
    collect_local_maintenance_report,
    format_maintenance_report,
)


def _result(
    stdout: str = "",
    returncode: int = 0,
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


def _active_services() -> str:
    return "active\nactive\nactive\nactive\nactive\n"


def _storage_status(name: str = "local", *, enabled: int = 1, active: int = 1) -> str:
    return json.dumps([{"storage": name, "enabled": enabled, "active": active}])


def _filesystem_capacity(root: str = "5000000 100000 50000", boot: str | None = None) -> str:
    return f"Avail Inodes IFree\n{root}\n{boot or root}\n"


def _healthy_host_diagnostics() -> list[subprocess.CompletedProcess[str]]:
    return [
        _result('{"PRIORITY":"6"}\n'),
        _result("/dev/vda1 / rw,relatime,errors=remount-ro\n"),
        _result('{"MESSAGE":"Linux version 6.17.0"}\n'),
        _result(
            json.dumps(
                {
                    "memory": {"used": 4 * 1024 ** 3, "total": 8 * 1024 ** 3},
                    "swap": {"used": 0, "total": 8 * 1024 ** 3},
                }
            )
        ),
        _result(f"/dev/dm-0 partition {8 * 1024 ** 3} 0\n"),
        _result("10\n"),
        _result("-1 boot-old\n 0 boot-current\n"),
        _result("Linux version 6.17.0\n"),
    ]


class TestCollectMaintenanceReport(unittest.TestCase):
    def setUp(self) -> None:
        self.host = ProxmoxHost(name="pve1", address="10.0.0.10")

    @patch("lib.proxmox.maintenance._run")
    @patch("lib.proxmox.maintenance.run", side_effect=TimeoutError("local command timed out"))
    def test_local_probe_uses_no_ssh_and_fails_closed(self, local, remote) -> None:
        report = collect_local_maintenance_report()
        self.assertFalse(report.healthy)
        self.assertIn("local command timed out", report.errors[0])
        remote.assert_not_called()
        self.assertEqual(local.call_args.args[0], "hostname -s")

    @patch("lib.proxmox.maintenance._run")
    def test_collects_healthy_standalone_node(self, mock_run) -> None:
        mock_run.side_effect = [
            _result("pve1\n"),
            _result(_active_services()),
            _result(returncode=1),
            _result("[]\n"),
            _result("[]"),
            _result("[]"),
            _result(_storage_status()),
            _result(_filesystem_capacity()),
            _result(returncode=1),
        ] + _healthy_host_diagnostics()

        report = collect_maintenance_report(self.host)

        self.assertTrue(report.healthy)
        self.assertTrue(report.reboot_safe)
        self.assertFalse(report.clustered)
        self.assertEqual(report.storage_states, {"local": "active"})
        self.assertEqual(report.to_dict()["smartd_warning_count"], 0)
        self.assertEqual(report.to_dict()["kernel_storage_warning_count"], 0)
        self.assertIn("0 warning/error records", format_maintenance_report(report))
        self.assertEqual(report.warnings, [])
        self.assertFalse(report.reboot_required)
        self.assertEqual(report.boot_free_bytes, 5000000 * 1024)
        self.assertEqual(report.root_free_inodes, 50000)
        self.assertIn(
            "pvesh get /nodes/$(hostname -s)/storage --output-format json",
            [call.args[1] for call in mock_run.call_args_list],
        )

    @patch("lib.proxmox.maintenance.ssh_batch_mode", return_value=False)
    @patch("lib.proxmox.maintenance.subprocess.run")
    @patch("lib.proxmox.maintenance.build_ssh_command", return_value=["ssh"])
    def test_run_uses_saved_key_and_allows_interactive_auth(
        self, mock_build, mock_run, _mock_batch_mode
    ) -> None:
        host = ProxmoxHost(
            name="pve1", address="10.0.0.10", user="root", ssh_key="/tmp/key"
        )
        mock_run.return_value = _result("pve1\n")

        from lib.proxmox.maintenance import _run

        _run(host, "hostname -s")

        mock_build.assert_called_once()
        kwargs = mock_build.call_args.kwargs
        self.assertEqual(
            mock_build.call_args.args[:3], ("10.0.0.10", "root", "/tmp/key")
        )
        self.assertFalse(kwargs["batch_mode"])
        self.assertTrue(kwargs["control_path"].endswith(".sock"))

    @patch("lib.proxmox.maintenance._run")
    def test_reports_cluster_quorum_and_running_guests(self, mock_run) -> None:
        mock_run.side_effect = [
            _result("pve1\n"),
            _result(_active_services()),
            _result(),
            _result("Cluster information\nQuorate: Yes\n"),
            _result("[]\n"),
            _result('[{"vmid": 100, "name": "web", "status": "running"}]'),
            _result('[{"vmid": 200, "name": "db", "status": "stopped"}]'),
            _result(_storage_status()),
            _result(_filesystem_capacity()),
            _result(),
        ] + _healthy_host_diagnostics()

        report = collect_maintenance_report(self.host)

        self.assertTrue(report.healthy)
        self.assertTrue(report.clustered)
        self.assertTrue(report.quorate)
        self.assertFalse(report.reboot_safe)
        self.assertEqual([guest.vmid for guest in report.running_guests], [100])
        self.assertTrue(report.reboot_required)

    @patch("lib.proxmox.maintenance._run")
    def test_fails_for_active_tasks_locks_storage_and_low_space(self, mock_run) -> None:
        tasks = json.dumps([{"type": "vzdump", "id": "100", "user": "root@pam"}])
        mock_run.side_effect = [
            _result("pve1\n"),
            _result("active\nactive\nfailed\nactive\nactive\n", returncode=3),
            _result(returncode=1),
            _result(tasks),
            _result('[{"vmid": 100, "name": "web", "status": "running", "lock": "backup"}]'),
            _result("[]"),
            _result(_storage_status("backup", active=0)),
            _result(_filesystem_capacity("1000 100000 50000")),
            _result(returncode=1),
        ] + _healthy_host_diagnostics()

        report = collect_maintenance_report(self.host)

        self.assertFalse(report.healthy)
        self.assertFalse(report.reboot_safe)
        self.assertIn("vzdump:100 (root@pam)", report.active_tasks)
        self.assertTrue(any("pveproxy" in error for error in report.errors))
        self.assertTrue(any("locked guest" in error for error in report.errors))
        self.assertTrue(any("Storage backup" in error for error in report.errors))
        self.assertTrue(any("less than 4 GiB" in error for error in report.errors))

    @patch("lib.proxmox.maintenance._run")
    def test_reports_smartd_warnings_when_storage_is_active(self, command) -> None:
        results = self._inventory_results("[]")
        messages = [
            ("2", "Device: /dev/sdb [SAT], 12 Currently unreadable (pending) sectors"),
            ("2", "Device: /dev/sdb [SAT], 12 Currently unreadable (pending) sectors"),
            ("2", "Device: /dev/sdb [SAT], 1 Currently unreadable (pending) sector"),
            ("4", "Device: /dev/sdb [SAT], 7 Offline uncorrectable sectors"),
            ("4", "Device: /dev/sdc, 1 Offline uncorrectable sector"),
            ("4", ["invalid message"]),
            ("4", "Device: /dev/sdb\x1b, 3 Offline uncorrectable sectors"),
            ("6", "Device: /dev/sdb [SAT], 99 Offline uncorrectable sectors"),
        ]
        results[9] = _result("\n".join(
            json.dumps({"PRIORITY": priority, "MESSAGE": message}) for priority, message in messages
        ))
        command.side_effect = results
        report = collect_maintenance_report(self.host)

        self.assertTrue(report.reboot_safe)
        self.assertEqual(report.storage_states, {"local": "active"})
        self.assertEqual(report.to_dict()["smartd_warning_count"], 7)
        output = format_maintenance_report(report)
        self.assertIn("7 warning/error records", output)
        expected = [
            "/dev/sdb reported up to 12 currently unreadable (pending) sectors",
            "/dev/sdb reported up to 7 offline uncorrectable sectors",
            "/dev/sdc reported up to 1 offline uncorrectable sector",
        ]
        self.assertEqual(len(report.warnings), 1 + len(expected))
        for finding in expected:
            self.assertIn(finding, output)
            self.assertTrue(any(finding in item for item in report.to_dict()["warnings"]))
        self.assertEqual(
            [call.args[1] for call in command.call_args_list if "--identifier=smartd" in call.args[1]],
            ["timeout 5s journalctl --no-pager --quiet --unit=smartmontools.service "
             "--identifier=smartd --since='24 hours ago' --lines=100 "
             "--output=json --output-fields=PRIORITY,MESSAGE"],
        )

    @patch("lib.proxmox.maintenance._run")
    def test_unavailable_smartd_journal_is_advisory(self, command) -> None:
        for result in (
            _result(), _result('{"PRIORITY":"6"}\ninvalid'), _result('{"PRIORITY":null}'),
            _result('{"PRIORITY":["2","6"]}'), _result('{"PRIORITY":"9"}'),
            _result('{"PRIORITY":"2"}\n' * 101), _result(returncode=1),
            OSError("journal unavailable"), subprocess.TimeoutExpired("journalctl", 5),
        ):
            with self.subTest(result=result):
                results = self._inventory_results("[]")
                command.side_effect = [*results[:9], result, *results[10:]]
                report = collect_maintenance_report(self.host)

                self.assertTrue(report.reboot_safe)
                self.assertTrue(report.previous_boot_available)
                self.assertIsNone(report.to_dict()["smartd_warning_count"])
                self.assertIn("smartd journal: unavailable", format_maintenance_report(report))

    @patch("lib.proxmox.maintenance._run")
    def test_current_storage_faults_warn_even_without_previous_boot_or_smartd(self, command) -> None:
        messages = (
            "sd 0:0:0:0: [sdb] tag#1 uas_eh_abort_handler 0 uas-tag 2",
            "sd 0:0:0:0: [sdb] uas_eh_device_reset_handler start",
            "Buffer I/O error on dev sdb1, logical block 10",
            "EXT4-fs error (device sdb1): private filename",
            "Aborting journal on device sdb1-8.",
            "EXT4-fs (sdb1): Remounting filesystem read-only",
            "usbcore: registered new interface driver uas",
            "EXT4-fs (sda1): mounted filesystem with ordered data mode",
        )
        results = self._inventory_results("[]")
        results[9] = _result(returncode=1)
        results[11] = _result("\n".join(json.dumps({"MESSAGE": m}) for m in messages))
        results[-2:] = [_result("0 boot-current\n")]
        command.side_effect = results
        report = collect_maintenance_report(self.host)

        self.assertTrue(report.reboot_safe)
        self.assertEqual(report.to_dict()["kernel_storage_warning_count"], 6)
        self.assertTrue(any("6 possible storage fault" in item for item in report.warnings))
        self.assertNotIn("private filename", json.dumps(report.to_dict()))
        self.assertNotIn("private filename", format_maintenance_report(report))
        self.assertIn(
            "timeout 5s journalctl --no-pager --quiet --dmesg --since='24 hours ago' "
            "--lines=1000 --output=json --output-fields=MESSAGE",
            [call.args[1] for call in command.call_args_list],
        )

    @patch("lib.proxmox.maintenance._run")
    def test_latest_storage_timestamp_only_uses_matching_records(self, command) -> None:
        for stamp, expected in (("1704067210000000", "2024-01-01T00:00:10Z"),
                                ("bad", None), (None, None), ("9" * 18, None)):
            with self.subTest(stamp=stamp):
                results = self._inventory_results("[]")
                results[11] = _result("\n".join(json.dumps({"MESSAGE": m, "__REALTIME_TIMESTAMP": t})
                                                  for m, t in (
                    ("I/O error", stamp), ("EXT4-fs error", "1704067200000000"),
                    ("Started driver", "1704067220000000"),
                )))
                command.side_effect = results
                report = collect_maintenance_report(self.host)
                self.assertEqual(report.kernel_storage_warning_count, 2)
                self.assertEqual(report.to_dict()["kernel_storage_last_seen"], expected)
                if expected:
                    self.assertIn(expected, format_maintenance_report(report))

    @patch("lib.proxmox.maintenance._run")
    def test_kernel_storage_sample_unavailable_preserves_other_checks(self, command) -> None:
        for result in (
            _result(), _result("not json"), _result('{"MESSAGE":null}'),
            _result('{"MESSAGE":"ok"}\n' * 1001),
            _result(returncode=1), OSError(), subprocess.TimeoutExpired("journalctl", 5),
        ):
            with self.subTest(result=result):
                results = self._inventory_results("[]")
                results[11] = result
                command.side_effect = results
                report = collect_maintenance_report(self.host)
                self.assertTrue(report.reboot_safe)
                self.assertTrue(report.previous_boot_available)
                self.assertIsNone(report.to_dict()["kernel_storage_warning_count"])
                self.assertIn("kernel storage: unavailable", format_maintenance_report(report))

    @patch("lib.proxmox.maintenance._run")
    def test_emergency_read_only_survives_rw_and_active_storage(self, command) -> None:
        for mount, tolerate in product(("/", "/boot", "/mnt/pve/local"), (True, False)):
            with self.subTest(mount=mount, tolerate=tolerate):
                results = self._inventory_results("[]")
                results[10] = _result(f"/dev/vdb1 {mount} rw,noatime,emergency_ro\n")
                command.side_effect = results
                report = collect_maintenance_report(self.host, allow_inactive_storage=tolerate)
                self.assertEqual(report.storage_states["local"], "active")
                self.assertEqual(report.healthy, tolerate and mount == "/mnt/pve/local")
                messages = report.warnings if report.healthy else report.reboot_blockers()
                self.assertTrue(any("/dev/vdb1" in m and "emergency_ro" in m for m in messages))

    @patch("lib.proxmox.maintenance._run")
    def test_ext4_probe_ignores_intentional_read_only_and_reports_unavailable(self, command) -> None:
        for result, warned in (
            (_result("/dev/vdb1 /archive ro,nosuid\n"), False), (_result(), False),
            (_result("invalid"), True), (_result(returncode=1), True), (OSError(), True),
            (subprocess.TimeoutExpired("awk", 5), True),
        ):
            with self.subTest(result=result):
                results = self._inventory_results("[]")
                results[10] = result
                command.side_effect = results
                report = collect_maintenance_report(self.host)
                self.assertTrue(report.reboot_safe)
                self.assertTrue(report.previous_boot_available)
                self.assertEqual(bool(report.warnings), warned)

    @patch("lib.proxmox.maintenance._run")
    def test_reports_memory_and_previous_boot_risks(self, mock_run) -> None:
        mock_run.side_effect = [
            _result("pve1\n"),
            _result(_active_services()),
            _result(returncode=1),
            _result("[]\n"),
            _result("[]"),
            _result("[]"),
            _result(_storage_status()),
            _result(_filesystem_capacity()),
            _result(returncode=1),
            _result('{"PRIORITY":"6"}\n'),
            _result(),
            _result('{"MESSAGE":"ok"}\n'),
            _result(
                json.dumps(
                    {
                        "memory": {
                            "used": 7800 * 1024 ** 2,
                            "total": 8192 * 1024 ** 2,
                        },
                        "swap": {
                            "used": 5 * 1024 ** 3,
                            "total": 8 * 1024 ** 3,
                        },
                    }
                )
            ),
            _result(f"/dev/zvol/rpool/swap partition {8 * 1024 ** 3} 0\n"),
            _result("60\n"),
            _result("-1 boot-old\n 0 boot-current\n"),
            _result("[10.0] Out of memory: Killed process 123 (qemu)\n"),
        ]

        report = collect_maintenance_report(self.host)

        self.assertFalse(report.healthy)
        self.assertEqual(report.swappiness, 60)
        self.assertTrue(report.previous_boot_available)
        self.assertEqual(len(report.previous_boot_findings), 1)
        self.assertTrue(any("ZFS zvol-backed swap" in error for error in report.errors))
        self.assertTrue(any("at least 90%" in warning for warning in report.warnings))
        self.assertTrue(any("at least 50%" in warning for warning in report.warnings))

    @patch("lib.proxmox.maintenance._run")
    def test_benign_kernel_startup_and_shutdown_are_not_faults(self, command) -> None:
        results = self._inventory_results("[]")
        results[-1] = _result("\n".join((
            "CPU0: Thermal monitoring enabled (TM1)",
            "NMI watchdog: Enabled. Permanently consumes one hw-PMU counter.",
            "thermal_sys: Registered thermal governor 'fair_share'",
            "EDAC MC: Ver: 3.0.0",
            "EDAC ie31200: No ECC support",
            "ACPI BIOS Error (bug): Could not resolve symbol [\\_SB.PCI0.SAT0.SPT5._GTF.DSSP]",
            "nvme nvme0: Shutdown timeout set to 10 seconds",
            "nvme nvme0: Controller reset completed",
            "watchdog: watchdog0: watchdog did not stop!",
            "systemd-shutdown[1]: Using hardware watchdog 'Software Watchdog'",
            "systemd-shutdown[1]: Watchdog running with a hardware timeout of 10min",
        )))
        command.side_effect = results
        report = collect_maintenance_report(self.host)
        self.assertTrue(report.healthy)
        self.assertEqual(report.previous_boot_findings, [])
        self.assertEqual(report.warnings, [])

    @patch("lib.proxmox.maintenance._run")
    def test_actual_kernel_faults_are_retained(self, command) -> None:
        faults = [
            "oom-kill:constraint=CONSTRAINT_NONE", "Out of memory: Killed process 123 (qemu)",
            "INFO: task qemu:123 blocked for more than 120 seconds.",
            "watchdog: BUG: soft lockup - CPU#0 stuck for 26s!", "NMI watchdog: Watchdog detected hard LOCKUP",
            "NETDEV WATCHDOG: eno1 (e1000e): transmit queue 0 timed out",
            "Kernel panic - not syncing: Fatal exception", "Oops: 0000 [#1] SMP",
            "I/O error, dev sda, sector 10", "ata1.00: failed command: READ FPDMA QUEUED",
            "ata2: hard resetting link", "nvme nvme0: I/O 34 QID 2 timeout, reset controller",
            "nvme nvme0: resetting controller", "ZFS: pool tank has I/O errors",
            "nvme nvme0: Device not ready; aborting reset, CSTS=0x1",
            "mce: [Hardware Error]: Machine check events logged",
            "EDAC MC0: 1 CE memory read error", "EDAC MC0: 1 UE on DIMM_A1",
            "thermal thermal_zone0: critical temperature reached (105 C)",
        ]
        results = self._inventory_results("[]")
        results[-1] = _result("\n".join(faults))
        command.side_effect = results
        report = collect_maintenance_report(self.host)
        self.assertEqual(report.previous_boot_findings, faults)
        self.assertTrue(any("possible fault indicator" in warning for warning in report.warnings))

    @patch("lib.proxmox.maintenance._run")
    def test_only_last_forty_matching_lines_are_retained(self, command) -> None:
        faults = [f"[{number}] I/O error, dev sda" for number in range(45)]
        results = self._inventory_results("[]")
        results[-1] = _result("\n".join(faults + ["thermal_sys: Registered thermal governor 'step_wise'"]))
        command.side_effect = results
        report = collect_maintenance_report(self.host)
        self.assertEqual(report.previous_boot_findings, faults[-40:])

    @patch("lib.proxmox.maintenance._run")
    def test_missing_or_failed_boot_listing_skips_previous_journal(self, command) -> None:
        for boots, available, warning in (
            (_result("0 boot-current\n"), False, "Previous boot journal is unavailable"),
            (_result(returncode=1, stderr="journal unavailable"), None, "journal unavailable"),
        ):
            with self.subTest(boots=boots):
                results = self._inventory_results("[]")
                results[-2:] = [boots]
                command.reset_mock()
                command.side_effect = results
                report = collect_maintenance_report(self.host)
                self.assertIs(report.previous_boot_available, available)
                self.assertEqual(report.previous_boot_findings, [])
                self.assertTrue(any(warning in item for item in report.warnings))
                self.assertEqual(command.call_count, len(results))

    @patch("lib.proxmox.maintenance._run")
    def test_failed_journal_read_warns_instead_of_reporting_clean_scan(self, command) -> None:
        results = self._inventory_results("[]")
        results[-1] = _result(returncode=1, stderr="failed to open journal")
        command.side_effect = results
        report = collect_maintenance_report(self.host)
        self.assertEqual(report.previous_boot_findings, [])
        self.assertTrue(any("Could not inspect previous boot kernel log: failed to open journal" in item
                            for item in report.warnings))

    @patch("lib.proxmox.maintenance._run")
    def test_empty_kernel_journal_warns_even_when_previous_boot_is_retained(self, command) -> None:
        for journal in ("", " \n\t"):
            with self.subTest(journal=journal):
                results = self._inventory_results("[]")
                results[-1] = _result(journal)
                command.side_effect = results
                report = collect_maintenance_report(self.host)
                self.assertTrue(report.healthy)
                self.assertTrue(report.previous_boot_available)
                self.assertEqual(report.previous_boot_findings, [])
                self.assertIn(
                    "Previous boot kernel log is empty; fault evidence is unavailable",
                    report.warnings,
                )

    @patch("lib.proxmox.maintenance._run")
    def test_ssh_failure_stops_further_probes(self, mock_run) -> None:
        mock_run.return_value = _result(returncode=255, stderr="connection refused")

        report = collect_maintenance_report(self.host)

        self.assertFalse(report.healthy)
        self.assertIn("connection refused", report.errors[0])
        mock_run.assert_called_once()

    @patch("lib.proxmox.maintenance._run")
    def test_stopped_locked_vm_blocks_maintenance_and_reboot(self, command) -> None:
        command.side_effect = self._inventory_results(
            '[{"vmid": 200, "name": "db", "status": "stopped", "lock": "snapshot-delete"}]'
        )
        report = collect_maintenance_report(self.host)
        self.assertFalse(report.healthy)
        self.assertFalse(report.reboot_safe)
        self.assertEqual(report.locked_guests[0].vmid, 200)
        self.assertEqual(report.locked_guests[0].guest_type, "vm")
        self.assertEqual(report.locked_guests[0].lock, "snapshot-delete")

    @patch("lib.proxmox.maintenance._run")
    def test_invalid_vm_inventory_never_reports_evacuated_node(self, command) -> None:
        for inventory in ("", "{}", "garbage", '[{"vmid": 200}]', '[{"vmid": 200, "status": "unknown"}]'):
            with self.subTest(inventory=inventory):
                command.side_effect = self._inventory_results(inventory)
                report = collect_maintenance_report(self.host)
                self.assertFalse(report.healthy)
                self.assertFalse(report.reboot_safe)
                self.assertTrue(any("guest inventory" in error for error in report.errors))

    @patch("lib.proxmox.maintenance._run")
    def test_empty_or_invalid_task_response_blocks_maintenance(self, command) -> None:
        for tasks in ("", " ", "null", "{}", '["vzdump"]', "[null]"):
            with self.subTest(tasks=tasks):
                results = self._inventory_results("[]")
                results[3] = _result(tasks)
                command.side_effect = results
                report = collect_maintenance_report(self.host)
                self.assertFalse(report.healthy)
                self.assertFalse(report.reboot_safe)
                self.assertTrue(any("task" in error for error in report.errors))

    @patch("lib.proxmox.maintenance._run")
    def test_invalid_storage_response_never_passes_partial_inventory(self, command) -> None:
        valid = {"storage": "local", "enabled": 1, "active": 1}
        malformed_entries = (
            None, {}, {"storage": "backup", "enabled": 1},
            {"storage": "backup", "enabled": None, "active": 1},
            {"storage": "backup", "enabled": 1, "active": "1"},
            {"storage": "backup", "enabled": 2, "active": 1},
            {"storage": "bad/name", "enabled": 1, "active": 1}, valid,
        )
        for storage in ("", "garbage", "{}", "[]", *(
            json.dumps([valid, invalid]) for invalid in malformed_entries
        )):
            for explicit in (False, True):
                with self.subTest(storage=storage, explicit=explicit):
                    results = self._inventory_results("[]")
                    results[6] = _result(storage)
                    command.side_effect = results
                    report = collect_maintenance_report(self.host, allow_inactive_storage=explicit)
                    self.assertFalse(report.healthy)
                    self.assertFalse(report.reboot_safe)
                    self.assertTrue(any("storage" in error.lower() for error in report.errors))

    @patch("lib.proxmox.maintenance._run")
    def test_disabled_storage_is_reported_without_blocking_enabled_pool(self, command) -> None:
        results = self._inventory_results("[]")
        results[6] = _result(json.dumps([
            {"storage": "local", "enabled": 1, "active": 1},
            {"storage": "other-node", "enabled": 0, "active": 0},
        ]))
        command.side_effect = results
        report = collect_maintenance_report(self.host)
        self.assertTrue(report.healthy)
        self.assertEqual(report.storage_states, {"local": "active", "other-node": "disabled"})

    @patch("lib.proxmox.maintenance._run")
    def test_all_disabled_storage_blocks_maintenance(self, command) -> None:
        results = self._inventory_results("[]")
        results[6] = _result(_storage_status(enabled=0, active=0))
        command.side_effect = results
        report = collect_maintenance_report(self.host)
        self.assertFalse(report.healthy)
        self.assertIn("No enabled Proxmox storage pools were reported", report.errors)

    @patch("lib.proxmox.maintenance._run")
    def test_explicit_restart_tolerates_all_storage_outages_but_audits_remain_strict(self, command) -> None:
        for storage_type, content, explicit in product(
            ("cifs", "nfs", "pbs", "dir", "lvmthin", "zfspool", "unknown", None),
            ("backup", "backup,images,rootdir,iso,vztmpl,snippets", "images", "rootdir", "iso", "snippets", None),
            (False, True),
        ):
            with self.subTest(storage_type=storage_type, content=content, explicit=explicit):
                results = self._inventory_results("[]")
                results[6] = _result(json.dumps([
                    {"storage": "local", "enabled": 1, "active": 1},
                    {"storage": "archive_01_write", "enabled": 1, "active": 0,
                     "type": storage_type, "content": content},
                    {"storage": "archive_02_write", "enabled": 1, "active": 0,
                     "type": storage_type, "content": content},
                ]))
                command.side_effect = results
                report = collect_maintenance_report(
                    self.host, allow_inactive_storage=explicit,
                )
                self.assertEqual(report.reboot_safe, explicit)
                self.assertEqual(report.storage_states["archive_01_write"], "inactive")
                messages = report.warnings if explicit else report.errors
                for name in ("archive_01_write", "archive_02_write"):
                    self.assertTrue(any(f"Storage {name} is inactive" in message for message in messages))
                if explicit:
                    self.assertIn("until storage returns", format_maintenance_report(report))

    @patch("lib.proxmox.maintenance._run")
    def test_ghost_storage_warns_even_when_every_pool_is_inactive(self, command) -> None:
        for local_active, explicit in product((0, 1), (False, True)):
            with self.subTest(local_active=local_active, explicit=explicit):
                results = self._inventory_results("[]")
                results[6] = _result(json.dumps([
                    {"storage": "local", "enabled": 1, "active": local_active, "type": "dir"},
                    {"storage": "archive32", "enabled": 1, "active": 0,
                     "type": "dir", "content": "images,rootdir,backup"},
                ]))
                command.side_effect = results
                report = collect_maintenance_report(self.host, allow_inactive_storage=explicit)
                self.assertEqual(report.reboot_safe, explicit)
                self.assertEqual(report.to_dict()["storage_states"]["archive32"], "inactive")
                messages = report.warnings if explicit else report.errors
                self.assertTrue(any("Storage archive32 is inactive" in message for message in messages))

    @patch("lib.proxmox.maintenance._run")
    def test_explicit_restart_does_not_ignore_failed_storage_probe(self, command) -> None:
        results = self._inventory_results("[]")
        results[6] = _result(returncode=1, stderr="storage probe failed")
        command.side_effect = results
        report = collect_maintenance_report(self.host, allow_inactive_storage=True)
        self.assertFalse(report.reboot_safe)
        self.assertIn("Could not read storage status: storage probe failed", report.errors)

    @patch("lib.proxmox.maintenance._run")
    def test_storage_exception_preserves_other_reboot_gates(self, command) -> None:
        for gate in ("quorum", "tasks", "guests", "locks", "services", "capacity"):
            with self.subTest(gate=gate):
                results = self._inventory_results("[]")
                results[6] = _result(json.dumps([
                    {"storage": "local", "enabled": 1, "active": 1},
                    {"storage": "backup", "enabled": 1, "active": 0,
                     "type": "cifs", "content": "backup,images,iso"},
                ]))
                if gate == "quorum":
                    results[2] = _result()
                    results.insert(3, _result("Quorate: No\n"))
                elif gate == "tasks":
                    results[3] = _result('[{"type":"vzdump","id":"107"}]')
                elif gate in ("guests", "locks"):
                    results[4] = _result(json.dumps([{
                        "vmid": 107, "status": "running" if gate == "guests" else "stopped",
                        **({"lock": "backup"} if gate == "locks" else {}),
                    }]))
                elif gate == "services":
                    results[1] = _result("active\nactive\nfailed\nactive\nactive\n", returncode=3)
                else:
                    results[7] = _result(_filesystem_capacity("1000 100000 50000"))
                command.side_effect = results
                report = collect_maintenance_report(self.host, allow_inactive_storage=True)
                self.assertFalse(report.reboot_safe)
                self.assertTrue(report.reboot_blockers())

    @patch("lib.proxmox.maintenance.run")
    def test_local_restart_uses_the_same_storage_policy(self, command) -> None:
        results = self._inventory_results("[]")
        results[6] = _result(json.dumps([
            {"storage": "local", "enabled": 1, "active": 1},
            {"storage": "backup", "enabled": 1, "active": 0,
             "type": "cifs", "content": "backup,images,iso"},
        ]))
        command.side_effect = results
        self.assertTrue(collect_local_maintenance_report(allow_inactive_storage=True).reboot_safe)

    @patch("lib.proxmox.maintenance._run")
    def test_service_probe_failure_blocks_even_with_active_stdout(self, command) -> None:
        results = self._inventory_results("[]")
        results[1] = _result(_active_services(), returncode=1, stderr="probe failed")
        command.side_effect = results
        report = collect_maintenance_report(self.host)
        self.assertFalse(report.healthy)
        self.assertTrue(any("probe failed" in error for error in report.errors))

    @patch("lib.proxmox.maintenance._run")
    def test_separate_boot_space_and_root_or_boot_inode_exhaustion_block_maintenance(self, command) -> None:
        for root, boot, reason in (
            ("5000000 100000 50000", "262143 10000 5000", "256 MiB"),
            ("5000000 100000 1023", "500000 10000 5000", "1024 free inodes"),
            ("5000000 100000 50000", "500000 10000 127", "128 free inodes"),
        ):
            with self.subTest(reason=reason):
                results = self._inventory_results("[]")
                results[7] = _result(_filesystem_capacity(root, boot))
                command.side_effect = results
                report = collect_maintenance_report(self.host)
                self.assertFalse(report.healthy)
                self.assertFalse(report.reboot_safe)
                self.assertTrue(any(reason in error for error in report.errors))

    @patch("lib.proxmox.maintenance._run")
    def test_capacity_thresholds_and_filesystems_without_fixed_inode_limits_pass(self, command) -> None:
        for root, boot in (
            ("4194304 100000 1024", "262144 10000 128"),
            ("5000000 0 0", "500000 0 0"),
        ):
            with self.subTest(root=root, boot=boot):
                results = self._inventory_results("[]")
                results[7] = _result(_filesystem_capacity(root, boot))
                command.side_effect = results
                report = collect_maintenance_report(self.host)
                self.assertTrue(report.healthy)
                self.assertIn("boot_free_bytes", report.to_dict())
                self.assertIn("root_free_inodes", report.to_dict())
                if report.root_total_inodes == 0:
                    self.assertIn("no fixed limit", format_maintenance_report(report))

    @patch("lib.proxmox.maintenance._run")
    def test_missing_malformed_and_failed_capacity_probes_block_maintenance(self, command) -> None:
        for result in (
            _result(""), _result("Avail Inodes IFree\n5000000 100000 50000\n"),
            _result(_filesystem_capacity("-1 100000 50000")),
            _result(_filesystem_capacity("5000000 10000 50000")),
            _result(_filesystem_capacity("5000000 unknown 50000")),
            _result(_filesystem_capacity(), returncode=1, stderr="/boot unavailable"),
        ):
            with self.subTest(result=result):
                results = self._inventory_results("[]")
                results[7] = result
                command.side_effect = results
                report = collect_maintenance_report(self.host)
                self.assertFalse(report.healthy)
                self.assertTrue(any("capacity" in error for error in report.errors))
                self.assertIsNone(report.boot_free_bytes)

    @staticmethod
    def _inventory_results(vm_inventory: str) -> list[subprocess.CompletedProcess[str]]:
        return [
            _result("pve1\n"), _result(_active_services()), _result(returncode=1),
            _result("[]"), _result("[]"), _result(vm_inventory),
            _result(_storage_status()), _result(_filesystem_capacity()),
            _result(returncode=1),
        ] + _healthy_host_diagnostics()


class TestRunningGuestBackups(unittest.TestCase):
    def setUp(self):
        self.host = ProxmoxHost("pve1", "192.0.2.1")
        self.now = 1704067200
        self.enterContext(patch("lib.proxmox.backup.time.time", return_value=self.now))
        self.command = self.enterContext(patch("lib.proxmox.maintenance._run"))
        self.base = TestCollectMaintenanceReport._inventory_results(
            '[{"vmid":201,"status":"running"},{"vmid":203,"status":"stopped"}]'
        )
        self.base[4] = _result('[{"vmid":202,"status":"running"}]')
        self.pools = [
            {"storage": "archive", "content": "iso,backup", "type": "nfs", "active": 1, "enabled": 1},
            {"storage": "other", "content": "backup", "type": "dir", "active": 0, "enabled": 0},
            {"storage": "local", "content": "images", "type": "dir", "active": 1, "enabled": 1},
        ]
        self.jobs = _result('[{"schedule":"daily"},{"schedule":"weekly","enabled":0}]')

    def _archive(self, vmid=201, kind="qemu", age=3600, **fields):
        return {"vmid": vmid, "volid": f"archive:backup/vzdump-{kind}-{vmid}-{age}",
                "ctime": self.now - age, "size": 8192, "notes": "do not print", **fields}

    def _collect(self, *results):
        self.base[6] = _result(json.dumps(self.pools))
        self.command.side_effect = [*self.base, self.jobs, *results]
        return collect_maintenance_report(self.host, backup_max_age_hours=1)

    def test_single_inventory_filters_reused_ids_and_excludes_stopped_guests(self):
        report = self._collect(_result(json.dumps([
            self._archive(age=3601), self._archive(kind="lxc", age=1),
            self._archive(202, "lxc"), self._archive(203),
        ])))
        self.assertFalse(report.healthy)
        coverage = report.to_dict()["backup_coverage"]
        self.assertEqual(coverage["enabled_cluster_jobs"], 1)
        self.assertEqual(coverage["pools"], ["archive"])
        vm, ct = coverage["guests"]
        self.assertEqual((vm["vmid"], vm["guest_type"], vm["age_seconds"]), (201, "qemu", 3601))
        self.assertIn("maximum allowed age", vm["issues"][0])
        self.assertEqual((ct["vmid"], ct["guest_type"], ct["issues"]), (202, "lxc", []))
        self.assertIn("lxc 202 pool=archive", format_maintenance_report(report))
        self.assertNotIn("do not print", json.dumps(report.to_dict()))
        self.assertNotIn("vzdump-", format_maintenance_report(report))
        probes = [c.args[1] for c in self.command.call_args_list if "--content backup" in c.args[1]]
        self.assertEqual(len(probes), 1)
        self.assertNotIn("--vmid", probes[0])

    def test_empty_future_and_missing_archives_fail(self):
        for rows, reason in (
            ([self._archive(size=0, age=1), self._archive()], "empty"),
            ([self._archive(age=-1)], "future"),
            ([self._archive(ctime=None)], "creation time"),
            ([self._archive(kind="lxc")], "No matching"),
        ):
            with self.subTest(reason=reason):
                report = self._collect(_result(json.dumps(rows)))
                self.assertFalse(report.healthy)
                self.assertIn(reason, report.backup_coverage.guests[0].issues[0])

    def test_healthy_alternative_and_pbs_verification(self):
        self.pools.append({"storage": "vault", "content": "backup", "type": "pbs", "active": 1, "enabled": 1})
        archives = _result(json.dumps([self._archive(), self._archive(202, "lxc", age=5000)]))
        for valid in (True, False):
            upid = "UPID:vault:00004F37:0039E469:00000000:69689D30:verify:store:root@pam:"
            vault = _result(json.dumps([
                self._archive(age=1, volid="vault:backup/vm/201/snapshot"),
                self._archive(202, "lxc", age=10, volid="vault:backup/ct/202/snapshot",
                              verification={"state": "ok", "upid": upid if valid else ""}),
            ]))
            report = self._collect(archives, vault)
            self.assertEqual(report.healthy, valid)
            vm, ct = report.backup_coverage.guests
            self.assertEqual(vm.storage, "archive")
            self.assertEqual(ct.storage, "vault")
            if not valid:
                self.assertIn("verification task ID", ct.issues[0])
            self.assertNotIn(upid, json.dumps(report.to_dict()))

    def test_bad_pool_keeps_neighbor_evidence_and_marks_absence_unknown(self):
        self.pools.append({**self.pools[0], "storage": "broken"})
        self.jobs = _result("invalid")
        for failure in (_result("bad"), _result(returncode=1), subprocess.TimeoutExpired("ssh", 60)):
            report = self._collect(_result(json.dumps([self._archive()])), failure)
            self.assertFalse(report.healthy)
            self.assertIsNone(report.backup_coverage.enabled_cluster_jobs)
            self.assertEqual(report.backup_coverage.failed_pools, ["broken"])
            vm, ct = report.backup_coverage.guests
            self.assertFalse(vm.issues)
            self.assertIn("unknown", ct.issues[0])
            self.assertIn("Could not inspect backups in storage broken", report.errors)

    def test_no_active_pool_and_no_enabled_jobs(self):
        self.pools[0]["enabled"] = 0
        self.jobs = _result("[]")
        report = self._collect()
        self.assertFalse(report.healthy)
        self.assertEqual(report.backup_coverage.pools, [])
        self.assertEqual(report.backup_coverage.enabled_cluster_jobs, 0)
        self.assertIn("No enabled Proxmox backup jobs in the cluster", report.warnings)
        self.assertIn("No active backup storage on this node", report.warnings)

    def test_directory_alerts_share_the_host_smartd_sample(self):
        self.pools[0]["type"] = "dir"
        self.base[9] = _result(json.dumps({
            "PRIORITY": "3", "MESSAGE": "Device: /dev/sdb, 5 Currently unreadable (pending) sectors",
        }))
        report = self._collect(
            _result('{"type":"dir","path":"/mnt/private"}'),
            _result('{"filesystems":[{"source":"/dev/sdb1","options":"ro"}]}'),
            _result("/dev/sdb1\n/dev/sdb\n"),
            _result(json.dumps([self._archive(), self._archive(202, "lxc")])),
        )
        self.assertTrue(report.healthy)
        self.assertTrue(any("archive uses /dev/sdb" in message for message in report.warnings))
        self.assertTrue(any("mounted read-only" in message for message in report.warnings))
        self.assertNotIn("/mnt/private", json.dumps(report.to_dict()))
        self.assertEqual(sum("--identifier=smartd" in c.args[1] for c in self.command.call_args_list), 1)

    def test_invalid_sources_cannot_claim_coverage(self):
        self.pools[0].pop("content")
        report = self._collect()
        self.assertFalse(report.healthy)
        self.assertIsNone(report.backup_coverage)
        self.base[4] = _result("invalid")
        self.pools[0]["content"] = "backup"
        report = self._collect()
        self.assertFalse(report.healthy)
        self.assertIsNone(report.backup_coverage)
        self.assertFalse(any("/cluster/backup" in c.args[1] for c in self.command.call_args_list))

    def test_no_running_guests_does_not_read_any_pool_contents(self):
        self.base[4] = self.base[5] = _result("[]")
        report = self._collect()
        self.assertTrue(report.healthy)
        self.assertEqual(report.backup_coverage.guests, [])
        self.assertFalse(any("--content backup" in c.args[1] for c in self.command.call_args_list))

    def test_invalid_age_rejected_before_probing(self):
        for age in (0, -1, 1.5, True):
            with self.assertRaises(ValueError):
                collect_maintenance_report(self.host, backup_max_age_hours=age)
        self.command.assert_not_called()


class TestFormatMaintenanceReport(unittest.TestCase):
    def test_formats_operator_summary(self) -> None:
        report = ProxmoxMaintenanceReport(
            host_name="pve1",
            address="10.0.0.10",
            node_name="pve1",
            clustered=False,
            root_free_bytes=8 * 1024 ** 3,
            reboot_required=False,
            memory_used_bytes=4 * 1024 ** 3,
            memory_total_bytes=8 * 1024 ** 3,
            swap_used_bytes=0,
            swap_total_bytes=8 * 1024 ** 3,
            swappiness=10,
            previous_boot_available=True,
        )

        output = format_maintenance_report(report)

        self.assertIn("HEALTHY", output)
        self.assertIn("READY", output)
        self.assertIn("standalone", output)
        self.assertIn("8.0 GiB", output)
        self.assertIn("4.0 GiB / 8.0 GiB", output)
        self.assertIn("swappiness:     10", output)


class TestThinPoolDiagnostics(unittest.TestCase):
    def setUp(self) -> None:
        self.host = ProxmoxHost(name="pve1", address="10.0.0.10")

    @staticmethod
    def _pool(**overrides: str) -> dict[str, str]:
        return {
            "vg_name": "pve", "lv_name": "data", "lv_attr": "twi-aotz--",
            "data_percent": "0.00", "metadata_percent": "1.59",
            "seg_monitor": "monitored", **overrides,
        }

    def _collect(self, command, pool_result, *, allow_inactive_storage=False):
        results = TestCollectMaintenanceReport._inventory_results("[]")
        results[6] = _result(json.dumps([
            {"storage": "local-lvm", "enabled": 1, "active": 1, "type": "lvmthin"},
        ]))
        results.insert(7, pool_result)
        command.side_effect = results
        return collect_maintenance_report(
            self.host, allow_inactive_storage=allow_inactive_storage,
        )

    @staticmethod
    def _lvs(*entries):
        return _result(json.dumps({"report": [{"lv": list(entries)}]}))

    @patch("lib.proxmox.maintenance._run")
    def test_native_lvm_output_reports_active_pools_and_ignores_other_volumes(self, command):
        report = self._collect(command, self._lvs(
            self._pool(),
            self._pool(vg_name="lab_ssd", metadata_percent=" 1.65 "),
            self._pool(lv_name="inactive", lv_attr="twi---tz--", data_percent=""),
            {"lv_name": "root", "lv_attr": "-wi-ao----", "data_percent": ""},
        ))
        self.assertTrue(report.reboot_safe)
        self.assertEqual(report.warnings, [])
        self.assertEqual([pool.volume_group for pool in report.thin_pools], ["lab_ssd", "pve"])
        self.assertEqual(report.to_dict()["thin_pools"][1], {
            "volume_group": "pve", "name": "data", "data_percent": 0.0,
            "metadata_percent": 1.59, "monitored": True,
        })
        self.assertIn("data=0.00%, metadata=1.59%, monitoring=on", format_maintenance_report(report))
        lvm_commands = [call.args[1] for call in command.call_args_list if "lvs " in call.args[1]]
        self.assertEqual(len(lvm_commands), 1)
        self.assertIn("LC_ALL=C lvs --reportformat json", lvm_commands[0])

    @patch("lib.proxmox.maintenance._run")
    def test_data_and_metadata_thresholds_independently_warn_or_block(self, command):
        for metric, percent, severity in product(
            ("data_percent", "metadata_percent"),
            ("79.99", "80.00", "94.99", "95.00", "100.00"),
            (False, True),
        ):
            with self.subTest(metric=metric, percent=percent, allow_inactive=severity):
                report = self._collect(
                    command, self._lvs(self._pool(**{metric: percent})),
                    allow_inactive_storage=severity,
                )
                self.assertEqual(report.healthy, float(percent) < 95)
                self.assertEqual(bool(report.warnings), 80 <= float(percent) < 95)
                if float(percent) >= 95:
                    self.assertTrue(any("critical capacity pressure" in item for item in report.reboot_blockers()))

    @patch("lib.proxmox.maintenance._run")
    def test_missing_monitoring_warns_without_claiming_capacity_failure(self, command):
        for monitor in ("not monitored", ""):
            with self.subTest(monitor=monitor):
                report = self._collect(command, self._lvs(self._pool(seg_monitor=monitor)))
                self.assertTrue(report.healthy)
                self.assertIn("is not monitored by dmeventd", report.warnings[0])

    @patch("lib.proxmox.maintenance._run")
    def test_invalid_or_partial_inventory_warns_instead_of_reporting_zero_use(self, command):
        for result in (
            _result("{}"), _result("not json"), self._lvs(),
            self._lvs(self._pool(), self._pool()), self._lvs(None),
            self._lvs(self._pool(vg_name="bad\nname")),
            *(self._lvs(self._pool(**{metric: value}))
              for metric, value in product(
                  ("data_percent", "metadata_percent"),
                  ("", "NaN", "Infinity", "-1", "100.01", None, 0),
              )),
        ):
            with self.subTest(stdout=result.stdout):
                report = self._collect(command, result)
                self.assertTrue(any("Could not parse LVM-thin pressure" in item for item in report.warnings))
                self.assertIsNotNone(report.root_free_bytes)

    @patch("lib.proxmox.maintenance._run")
    def test_critical_readings_survive_unknown_fields_and_malformed_neighboring_pools(self, command):
        for entries in (
            [self._pool(data_percent="95.00", metadata_percent="")],
            [self._pool(metadata_percent="95.00", data_percent=None)],
            [self._pool(data_percent="95.00", seg_monitor=None)],
            [self._pool(data_percent="95.00"), None],
            [None, self._pool(metadata_percent="95.00")],
            [self._pool(), self._pool(data_percent="95.00")],
        ):
            with self.subTest(entries=entries):
                report = self._collect(command, self._lvs(*entries))
                self.assertFalse(report.reboot_safe)
                self.assertTrue(report.warnings)
                self.assertTrue(any("critical capacity pressure" in item for item in report.errors))

    @patch("lib.proxmox.maintenance._run")
    def test_unknown_percentage_is_null_in_json_and_explicit_in_text(self, command):
        report = self._collect(command, self._lvs(self._pool(metadata_percent="", seg_monitor=None)))
        self.assertIsNone(report.to_dict()["thin_pools"][0]["metadata_percent"])
        self.assertIsNone(report.to_dict()["thin_pools"][0]["monitored"])
        self.assertIn("metadata=unknown, monitoring=unknown", format_maintenance_report(report))

    @patch("lib.proxmox.maintenance._run")
    def test_failed_diagnostic_still_enforces_known_critical_readings(self, command):
        for metric in ("data_percent", "metadata_percent"):
            with self.subTest(metric=metric):
                result = self._lvs(self._pool(**{metric: "95.00"}))
                result.returncode = 5
                result.stderr = "Another volume group could not be read"
                report = self._collect(command, result)
                self.assertFalse(report.reboot_safe)
                self.assertTrue(any("Could not inspect LVM-thin pressure" in item for item in report.warnings))
                self.assertTrue(any("critical capacity pressure" in item for item in report.errors))

    @patch("lib.proxmox.maintenance._run")
    def test_failed_or_timed_out_diagnostic_warns_and_remaining_checks_continue(self, command):
        for result in (
            _result(returncode=5, stderr="LVM unavailable"),
            subprocess.TimeoutExpired("lvs", 60),
            OSError("connection lost"),
        ):
            with self.subTest(result=result):
                report = self._collect(command, result)
                self.assertTrue(any("Could not inspect LVM-thin pressure" in item for item in report.warnings))
                self.assertEqual(report.thin_pools, [])
                self.assertIsNotNone(report.root_free_bytes)
                self.assertTrue(report.previous_boot_available)

    @patch("lib.proxmox.maintenance._run")
    def test_no_lvm_probe_without_active_enabled_thin_storage(self, command):
        for enabled, active, storage_type in ((0, 1, "lvmthin"), (1, 0, "lvmthin"), (1, 1, "dir")):
            with self.subTest(enabled=enabled, active=active, storage_type=storage_type):
                results = TestCollectMaintenanceReport._inventory_results("[]")
                results[6] = _result(json.dumps([
                    {"storage": "test", "enabled": enabled, "active": active, "type": storage_type},
                ]))
                command.reset_mock()
                command.side_effect = results
                collect_maintenance_report(self.host)
                self.assertFalse(any("lvs " in call.args[1] for call in command.call_args_list))


if __name__ == "__main__":
    unittest.main()
