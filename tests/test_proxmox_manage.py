"""Tests for lib/proxmox_manage.py: container CRUD and health checks (mocked)."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from lib.proxmox_hosts import ProxmoxHost
from lib.proxmox_manage import (
    ContainerInfo,
    DEFAULT_NOTIFICATION_ENDPOINT,
    GuestAutostart,
    ProxmoxManageError,
    _build_webhook_notification_commands,
    _parse_listsnapshot,
    _parse_pct_list,
    _parse_qm_list,
    configure_guest_autostart,
    delete_snapshot,
    destroy_container,
    get_container_config,
    get_container_ip,
    get_container_pending,
    get_container_status,
    get_guest_autostart,
    get_guest_stats,
    health_check,
    install_webhook_notifications,
    list_containers,
    list_snapshots,
    modify_container,
    reboot_guest,
    reconfigure_container,
    resize_container_disk,
    resume_guest,
    rollback_guest,
    send_webhook_test_notification,
    snapshot_guest,
    start_container,
    stop_container,
    suspend_guest,
    unlock_guest,
    ProxmoxWebhookNotificationConfig,
)


def _completed(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["ssh"], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _host(**overrides) -> ProxmoxHost:
    base = {"name": "pve1", "address": "10.0.0.10", "user": "root"}
    base.update(overrides)
    return ProxmoxHost(**base)


class TestParsePctList(unittest.TestCase):
    def test_parses_standard_header(self) -> None:
        out = (
            "VMID       Status     Lock         Name\n"
            "100        running                 web\n"
            "101        stopped    backup       db\n"
        )
        rows = _parse_pct_list(out)
        self.assertEqual(rows, [
            ContainerInfo(vmid=100, status="running", name="web", lock=None),
            ContainerInfo(vmid=101, status="stopped", name="db", lock="backup"),
        ])

    def test_handles_no_header(self) -> None:
        rows = _parse_pct_list("100 running web\n")
        self.assertEqual(rows, [
            ContainerInfo(vmid=100, status="running", name="web", lock=None)
        ])

    def test_skips_empty_and_invalid_lines(self) -> None:
        out = (
            "VMID       Status     Name\n"
            "\n"
            "notanumber stopped foo\n"
            "200 running api\n"
        )
        rows = _parse_pct_list(out)
        self.assertEqual([r.vmid for r in rows], [200])

    def test_handles_two_column_rows(self) -> None:
        rows = _parse_pct_list("VMID Status\n100 running\n")
        self.assertEqual(rows, [
            ContainerInfo(vmid=100, status="running", name="", lock=None)
        ])


class TestParseQmList(unittest.TestCase):
    def test_parses_standard_header(self) -> None:
        out = (
            "VMID NAME                 STATUS     MEM(MB)    BOOTDISK(GB) PID\n"
            "101  web-01-vm            running    4096       32.00        123\n"
            "102  db-01-vm             stopped    2048       16.00        0\n"
        )
        rows = _parse_qm_list(out)
        self.assertEqual(rows, [
            ContainerInfo(vmid=101, status="running", name="web-01-vm", guest_type="vm"),
            ContainerInfo(vmid=102, status="stopped", name="db-01-vm", guest_type="vm"),
        ])

    def test_ignores_non_qm_headers(self) -> None:
        self.assertEqual(_parse_qm_list("VMID Status Name\n100 running web\n"), [])


class TestListContainers(unittest.TestCase):
    @patch("lib.proxmox_manage._ssh_run")
    def test_list_containers_sorts_by_vmid(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed(
            "VMID Status Name\n200 running b\n100 stopped a\n"
        )
        rows = list_containers(_host())
        self.assertEqual([r.vmid for r in rows], [100, 200])

    @patch("lib.proxmox_manage._ssh_run")
    def test_list_containers_includes_qm_guests(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed("VMID Status Name\n200 running lxc-web\n"),
            _completed(
                "VMID NAME STATUS MEM(MB) BOOTDISK(GB) PID\n"
                "101 vm-web running 4096 32.00 123\n"
            ),
        ]
        rows = list_containers(_host())
        self.assertEqual([(row.vmid, row.guest_type) for row in rows], [(101, "vm"), (200, "lxc")])

    @patch("lib.proxmox_manage._ssh_run")
    def test_list_containers_raises_on_failure(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed(stderr="boom", returncode=1)
        with self.assertRaises(ProxmoxManageError):
            list_containers(_host())

    def test_list_containers_dry_run_returns_empty(self) -> None:
        with patch("lib.proxmox_manage._ssh_run") as mock_run:
            self.assertEqual(list_containers(_host(), dry_run=True), [])
            mock_run.assert_not_called()


class TestContainerIp(unittest.TestCase):
    @patch("lib.proxmox_manage._ssh_run")
    def test_extracts_ip_from_net0(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed(
            "arch: amd64\n"
            "net0: name=eth0,bridge=vmbr0,ip=10.0.0.50/24,gw=10.0.0.1,type=veth\n"
        )
        self.assertEqual(get_container_ip(_host(), 100), "10.0.0.50")

    @patch("lib.proxmox_manage._ssh_run")
    def test_returns_none_when_no_net0(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed("arch: amd64\n")
        self.assertIsNone(get_container_ip(_host(), 100))

    @patch("lib.proxmox_manage._ssh_run")
    def test_returns_none_on_command_failure(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed(returncode=2)
        self.assertIsNone(get_container_ip(_host(), 100))

    @patch("lib.proxmox_manage._ssh_run")
    def test_falls_back_to_qm_config(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed(stderr="CT 100 does not exist", returncode=2),
            _completed("ipconfig0: ip=10.0.0.60/24,gw=10.0.0.1\n"),
        ]
        self.assertEqual(get_container_ip(_host(), 100), "10.0.0.60")


class TestStatus(unittest.TestCase):
    @patch("lib.proxmox_manage._ssh_run")
    def test_returns_status_after_colon(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed("status: running\n")
        self.assertEqual(get_container_status(_host(), 100), "running")

    @patch("lib.proxmox_manage._ssh_run")
    def test_raises_on_failure(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed(stderr="not found", returncode=2)
        with self.assertRaises(ProxmoxManageError):
            get_container_status(_host(), 100)

    @patch("lib.proxmox_manage._ssh_run")
    def test_falls_back_to_qm_status(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed(stderr="Configuration file 'nodes/pve1/lxc/100.conf' does not exist\n", returncode=2),
            _completed("status: running\n"),
        ]
        self.assertEqual(get_container_status(_host(), 100), "running")

    @patch("lib.proxmox_manage._ssh_run")
    def test_unrelated_missing_file_errors_never_switch_tools(self, mock_run: MagicMock) -> None:
        for message in (
            "volume not found",
            "Configuration file 'nodes/pve1/lxc/101.conf' does not exist",
            "Configuration file 'nodes/pve1/lxc/100.conf' is unreadable",
        ):
            with self.subTest(message=message):
                mock_run.reset_mock()
                mock_run.return_value = _completed(stderr=message, returncode=2)
                with self.assertRaisesRegex(ProxmoxManageError, "pct status 100 failed"):
                    get_container_status(_host(), 100)
                mock_run.assert_called_once()


class TestGuestStats(unittest.TestCase):
    @patch("lib.proxmox_manage._ssh_run")
    def test_parses_verbose_container_status(self, mock_run: MagicMock) -> None:
        verbose = _completed(
            "status: running\n"
            "cpu: 0\n"
            "cpus: 2\n"
            "mem: 3221225472\n"
            "maxmem: 4294967296\n"
            "swap: 134217728\n"
            "maxswap: 1073741824\n"
            "disk: 10737418240\n"
            "maxdisk: 34359738368\n"
            "diskread: 9007199254740993\n"
            "diskwrite: Inf\n"
            "netin: 111\n"
            "netout: 222\n"
            "uptime: 3661\n"
        )
        resources = _completed(
            'pve-native\n[{"node":"other-node","vmid":100,"type":"lxc","status":"running","cpu":0.99},'
            '{"node":"pve-native","vmid":100,"type":"qemu","status":"running","cpu":0.88},'
            '{"node":"pve-native","vmid":100,"type":"lxc","status":"running","cpu":0.375}]'
        )
        mock_run.side_effect = [verbose, resources]

        stats = get_guest_stats(_host(), 100)

        self.assertEqual(stats.guest_type, "lxc")
        self.assertEqual(stats.status, "running")
        self.assertEqual(stats.cpu_usage, 0.375)
        self.assertEqual(stats.cpu_count, 2)
        self.assertEqual(stats.memory_used, 3221225472)
        self.assertEqual(stats.disk_read, 9007199254740993)
        self.assertEqual(stats.disk_written, 0)
        self.assertEqual(stats.network_out, 222)
        self.assertEqual(stats.uptime_seconds, 3661)
        self.assertIn("pct status 100 --verbose", mock_run.call_args_list[0].args[3])
        self.assertIn("/cluster/resources --type vm", mock_run.call_args_list[1].args[3])

    @patch("lib.proxmox_manage._ssh_run")
    def test_falls_back_to_verbose_qm_status(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed(stderr="CT 100 does not exist", returncode=2),
            _completed("status: stopped\ncpu: unavailable\nmaxmem: 4294967296\n"),
        ]

        stats = get_guest_stats(_host(), 100)

        self.assertEqual(stats.guest_type, "vm")
        self.assertEqual(stats.status, "stopped")
        self.assertEqual(stats.cpu_usage, 0.0)
        self.assertEqual(stats.memory_total, 4294967296)
        self.assertIn("qm status 100 --verbose", mock_run.call_args.args[3])

    @patch("lib.proxmox_manage._ssh_run")
    def test_reports_qmp_state_for_a_paused_vm(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed(stderr="CT 100 does not exist", returncode=2),
            _completed("status: running\nqmpstatus: paused\n"),
        ]

        stats = get_guest_stats(_host(), 100)

        self.assertEqual(stats.status, "paused")
        self.assertIsNone(stats.cpu_usage)
        self.assertEqual(mock_run.call_count, 2)

    @patch("lib.proxmox_manage._ssh_run")
    def test_unavailable_cpu_sample_keeps_other_guest_counters(self, mock_run: MagicMock) -> None:
        for resources in (
            _completed('pve1\n[{"node":"pve1","vmid":100,"type":"qemu","status":"running","cpu":NaN}]'),
            _completed("pve1\n[]"),
            _completed(stderr="monitor unavailable", returncode=1),
            subprocess.TimeoutExpired("ssh", 120),
        ):
            with self.subTest(resources=resources):
                mock_run.side_effect = [
                    _completed(stderr="CT 100 does not exist", returncode=2),
                    _completed("status: running\nqmpstatus: running\nmem: 512\n"),
                    resources,
                ]
                stats = get_guest_stats(_host(), 100)
                self.assertEqual(stats.status, "running")
                self.assertEqual(stats.memory_used, 512)
                self.assertIsNone(stats.cpu_usage)

    @patch("lib.proxmox_manage._ssh_run")
    def test_raises_when_verbose_status_fails(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed(stderr="locked", returncode=1)

        with self.assertRaisesRegex(ProxmoxManageError, "status 100 --verbose"):
            get_guest_stats(_host(), 100)


class TestGuestAutostart(unittest.TestCase):
    @patch("lib.proxmox_manage.get_container_config")
    def test_parses_autostart_and_ordering(self, mock_config: MagicMock) -> None:
        mock_config.return_value = {
            "onboot": "1",
            "startup": "order=2,up=45,down=120",
        }

        settings = get_guest_autostart(_host(), 100)

        self.assertEqual(
            settings,
            GuestAutostart(
                enabled=True,
                order=2,
                start_delay=45,
                shutdown_timeout=120,
            ),
        )

    @patch("lib.proxmox_manage.reconfigure_container")
    def test_enables_autostart_without_replacing_schedule(
        self,
        mock_reconfigure: MagicMock,
    ) -> None:
        configure_guest_autostart(_host(), 100, enabled=True)

        mock_reconfigure.assert_called_once_with(_host(), 100, {"onboot": "1"})

    @patch("lib.proxmox_manage.reconfigure_container")
    @patch("lib.proxmox_manage.get_guest_autostart")
    def test_updates_one_schedule_field_and_preserves_others(
        self,
        mock_current: MagicMock,
        mock_reconfigure: MagicMock,
    ) -> None:
        mock_current.return_value = GuestAutostart(
            enabled=True,
            order=3,
            start_delay=30,
            shutdown_timeout=90,
        )

        configure_guest_autostart(_host(), 100, enabled=True, order=1)

        mock_reconfigure.assert_called_once_with(
            _host(),
            100,
            {"onboot": "1", "startup": "order=1,up=30,down=90"},
        )

    def test_rejects_schedule_when_disabling(self) -> None:
        with self.assertRaisesRegex(ValueError, "require enabled=True"):
            configure_guest_autostart(_host(), 100, enabled=False, order=1)

    def test_rejects_negative_schedule_value(self) -> None:
        with self.assertRaisesRegex(ValueError, "must be >= 0"):
            configure_guest_autostart(_host(), 100, enabled=True, start_delay=-1)


class TestStartStop(unittest.TestCase):
    @patch("lib.proxmox_manage._ssh_run")
    def test_start_skips_when_already_running(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed("status: running\n")
        start_container(_host(), 100)
        # Only the status query, no pct start.
        self.assertEqual(mock_run.call_count, 1)
        self.assertIn("pct status", mock_run.call_args_list[0][0][3])

    @patch("lib.proxmox_manage._ssh_run")
    def test_start_runs_pct_start_when_stopped(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed("status: stopped\n"),
            _completed(""),
        ]
        start_container(_host(), 100)
        self.assertEqual(mock_run.call_count, 2)
        self.assertIn("pct start 100", mock_run.call_args_list[1][0][3])

    @patch("lib.proxmox_manage._ssh_run")
    def test_start_raises_on_failure(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed("status: stopped\n"),
            _completed(stderr="boom", returncode=1),
        ]
        with self.assertRaises(ProxmoxManageError):
            start_container(_host(), 100)

    @patch("lib.proxmox_manage._ssh_run")
    def test_start_runs_qm_start_for_vm(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed(stderr="CT 100 does not exist", returncode=2),
            _completed("status: stopped\n"),
            _completed(""),
        ]
        start_container(_host(), 100)
        self.assertIn("qm start 100", mock_run.call_args_list[-1][0][3])

    @patch("lib.proxmox_manage._ssh_run")
    def test_stop_uses_shutdown_by_default(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed("status: running\n"),
            _completed(""),
        ]
        stop_container(_host(), 100)
        self.assertIn("pct shutdown 100", mock_run.call_args_list[1][0][3])

    @patch("lib.proxmox_manage._ssh_run")
    def test_stop_force_uses_pct_stop(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed("status: running\n"),
            _completed(""),
        ]
        stop_container(_host(), 100, force=True)
        self.assertIn("pct stop 100", mock_run.call_args_list[1][0][3])

    @patch("lib.proxmox_manage._ssh_run")
    def test_stop_skips_when_already_stopped(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed("status: stopped\n")
        stop_container(_host(), 100)
        self.assertEqual(mock_run.call_count, 1)

    @patch("lib.proxmox_manage._ssh_run")
    def test_stop_force_uses_qm_stop_for_vm(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed(stderr="CT 100 does not exist", returncode=2),
            _completed("status: running\n"),
            _completed(""),
        ]
        stop_container(_host(), 100, force=True)
        self.assertIn("qm stop 100", mock_run.call_args_list[-1][0][3])

    @patch("lib.proxmox_manage._ssh_run")
    def test_shutdown_passes_timeout(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed("status: running\n"),
            _completed(""),
        ]
        stop_container(_host(), 100, timeout=45)
        self.assertEqual(
            mock_run.call_args_list[-1].args[3],
            "pct shutdown 100 --timeout 45",
        )

    def test_shutdown_rejects_negative_timeout(self) -> None:
        with self.assertRaisesRegex(ValueError, "timeout must be >= 0"):
            stop_container(_host(), 100, timeout=-1)


class TestReboot(unittest.TestCase):
    @patch("lib.proxmox_manage._ssh_run")
    def test_reboots_running_container(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed("status: running\n"),
            _completed(""),
        ]

        reboot_guest(_host(), 100)

        self.assertEqual(mock_run.call_args_list[-1].args[3], "pct reboot 100")

    @patch("lib.proxmox_manage._ssh_run")
    def test_reboots_running_vm_with_timeout(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed(stderr="CT 100 does not exist", returncode=2),
            _completed("status: running\n"),
            _completed(""),
        ]

        reboot_guest(_host(), 100, timeout=30)

        self.assertEqual(
            mock_run.call_args_list[-1].args[3],
            "qm reboot 100 --timeout 30",
        )

    @patch("lib.proxmox_manage._ssh_run")
    def test_refuses_to_reboot_stopped_guest(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed("status: stopped\n")

        with self.assertRaisesRegex(ProxmoxManageError, "use the start command"):
            reboot_guest(_host(), 100)

        self.assertEqual(mock_run.call_count, 1)

    @patch("lib.proxmox_manage._ssh_run")
    def test_reboot_raises_on_command_failure(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed("status: running\n"),
            _completed(stderr="locked", returncode=1),
        ]

        with self.assertRaisesRegex(ProxmoxManageError, "pct reboot 100 failed"):
            reboot_guest(_host(), 100)

    def test_reboot_rejects_negative_timeout(self) -> None:
        with self.assertRaisesRegex(ValueError, "timeout must be >= 0"):
            reboot_guest(_host(), 100, timeout=-1)


class TestResume(unittest.TestCase):
    @patch("lib.proxmox_manage._ssh_run")
    def test_resumes_stopped_lxc_checkpoint(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [_completed("status: stopped\n"), _completed()]
        resume_guest(_host(), 100)
        self.assertEqual([call.args[3] for call in mock_run.call_args_list],
                         ["pct status 100", "pct resume 100"])

    @patch("lib.proxmox_manage._ssh_run")
    def test_stopped_lxc_reports_native_checkpoint_error(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed("status: stopped\n"),
            _completed(stderr="checkpoint directory not found", returncode=1),
        ]
        with self.assertRaisesRegex(ProxmoxManageError, "checkpoint directory not found"):
            resume_guest(_host(), 100)
        self.assertEqual(mock_run.call_count, 2)

    @patch("lib.proxmox_manage._ssh_run")
    def test_rejects_running_lxc(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed("status: running\n")
        with self.assertRaisesRegex(ProxmoxManageError, "already running"):
            resume_guest(_host(), 100)
        mock_run.assert_called_once()

    @patch("lib.proxmox_manage._ssh_run")
    def test_vm_state_guards_and_paused_resume(self, mock_run: MagicMock) -> None:
        for state in ("running", "stopped", "paused"):
            with self.subTest(state=state):
                mock_run.reset_mock()
                mock_run.side_effect = [
                    _completed(stderr="CT 100 does not exist", returncode=2),
                    _completed(f"status: {state}\n"), _completed(),
                ]
                if state == "stopped":
                    with self.assertRaisesRegex(ProxmoxManageError, "use the start command"):
                        resume_guest(_host(), 100)
                else:
                    resume_guest(_host(), 100)
                self.assertEqual(mock_run.call_count, 3 if state == "paused" else 2)
                if state == "paused":
                    self.assertEqual(mock_run.call_args.args[3], "qm resume 100")


class TestPowerTimeouts(unittest.TestCase):
    @patch("lib.proxmox_manage._ssh_run")
    def test_native_timeout_has_transport_headroom(self, mock_run: MagicMock) -> None:
        for tool in ("pct", "qm"):
            for operation in (stop_container, reboot_guest):
                for timeout, budget in ((0, 120), (300, 360)):
                    with self.subTest(tool=tool, operation=operation, timeout=timeout):
                        mock_run.reset_mock()
                        responses = [_completed("status: running\n"), _completed()]
                        if tool == "qm":
                            responses.insert(0, _completed(stderr="CT 100 does not exist", returncode=2))
                        mock_run.side_effect = responses
                        operation(_host(), 100, timeout=timeout)
                        action = "shutdown" if operation is stop_container else "reboot"
                        self.assertEqual(mock_run.call_args.args[3],
                                         f"{tool} {action} 100 --timeout {timeout}")
                        self.assertEqual(mock_run.call_args.kwargs["timeout"], budget)
                        self.assertTrue(all(call.kwargs["timeout"] == 120
                                            for call in mock_run.call_args_list[:-1]))

    @patch("lib.proxmox_manage._ssh_run")
    def test_forced_stop_does_not_inherit_graceful_timeout(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [_completed("status: running\n"), _completed()]
        stop_container(_host(), 100, force=True, timeout=300)
        self.assertEqual(mock_run.call_args.args[3], "pct stop 100")
        self.assertEqual(mock_run.call_args.kwargs["timeout"], 120)

    def setUp(self) -> None:
        # Avoid real SSH option filesystem setup, even on recovery paths.
        opts = patch("lib.proxmox_manage._ssh_opts", return_value=["-o", "BatchMode=no"])
        opts.start()
        self.addCleanup(opts.stop)
        builder = patch(
            "lib.proxmox_manage._proxmox_ssh_command",
            side_effect=lambda host, user, opts, cmd: ["ssh", *opts, f"{user}@{host}", cmd],
        )
        builder.start()
        self.addCleanup(builder.stop)

    @patch("lib.proxmox_manage.subprocess.run")
    @patch("lib.proxmox_manage._ssh_run")
    def test_timeout_observes_same_guest_once_without_replaying(
        self, mock_run: MagicMock, mock_observe: MagicMock,
    ) -> None:
        cases = (
            (start_container, "stopped", "start"),
            (stop_container, "running", "shutdown"),
            (reboot_guest, "running", "reboot"),
            (suspend_guest, "running", "suspend"),
            (resume_guest, "paused", "resume"),
        )
        for tool in ("pct", "qm"):
            for operation, initial, action in cases:
                with self.subTest(tool=tool, action=action):
                    mock_run.reset_mock()
                    mock_observe.reset_mock()
                    responses = [_completed(f"status: {initial}\n"),
                                 subprocess.TimeoutExpired("ssh", 120)]
                    if tool == "qm":
                        responses.insert(0, _completed(stderr="CT 100 does not exist", returncode=2))
                    mock_run.side_effect = responses
                    mock_observe.return_value = _completed("status: running\n")
                    with self.assertRaisesRegex(ProxmoxManageError,
                                                "observed state: running.*outcome is uncertain"):
                        operation(_host(), 100)
                    self.assertEqual(mock_run.call_count, len(responses))
                    self.assertEqual(mock_run.call_args.args[3], f"{tool} {action} 100")
                    mock_observe.assert_called_once()
                    self.assertEqual(mock_observe.call_args.args[0][-1], f"{tool} status 100")
                    self.assertEqual(mock_observe.call_args.args[0][1:3], ["-o", "BatchMode=yes"])
                    self.assertEqual(mock_observe.call_args.kwargs["timeout"], 30)

    @patch("lib.proxmox_manage.subprocess.run")
    @patch("lib.proxmox_manage._ssh_run")
    def test_failed_observation_preserves_uncertainty(
        self, mock_run: MagicMock, mock_observe: MagicMock,
    ) -> None:
        for failure in (_completed(returncode=255), OSError("offline"),
                        subprocess.TimeoutExpired("ssh", 30)):
            with self.subTest(failure=failure):
                mock_run.reset_mock()
                mock_observe.reset_mock()
                mock_run.side_effect = [_completed("status: running\n"),
                                        subprocess.TimeoutExpired("ssh", 120)]
                mock_observe.side_effect = [failure]
                with self.assertRaisesRegex(ProxmoxManageError, "observed state: unavailable"):
                    stop_container(_host(), 100)
                self.assertEqual(mock_run.call_count, 2)
                mock_observe.assert_called_once()

    @patch("lib.proxmox_manage.subprocess.run")
    @patch("lib.proxmox_manage._ssh_run")
    def test_uncertain_shutdown_aborts_destroy_even_if_observed_stopped(
        self, mock_run: MagicMock, mock_observe: MagicMock,
    ) -> None:
        mock_run.side_effect = [_completed("status: running\n"),
                                subprocess.TimeoutExpired("ssh", 120)]
        mock_observe.return_value = _completed("status: stopped\n")
        with self.assertRaisesRegex(ProxmoxManageError, "observed state: stopped"):
            destroy_container(_host(), 100)
        self.assertEqual([call.args[3] for call in mock_run.call_args_list],
                         ["pct status 100", "pct shutdown 100"])
        mock_observe.assert_called_once()


class TestDestroy(unittest.TestCase):
    @patch("lib.proxmox_manage._ssh_run")
    def test_destroy_stops_running_container_first(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed("status: running\n"),  # initial status
            _completed(""),                    # shutdown
            _completed(""),                    # destroy
        ]
        destroy_container(_host(), 100)
        executed = [call.args[3] for call in mock_run.call_args_list]
        self.assertIn("pct shutdown 100", executed)
        self.assertEqual(executed[-1], "pct destroy 100 --purge")

    @patch("lib.proxmox_manage._ssh_run")
    def test_destroy_no_purge_omits_flag(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed("status: stopped\n"),
            _completed(""),
        ]
        destroy_container(_host(), 100, purge=False)
        self.assertEqual(mock_run.call_args_list[-1].args[3], "pct destroy 100")

    @patch("lib.proxmox_manage._ssh_run")
    def test_destroy_force_adds_force_flag(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed("status: stopped\n"),
            _completed(""),
        ]
        destroy_container(_host(), 100, force=True)
        last = mock_run.call_args_list[-1].args[3]
        self.assertIn("--force", last)
        self.assertIn("--purge", last)

    @patch("lib.proxmox_manage._ssh_run")
    def test_destroy_raises_on_pct_failure(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed("status: stopped\n"),
            _completed(stderr="locked", returncode=1),
        ]
        with self.assertRaises(ProxmoxManageError):
            destroy_container(_host(), 100)

    @patch("lib.proxmox_manage._ssh_run")
    def test_destroy_vm_uses_qm_destroy(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed(stderr="CT 100 does not exist", returncode=2),
            _completed("status: stopped\n"),
            _completed(""),
        ]
        destroy_container(_host(), 100)
        self.assertEqual(mock_run.call_args.args[3], "qm destroy 100 --purge 1")

    @patch("lib.proxmox_manage._ssh_run")
    def test_destroy_paused_vm_respects_requested_stop_mode(self, mock_run: MagicMock) -> None:
        initial = [_completed(stderr="CT 100 does not exist", returncode=2), _completed("status: paused\n")]
        mock_run.side_effect = [*initial, _completed(stderr="VM is paused - cannot shutdown", returncode=1)]
        with self.assertRaisesRegex(ProxmoxManageError, "cannot shutdown"):
            destroy_container(_host(), 100)
        self.assertEqual([call.args[3] for call in mock_run.call_args_list],
                         ["pct status 100", "qm status 100", "qm shutdown 100"])

        mock_run.reset_mock()
        mock_run.side_effect = [*initial, _completed(), _completed()]
        destroy_container(_host(), 100, force=True)
        self.assertEqual([call.args[3] for call in mock_run.call_args_list],
                         ["pct status 100", "qm status 100", "qm stop 100", "qm destroy 100 --purge 1"])

    @patch("lib.proxmox_manage._ssh_run")
    def test_destroy_fails_closed_when_status_cannot_be_read(
        self, mock_run: MagicMock
    ) -> None:
        mock_run.return_value = _completed(
            stderr="ssh: connect to host 10.0.0.10 port 22: Network is unreachable",
            returncode=255,
        )

        with self.assertRaisesRegex(ProxmoxManageError, "pct status 100 failed"):
            destroy_container(_host(), 100)

        mock_run.assert_called_once()


class TestWebhookNotifications(unittest.TestCase):
    def test_builds_native_pvesh_endpoint_and_matcher_commands(self) -> None:
        commands = _build_webhook_notification_commands(
            ProxmoxWebhookNotificationConfig(
                endpoint_name="basaltwater-webhook",
                matcher_name="basaltwater-system",
                url="https://notify.example/hook",
                severities=["warning", "error"],
            )
        )
        self.assertEqual(len(commands), 2)
        self.assertIn("/cluster/notifications/endpoints/webhook", commands[0])
        self.assertIn("--url https://notify.example/hook", commands[0])
        self.assertIn("--method post", commands[0])
        self.assertIn("name=Content-Type,value=", commands[0])
        encoded_body = commands[0].split("--body ", 1)[1].split(" ", 1)[0]
        body = base64.b64decode(encoded_body).decode("utf-8")
        self.assertIn('"job": "proxmox"', body)
        self.assertIn("/cluster/notifications/matchers", commands[1])
        self.assertIn("--target basaltwater-webhook", commands[1])
        self.assertIn("--match-severity warning", commands[1])
        self.assertIn("--match-severity error", commands[1])

    @patch("lib.proxmox_manage._ssh_run")
    def test_install_webhook_notifications_runs_endpoint_and_matcher(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed("")
        config = install_webhook_notifications(
            _host(),
            "https://notify.example/hook?token=secret",
            endpoint_name="it-webhook",
            matcher_name="it-system",
            severities=["error"],
        )
        self.assertEqual(config.endpoint_name, "it-webhook")
        self.assertEqual(config.matcher_name, "it-system")
        self.assertEqual(mock_run.call_count, 2)
        endpoint_call = mock_run.call_args_list[0]
        self.assertIn("https://notify.example/hook?token=secret", endpoint_call.args[3])
        self.assertNotIn("token=secret", endpoint_call.kwargs["log_cmd"])
        self.assertIn("<redacted-query>", endpoint_call.kwargs["log_cmd"])
        matcher_call = mock_run.call_args_list[1]
        self.assertIn("--match-severity error", matcher_call.args[3])

    @patch("lib.proxmox_manage._ssh_run")
    def test_install_webhook_notifications_can_send_test(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed("")
        install_webhook_notifications(
            _host(),
            "https://notify.example/hook",
            send_test=True,
        )
        self.assertEqual(mock_run.call_count, 3)
        self.assertIn(
            f"/cluster/notifications/targets/{DEFAULT_NOTIFICATION_ENDPOINT}/test",
            mock_run.call_args_list[-1].args[3],
        )

    @patch("lib.proxmox_manage._ssh_run")
    def test_send_webhook_test_notification(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed("")
        send_webhook_test_notification(_host(), "it-webhook")
        self.assertIn(
            "/cluster/notifications/targets/it-webhook/test",
            mock_run.call_args.args[3],
        )

    @patch("lib.proxmox_manage._ssh_run")
    def test_install_webhook_notifications_raises_on_pvesh_failure(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed(stderr="bad endpoint", returncode=1)
        with self.assertRaises(ProxmoxManageError):
            install_webhook_notifications(_host(), "https://notify.example/hook")

    def test_install_webhook_notifications_validates_url_and_names(self) -> None:
        with self.assertRaisesRegex(ValueError, "Invalid webhook URL"):
            install_webhook_notifications(_host(), "not-a-url", dry_run=True)
        with self.assertRaisesRegex(ValueError, "endpoint name"):
            install_webhook_notifications(
                _host(), "https://notify.example/hook", endpoint_name="1bad", dry_run=True
            )
        with self.assertRaisesRegex(ValueError, "severities"):
            install_webhook_notifications(
                _host(), "https://notify.example/hook", severities=["critical"], dry_run=True
            )


class TestHealthCheck(unittest.TestCase):
    @patch("lib.proxmox_manage._ssh_run")
    def test_running_container_with_passing_probes_is_healthy(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed("status: running\n"),
            _completed("net0: name=eth0,bridge=vmbr0,ip=10.0.0.50/24,gw=10.0.0.1\n"),
            _completed("OK\n"),
            _completed("OK\n"),
        ]
        report = health_check(_host(), 100)
        self.assertEqual(report.status, "running")
        self.assertEqual(report.ip, "10.0.0.50")
        self.assertTrue(report.pingable)
        self.assertTrue(report.ssh_open)
        self.assertTrue(report.healthy)

    @patch("lib.proxmox_manage._ssh_run")
    def test_failed_ping_is_unhealthy(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed("status: running\n"),
            _completed("net0: name=eth0,bridge=vmbr0,ip=10.0.0.50/24\n"),
            _completed("FAIL\n"),
            _completed("OK\n"),
        ]
        report = health_check(_host(), 100)
        self.assertFalse(report.pingable)
        self.assertFalse(report.healthy)

    @patch("lib.proxmox_manage._ssh_run")
    def test_stopped_container_is_unhealthy(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed("status: stopped\n"),
            _completed("net0: name=eth0,bridge=vmbr0,ip=10.0.0.50/24\n"),
        ]
        report = health_check(_host(), 100)
        self.assertEqual(report.status, "stopped")
        self.assertFalse(report.healthy)
        self.assertTrue(any("not running" in n for n in report.notes))

    @patch("lib.proxmox_manage._ssh_run")
    def test_no_ip_short_circuits(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed("status: running\n"),
            _completed(""),  # no net0
        ]
        report = health_check(_host(), 100)
        self.assertIsNone(report.ip)
        self.assertFalse(report.healthy)
        self.assertTrue(any("No IPv4" in n for n in report.notes))

    @patch("lib.proxmox_manage._ssh_run")
    def test_status_failure_short_circuits(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed(stderr="bad vmid", returncode=2)
        report = health_check(_host(), 100)
        self.assertEqual(report.status, "unknown")
        self.assertFalse(report.healthy)
        self.assertTrue(report.notes)

    @patch("lib.proxmox_manage._ssh_run")
    def test_skip_ssh_probe(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed("status: running\n"),
            _completed("net0: name=eth0,bridge=vmbr0,ip=10.0.0.50/24\n"),
            _completed("OK\n"),
        ]
        report = health_check(_host(), 100, probe_ssh=False)
        self.assertIsNone(report.ssh_open)
        self.assertTrue(report.healthy)

    @patch("lib.proxmox_manage._ssh_run")
    def test_vm_health_sets_guest_type(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed(stderr="CT 100 does not exist", returncode=2),
            _completed("status: running\n"),
            _completed(stderr="CT 100 does not exist", returncode=2),
            _completed("ipconfig0: ip=10.0.0.60/24,gw=10.0.0.1\n"),
            _completed("OK\n"),
            _completed("OK\n"),
        ]
        report = health_check(_host(), 100)
        self.assertEqual(report.guest_type, "vm")
        self.assertTrue(report.healthy)


class TestGetContainerConfig(unittest.TestCase):
    @patch("lib.proxmox_manage._ssh_run")
    def test_parses_key_value_output(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed(
            "arch: amd64\ncores: 2\nmemory: 2048\nhostname: mybox\n"
        )
        config = get_container_config(_host(), 100)
        self.assertEqual(config["arch"], "amd64")
        self.assertEqual(config["cores"], "2")
        self.assertEqual(config["memory"], "2048")
        self.assertEqual(config["hostname"], "mybox")

    @patch("lib.proxmox_manage._ssh_run")
    def test_skips_comment_lines(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed(
            "# generated by pct\ncores: 4\n"
        )
        config = get_container_config(_host(), 100)
        self.assertNotIn("# generated by pct", config)
        self.assertEqual(config["cores"], "4")

    @patch("lib.proxmox_manage._ssh_run")
    def test_raises_on_failure(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed(stderr="no such container", returncode=1)
        with self.assertRaises(ProxmoxManageError):
            get_container_config(_host(), 999)

    @patch("lib.proxmox_manage._ssh_run")
    def test_dry_run_returns_empty(self, mock_run: MagicMock) -> None:
        result = get_container_config(_host(), 100, dry_run=True)
        self.assertEqual(result, {})
        mock_run.assert_not_called()

    @patch("lib.proxmox_manage._ssh_run")
    def test_falls_back_to_qm_config(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed(stderr="CT 999 does not exist", returncode=2),
            _completed("cores: 4\nmemory: 4096\n"),
        ]
        config = get_container_config(_host(), 999)
        self.assertEqual(config["cores"], "4")


class TestGetContainerPending(unittest.TestCase):
    @patch("lib.proxmox_manage._ssh_run")
    def test_parses_pending_output(self, mock_run: MagicMock) -> None:
        # PVE::GuestHelpers::format_pending emits current rows even when no
        # changes exist, and includes the old value in deletion records.
        fixture = (
            "cur arch: amd64\n"
            "cur cores: 2\nnew cores: 4\n"
            "new memory: 8192\n"
            "new description: notes: with a colon\n"
            "new searchdomain: \n"
            "del net1: name=eth1,bridge=vmbr0\n"
        )
        for tool in ("pct", "qm"):
            with self.subTest(tool=tool):
                mock_run.reset_mock()
                mock_run.side_effect = (
                    [_completed(fixture)] if tool == "pct" else [
                        _completed(stderr="CT 100 does not exist", returncode=2),
                        _completed(fixture),
                    ]
                )
                self.assertEqual(get_container_pending(_host(), 100), {
                    "cores": "4", "memory": "8192", "net1": "<deleted>",
                    "description": "notes: with a colon", "searchdomain": "",
                })
                self.assertEqual(mock_run.call_args.args[3], f"{tool} pending 100")

    @patch("lib.proxmox_manage._ssh_run")
    def test_unchanged_native_config_has_no_pending_changes(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed(
            "cur arch: amd64\ncur cores: 2\ncur net0: name=eth0,bridge=vmbr0\n"
        )
        self.assertEqual(get_container_pending(_host(), 100), {})

    @patch("lib.proxmox_manage._ssh_run")
    def test_raises_on_failure(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed(returncode=1)
        with self.assertRaises(ProxmoxManageError):
            get_container_pending(_host(), 100)

    @patch("lib.proxmox_manage._ssh_run")
    def test_dry_run_returns_empty(self, mock_run: MagicMock) -> None:
        result = get_container_pending(_host(), 100, dry_run=True)
        self.assertEqual(result, {})
        mock_run.assert_not_called()

    @patch("lib.proxmox_manage._ssh_run")
    def test_falls_back_to_qm_pending(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed(stderr="CT 100 does not exist", returncode=2),
            _completed("cur cores: 4\nnew cores: 8\n"),
        ]
        pending = get_container_pending(_host(), 100)
        self.assertEqual(pending["cores"], "8")


class TestReconfigureContainer(unittest.TestCase):
    @patch("lib.proxmox_manage._ssh_run")
    def test_builds_pct_set_command(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed()
        reconfigure_container(_host(), 100, {"cores": "4", "memory": "2048"})
        self.assertTrue(mock_run.called)
        cmd = mock_run.call_args[0][3]
        self.assertIn("pct", cmd)
        self.assertIn("set", cmd)
        self.assertIn("100", cmd)
        self.assertIn("--cores", cmd)
        self.assertIn("4", cmd)

    @patch("lib.proxmox_manage._ssh_run")
    def test_no_options_is_noop(self, mock_run: MagicMock) -> None:
        reconfigure_container(_host(), 100, {})
        mock_run.assert_not_called()

    def test_invalid_option_name_raises(self) -> None:
        with self.assertRaises(ValueError):
            reconfigure_container(_host(), 100, {"INVALID!": "val"})

    @patch("lib.proxmox_manage._ssh_run")
    def test_raises_on_remote_failure(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed("status: running\n"),
            _completed(returncode=1, stderr="error"),
        ]
        with self.assertRaisesRegex(ProxmoxManageError, "pct set 100 failed"):
            reconfigure_container(_host(), 100, {"cores": "4"})
        self.assertEqual(mock_run.call_count, 2)

    @patch("lib.proxmox_manage._ssh_run")
    def test_dry_run_passes_through(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed("status: running\n"),
            _completed(),
        ]
        reconfigure_container(_host(), 100, {"cores": "2"}, dry_run=True)
        _, kwargs = mock_run.call_args
        self.assertTrue(kwargs.get("dry_run"))

    @patch("lib.proxmox_manage._ssh_run")
    def test_vm_uses_qm_set(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed(stderr="CT 100 does not exist", returncode=2),
            _completed("status: running\n"),
            _completed(),
        ]
        reconfigure_container(_host(), 100, {"balloon": "1024"})
        self.assertEqual(
            [call.args[3] for call in mock_run.call_args_list],
            ["pct status 100", "qm status 100", "qm set 100 --balloon 1024"],
        )


class TestModifyContainer(unittest.TestCase):
    @patch("lib.proxmox_manage._ssh_run")
    def test_set_cores(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed()
        modify_container(_host(), 100, cores=4)
        cmd = mock_run.call_args[0][3]
        self.assertIn("--cores", cmd)
        self.assertIn("4", cmd)
        self.assertNotIn("--memory", cmd)

    @patch("lib.proxmox_manage._ssh_run")
    def test_set_memory(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed()
        modify_container(_host(), 100, memory_mb=4096)
        cmd = mock_run.call_args[0][3]
        self.assertIn("--memory", cmd)
        self.assertIn("4096", cmd)

    @patch("lib.proxmox_manage._ssh_run")
    def test_set_both(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed()
        modify_container(_host(), 100, cores=2, memory_mb=1024)
        cmd = mock_run.call_args[0][3]
        self.assertIn("--cores", cmd)
        self.assertIn("--memory", cmd)

    def test_neither_raises(self) -> None:
        with self.assertRaises(ValueError):
            modify_container(_host(), 100)

    def test_invalid_cores_raises(self) -> None:
        with self.assertRaises(ValueError):
            modify_container(_host(), 100, cores=0)

    def test_invalid_memory_raises(self) -> None:
        with self.assertRaises(ValueError):
            modify_container(_host(), 100, memory_mb=8)


class TestResizeContainerDisk(unittest.TestCase):
    UPID = "UPID:pve1:00001234:00005678:12345678:resize:100:root@pam:"

    def setUp(self) -> None:
        opts = patch("lib.proxmox_manage._ssh_opts", return_value=["-o", "BatchMode=no"])
        opts.start()
        self.addCleanup(opts.stop)

    def vm_results(self, *, exitstatus: str = "OK") -> list[subprocess.CompletedProcess]:
        return [
            _completed(stderr="CT 100 does not exist", returncode=2),
            _completed("status: running\n"),
            _completed("size of disk updated\n" + json.dumps(self.UPID) + "\n"),
            _completed(json.dumps({
                "upid": self.UPID, "status": "stopped", "exitstatus": exitstatus,
            })),
        ]

    @patch("lib.proxmox_manage._ssh_run")
    def test_builds_pct_resize_command(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed()
        resize_container_disk(_host(), 100, "rootfs", "20G")
        cmd = mock_run.call_args[0][3]
        self.assertIn("pct", cmd)
        self.assertIn("resize", cmd)
        self.assertIn("100", cmd)
        self.assertIn("rootfs", cmd)
        self.assertIn("20G", cmd)

    def test_invalid_size_format_raises(self) -> None:
        with self.assertRaises(ValueError):
            resize_container_disk(_host(), 100, "rootfs", "20GB")

    def test_invalid_volume_name_raises(self) -> None:
        with self.assertRaises(ValueError):
            resize_container_disk(_host(), 100, "ROOT FS!", "20G")

    @patch("lib.proxmox_manage._ssh_run")
    def test_raises_on_remote_failure(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed("status: running\n"),
            _completed(returncode=1, stderr="can't shrink"),
        ]
        with self.assertRaisesRegex(ProxmoxManageError, "pct resize 100 rootfs 20G failed"):
            resize_container_disk(_host(), 100, "rootfs", "20G")
        self.assertEqual(mock_run.call_count, 2)

    @patch("lib.proxmox_manage._ssh_run")
    def test_dry_run_passes_through(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed("status: running\n"),
            _completed(),
        ]
        resize_container_disk(_host(), 100, "rootfs", "20G", dry_run=True)
        _, kwargs = mock_run.call_args
        self.assertTrue(kwargs.get("dry_run"))

    @patch("lib.proxmox_manage._ssh_run")
    def test_vm_verifies_native_resize_task(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = self.vm_results()
        resize_container_disk(_host(), 100, "scsi0", "20G")
        self.assertEqual(
            [call.args[3] for call in mock_run.call_args_list],
            ["pct status 100", "qm status 100",
             "timeout --kill-after=10s 3600s pvesh set /nodes/localhost/qemu/100/resize "
             "--disk scsi0 --size 20G --output-format json",
             f"timeout --kill-after=10s 30s pvesh get /nodes/localhost/tasks/{self.UPID}/status "
             "--output-format json"],
        )
        self.assertEqual(mock_run.call_args_list[2].kwargs["timeout"], 3660)
        self.assertEqual(mock_run.call_args_list[3].kwargs["timeout"], 50)
        # Reuse the selected SSH authentication options, including interactive
        # prompts; the remote watchdog starts only after authentication.
        self.assertEqual(mock_run.call_args_list[2].args[2], ["-o", "BatchMode=no"])

    @patch("lib.proxmox_manage._ssh_run")
    def test_zero_exit_with_worker_failure_is_an_error(self, mock_run: MagicMock) -> None:
        responses = self.vm_results(exitstatus="shrinking disks is not supported")
        responses[2] = _completed(
            json.dumps(self.UPID) + "\n", stderr="shrinking disks is not supported\n"
        )
        mock_run.side_effect = responses
        with self.assertRaisesRegex(ProxmoxManageError, "failed: task .*shrinking disks"):
            resize_container_disk(_host(), 100, "scsi0", "20G")
        self.assertEqual(mock_run.call_count, 4)

    @patch("lib.proxmox_manage._ssh_run")
    def test_unverifiable_task_never_reports_success_or_replays(self, mock_run: MagicMock) -> None:
        statuses = [
            _completed("not json"), _completed("[]"),
            _completed(json.dumps({"upid": self.UPID, "status": "running"})),
            _completed(json.dumps({"upid": self.UPID, "status": "stopped"})),
            _completed(json.dumps({"upid": "other", "status": "stopped", "exitstatus": "OK"})),
            _completed(stderr="connection lost", returncode=255),
            subprocess.TimeoutExpired("ssh", 50), OSError("connection lost"),
        ]
        for status in statuses:
            with self.subTest(status=status):
                mock_run.reset_mock()
                mock_run.side_effect = [*self.vm_results()[:3], status]
                with self.assertRaisesRegex(ProxmoxManageError, "completion is uncertain.*task"):
                    resize_container_disk(_host(), 100, "scsi0", "20G")
                self.assertEqual(mock_run.call_count, 4)

    @patch("lib.proxmox_manage._ssh_run")
    def test_missing_or_invalid_upid_fails_closed(self, mock_run: MagicMock) -> None:
        for output in ("", "TASK ERROR: cannot shrink\n", '"UPID:invalid:"',
                       json.dumps(self.UPID.replace(":100:", ":200:")), "{}"):
            with self.subTest(output=output):
                mock_run.reset_mock()
                mock_run.side_effect = [*self.vm_results()[:2], _completed(output)]
                with self.assertRaisesRegex(ProxmoxManageError, "no valid native task ID"):
                    resize_container_disk(_host(), 100, "scsi0", "20G")
                self.assertEqual(mock_run.call_count, 3)

    @patch("lib.proxmox_manage._ssh_run")
    def test_transport_and_watchdog_failure_never_replay(self, mock_run: MagicMock) -> None:
        failures = [
            subprocess.TimeoutExpired("ssh", 3660), OSError("connection lost"),
            _completed(stderr="connection lost", returncode=255),
            _completed(returncode=124), _completed(returncode=137),
        ]
        for tool in ("pct", "qm"):
            for failure in failures:
                with self.subTest(tool=tool, failure=failure):
                    mock_run.reset_mock()
                    before = [_completed("status: running\n")]
                    if tool == "qm":
                        before.insert(0, _completed(stderr="CT 100 does not exist", returncode=2))
                    mock_run.side_effect = [*before, failure]
                    with self.assertRaisesRegex(ProxmoxManageError, "uncertain.*not replayed"):
                        resize_container_disk(_host(), 100, "scsi0", "20G")
                    self.assertEqual(mock_run.call_count, len(before) + 1)

    @patch("lib.proxmox_manage._ssh_run")
    def test_lowercase_sizes_are_normalized_for_both_guest_types(self, mock_run: MagicMock) -> None:
        for tool in ("pct", "qm"):
            for suffix in "kmgt":
                with self.subTest(tool=tool, suffix=suffix):
                    mock_run.reset_mock()
                    mock_run.side_effect = (
                        self.vm_results() if tool == "qm" else [_completed(), _completed()]
                    )
                    resize_container_disk(_host(), 100, "scsi0", f"20{suffix}")
                    command = mock_run.call_args_list[2 if tool == "qm" else 1].args[3]
                    self.assertIn(f"20{suffix.upper()}", command)
                    self.assertNotIn(f"20{suffix}", command)

    @patch("lib.proxmox_manage._ssh_run")
    def test_invalid_sizes_fail_before_ssh(self, mock_run: MagicMock) -> None:
        for size in ("0G", "00g", "20G\n", "20GB", "+20G", "1.5G", "２０G"):
            with self.subTest(size=size), self.assertRaises(ValueError):
                resize_container_disk(_host(), 100, "rootfs", size)
        mock_run.assert_not_called()


class TestGuestUpdateRouting(unittest.TestCase):
    @patch("lib.proxmox_manage._ssh_run")
    def test_status_failure_prevents_updates(self, mock_run: MagicMock) -> None:
        operations = (
            lambda: reconfigure_container(_host(), 100, {"balloon": "1024"}),
            lambda: resize_container_disk(_host(), 100, "scsi0", "20G"),
        )
        for operation in operations:
            with self.subTest(operation=operation):
                mock_run.reset_mock()
                mock_run.return_value = _completed(stderr="permission denied", returncode=1)
                with self.assertRaisesRegex(ProxmoxManageError, "pct status 100 failed"):
                    operation()
                mock_run.assert_called_once()
                self.assertEqual(mock_run.call_args.args[3], "pct status 100")

    @patch("lib.proxmox_manage._ssh_run")
    def test_vm_update_failure_does_not_retry_another_tool(self, mock_run: MagicMock) -> None:
        operations = (
            (lambda: reconfigure_container(_host(), 100, {"balloon": "1024"}), "set"),
            (lambda: resize_container_disk(_host(), 100, "scsi0", "20G"), "resize"),
        )
        for operation, action in operations:
            with self.subTest(action=action):
                mock_run.reset_mock()
                mock_run.side_effect = [
                    _completed(stderr="CT 100 does not exist", returncode=2),
                    _completed("status: stopped\n"),
                    _completed(stderr="volume not found", returncode=1),
                ]
                with self.assertRaisesRegex(ProxmoxManageError, f"qm {action} 100"):
                    operation()
                self.assertEqual(mock_run.call_count, 3)

    @patch("lib.proxmox_manage._ssh_run")
    def test_resize_dry_run_does_not_probe_guest_status(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed()
        resize_container_disk(_host(), 100, "scsi0", "20G", dry_run=True)
        mock_run.assert_called_once()
        self.assertTrue(mock_run.call_args.kwargs["dry_run"])
        self.assertEqual(mock_run.call_args.args[3], "pct resize 100 scsi0 20G")
        self.assertIn("pvesh set /nodes/localhost/qemu/100/resize",
                      mock_run.call_args.kwargs["log_cmd"])


class TestParseListsnapshot(unittest.TestCase):
    @patch("lib.proxmox_manage._ssh_run")
    def test_native_nested_qemu_and_lxc_trees(self, mock_run: MagicMock) -> None:
        # GuestHelpers::print_snapshot_tree emits `-> on every row, with one
        # extra leading space per descendant; current may be between branches.
        fixtures = {
            "pct": (
                "`-> baseline                   2026-10-20 08:00:00     no-description\n"
                " `-> before_upgrade            2026-10-21 09:10:11     before upgrade\n"
                "  `-> current                                          You are here!\n"
                " `-> alternate                 2026-10-21 10:00:00     other branch\n"
            ),
            "qm": (
                "`-> baseline                   2026-10-20 08:00:00     with RAM\n"
                " `-> before_upgrade            2026-10-21 09:10:11     before upgrade\n"
                "  `-> current                                          You are here!\n"
                "`-> alternate                  2026-10-21 10:00:00     other root\n"
            ),
        }
        for tool, output in fixtures.items():
            with self.subTest(tool=tool):
                mock_run.reset_mock()
                responses = [_completed(output)]
                if tool == "qm":
                    responses.insert(0, _completed(stderr="CT 100 does not exist", returncode=2))
                mock_run.side_effect = responses
                snapshots = list_snapshots(_host(), 100)
                self.assertEqual([snap.name for snap in snapshots],
                                 ["alternate", "baseline", "before_upgrade", "current"])
                self.assertEqual([snap.name for snap in snapshots if snap.is_current], ["current"])
                self.assertEqual(snapshots[2].description, "2026-10-21 09:10:11     before upgrade")
                self.assertEqual(snapshots[3].description, "You are here!")
                self.assertEqual(mock_run.call_args.args[3], f"{tool} listsnapshot 100")

    def test_parses_pct_format(self) -> None:
        out = (
            "-> current (no snapshot)\n"
            "   snap1 (2024-01-01 12:00:00)\n"
            "   snap2 before-upgrade\n"
        )
        snaps = _parse_listsnapshot(out)
        names = [s.name for s in snaps]
        self.assertIn("snap1", names)
        self.assertIn("snap2", names)

    def test_marks_current_entry(self) -> None:
        out = "-> current\n   snap1\n"
        snaps = _parse_listsnapshot(out)
        current = [s for s in snaps if s.is_current]
        self.assertEqual(len(current), 1)
        self.assertEqual(current[0].name, "current")

    def test_empty_output(self) -> None:
        self.assertEqual(_parse_listsnapshot(""), [])

    def test_skips_header_line(self) -> None:
        out = "snapname parent state description\nsnap1\n"
        snaps = _parse_listsnapshot(out)
        names = [s.name for s in snaps]
        self.assertNotIn("snapname", names)
        self.assertIn("snap1", names)


class TestSnapshotGuest(unittest.TestCase):
    @patch("lib.proxmox_manage._ssh_run")
    def test_creates_pct_snapshot(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [_completed("status: stopped\n"), _completed()]
        snapshot_guest(_host(), 100, "snap1")
        cmd = mock_run.call_args[0][3]
        self.assertIn("pct", cmd)
        self.assertIn("snapshot", cmd)
        self.assertIn("100", cmd)
        self.assertIn("snap1", cmd)

    @patch("lib.proxmox_manage._ssh_run")
    def test_includes_description(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [_completed("status: stopped\n"), _completed()]
        snapshot_guest(_host(), 100, "snap1", description="before upgrade")
        cmd = mock_run.call_args[0][3]
        self.assertIn("--description", cmd)
        self.assertIn("before upgrade", cmd)

    @patch("lib.proxmox_manage._ssh_run")
    def test_vm_uses_qm_snapshot(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed(stderr="CT 100 does not exist", returncode=2),
            _completed("status: stopped\n"),
            _completed(),
        ]
        snapshot_guest(_host(), 100, "snap1")
        self.assertEqual([call.args[3] for call in mock_run.call_args_list],
                         ["pct status 100", "qm status 100", "qm snapshot 100 snap1"])

    def test_invalid_name_raises(self) -> None:
        with self.assertRaises(ValueError):
            snapshot_guest(_host(), 100, "bad name!")

    @patch("lib.proxmox_manage._ssh_run")
    def test_raises_on_remote_failure(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [_completed("status: stopped\n"), _completed(returncode=1, stderr="disk not found")]
        with self.assertRaises(ProxmoxManageError):
            snapshot_guest(_host(), 100, "snap1")


class TestRollbackGuest(unittest.TestCase):
    @patch("lib.proxmox_manage._ssh_run")
    def test_builds_pct_rollback_command(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [_completed("status: stopped\n"), _completed()]
        rollback_guest(_host(), 100, "snap1")
        cmd = mock_run.call_args[0][3]
        self.assertIn("pct", cmd)
        self.assertIn("rollback", cmd)
        self.assertIn("snap1", cmd)

    def test_invalid_name_raises(self) -> None:
        with self.assertRaises(ValueError):
            rollback_guest(_host(), 100, "bad-name!")

    @patch("lib.proxmox_manage._ssh_run")
    def test_raises_on_remote_failure(self, mock_run: MagicMock) -> None:
        for operation, action in ((rollback_guest, "rollback"), (delete_snapshot, "delsnapshot")):
            with self.subTest(action=action):
                mock_run.reset_mock()
                mock_run.side_effect = [_completed("status: stopped\n"),
                                        _completed(stderr="snapshot 'snap1' does not exist", returncode=255)]
                with self.assertRaisesRegex(ProxmoxManageError, "snapshot 'snap1' does not exist"):
                    operation(_host(), 100, "snap1")
                self.assertEqual([call.args[3] for call in mock_run.call_args_list],
                                 ["pct status 100", f"pct {action} 100 snap1"])


class TestDeleteSnapshot(unittest.TestCase):
    @patch("lib.proxmox_manage._ssh_run")
    def test_builds_pct_delsnapshot_command(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [_completed("status: stopped\n"), _completed()]
        delete_snapshot(_host(), 100, "snap1")
        cmd = mock_run.call_args[0][3]
        self.assertIn("pct", cmd)
        self.assertIn("delsnapshot", cmd)
        self.assertIn("snap1", cmd)

    def test_invalid_name_raises(self) -> None:
        with self.assertRaises(ValueError):
            delete_snapshot(_host(), 100, "bad name!")


class TestListSnapshots(unittest.TestCase):
    @patch("lib.proxmox_manage._ssh_run")
    def test_returns_parsed_list(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed(stdout="snap1\nsnap2\n")
        snaps = list_snapshots(_host(), 100)
        self.assertEqual([s.name for s in snaps], ["snap1", "snap2"])

    def test_dry_run_returns_empty(self) -> None:
        snaps = list_snapshots(_host(), 100, dry_run=True)
        self.assertEqual(snaps, [])

    @patch("lib.proxmox_manage._ssh_run")
    def test_raises_on_failure(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed(returncode=1, stderr="error")
        with self.assertRaises(ProxmoxManageError):
            list_snapshots(_host(), 100)


class TestUnlockGuest(unittest.TestCase):
    @patch("lib.proxmox_manage._ssh_run")
    def test_builds_pct_unlock_command(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [_completed("status: stopped\n"), _completed()]
        unlock_guest(_host(), 100)
        cmd = mock_run.call_args[0][3]
        self.assertIn("pct", cmd)
        self.assertIn("unlock", cmd)
        self.assertIn("100", cmd)

    @patch("lib.proxmox_manage._ssh_run")
    def test_vm_uses_qm_unlock(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _completed(stderr="CT 100 does not exist", returncode=2),
            _completed("status: stopped\n"),
            _completed(),
        ]
        unlock_guest(_host(), 100)
        self.assertIn("qm", mock_run.call_args[0][3])
        self.assertIn("unlock", mock_run.call_args[0][3])

    @patch("lib.proxmox_manage._ssh_run")
    def test_raises_on_failure(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [_completed("status: stopped\n"), _completed(returncode=1, stderr="no lock")]
        with self.assertRaisesRegex(ProxmoxManageError, "pct unlock 100 failed.*no lock"):
            unlock_guest(_host(), 100)


class TestDryRunGuestRouting(unittest.TestCase):
    @patch("lib.proxmox_manage._ssh_run")
    def test_reconfigure_dry_run_does_not_probe_guest_status(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _completed()

        reconfigure_container(_host(), 100, {"cores": "2"}, dry_run=True)

        self.assertEqual(mock_run.call_count, 1)
        self.assertTrue(mock_run.call_args.kwargs.get("dry_run"))
        self.assertIn("pct set 100 --cores 2", mock_run.call_args.args[3])
        self.assertIn("qm set 100 --cores 2", mock_run.call_args.kwargs.get("log_cmd", ""))


if __name__ == "__main__":
    unittest.main()
