"""Tests for lib/proxmox_summary.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from lib.proxmox_format import format_bytes
from lib.proxmox_hosts import ProxmoxHost
from lib.proxmox_summary import (
    NodeSummary,
    ProxmoxSummaryError,
    _bar,
    format_node_summary,
    get_node_summary,
)


def _host(**kw) -> ProxmoxHost:
    return ProxmoxHost(name="registry-alias", address="10.0.0.10", **kw)


def _ok(stdout: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], 0, stdout, "")


def _fail() -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], 1, "", "error")


_STATUS = {
    "cpu": 0,
    "cpuinfo": {"cpus": 8},
    "memory": {"used": 4 * 1024 ** 3, "total": 16 * 1024 ** 3},
    "swap": {"used": 0, "total": 4 * 1024 ** 3},
    "rootfs": {"used": 20 * 1024 ** 3, "total": 100 * 1024 ** 3},
    "loadavg": ["0.50", "0.40", "0.30"],
    "uptime": 3661,
}
_STATUS_OUTPUT = "pve1\n" + json.dumps(_STATUS)
_RESOURCES = [
    {"type": "node", "node": "pve2", "status": "online", "cpu": 0.90},
    {"type": "node", "node": "pve1", "status": "online", "cpu": 0.15},
]
_RESOURCES_OUTPUT = json.dumps(_RESOURCES)

_PCT_LIST = "VMID Status Name\n100 running web\n101 stopped db\n"
_QM_LIST = "VMID NAME STATUS\n200 myvm running\n"


class TestGetNodeSummary(unittest.TestCase):
    @patch("lib.proxmox_summary._ssh_run")
    def test_parses_summary_fields(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [
            _ok(_STATUS_OUTPUT),
            _ok(_RESOURCES_OUTPUT),
            _ok(_PCT_LIST),
            _ok(_QM_LIST),
        ]
        summary = get_node_summary(_host())
        self.assertEqual(summary.node_name, "pve1")
        self.assertAlmostEqual(summary.cpu_usage, 0.15)
        self.assertEqual(summary.cpu_count, 8)
        self.assertEqual(summary.memory_total, 16 * 1024 ** 3)
        self.assertEqual(summary.guests_running, 2)  # 1 pct + 1 qm
        self.assertEqual(summary.guests_stopped, 1)
        self.assertIn("hostname -s", mock_run.call_args_list[0].args[3])
        self.assertIn("/cluster/resources --type node", mock_run.call_args_list[1].args[3])
        self.assertTrue(all(call.kwargs["quiet"] for call in mock_run.call_args_list))

    @patch("lib.proxmox_summary._ssh_run")
    def test_load_avg_parsed(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [_ok(_STATUS_OUTPUT), _ok(_RESOURCES_OUTPUT), _ok(), _ok()]
        summary = get_node_summary(_host())
        self.assertEqual(summary.load_avg, [0.50, 0.40, 0.30])

    @patch("lib.proxmox_summary._ssh_run")
    def test_raises_on_pvesh_failure(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _fail()
        with self.assertRaises(ProxmoxSummaryError):
            get_node_summary(_host())

    @patch("lib.proxmox_summary._ssh_run")
    def test_raises_on_invalid_json(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _ok("pve1\nnot json")
        with self.assertRaises(ProxmoxSummaryError):
            get_node_summary(_host())

    @patch("lib.proxmox_summary._ssh_run")
    def test_uptime_parsed(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [_ok(_STATUS_OUTPUT), _ok(_RESOURCES_OUTPUT), _ok(), _ok()]
        summary = get_node_summary(_host())
        self.assertEqual(summary.uptime_seconds, 3661)

    @patch("lib.proxmox_summary._ssh_run")
    def test_rejects_missing_or_invalid_capacity(self, mock_run: MagicMock) -> None:
        for status, field in (
            ([], "must be an object"),
            ({**_STATUS, "cpuinfo": {"cpus": 0}}, "cpuinfo.cpus"),
            ({**_STATUS, "memory": {"total": 1024}}, "memory.used"),
            ({**_STATUS, "rootfs": {"used": 512, "total": 256}}, "rootfs.used"),
            ({**_STATUS, "loadavg": ["NaN"]}, "loadavg"),
        ):
            with self.subTest(field=field):
                mock_run.reset_mock()
                mock_run.return_value = _ok("pve1\n" + json.dumps(status))
                with self.assertRaisesRegex(ProxmoxSummaryError, field):
                    get_node_summary(_host())
                mock_run.assert_called_once()

    @patch("lib.proxmox_summary._ssh_run")
    def test_requires_usable_cpu_from_the_local_node(self, mock_run: MagicMock) -> None:
        for local_rows in (
            [],
            [{**_RESOURCES[1], "status": "offline"}],
            [{**_RESOURCES[1], "cpu": None}],
            [{**_RESOURCES[1], "cpu": float("inf")}],
            [_RESOURCES[1], _RESOURCES[1]],
        ):
            with self.subTest(local_rows=local_rows):
                mock_run.side_effect = [
                    _ok(_STATUS_OUTPUT), _ok(json.dumps([_RESOURCES[0], *local_rows])),
                ]
                with self.assertRaisesRegex(ProxmoxSummaryError, "local node"):
                    get_node_summary(_host())

    @patch("lib.proxmox_summary._ssh_run")
    def test_reports_timeout_as_summary_error(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = subprocess.TimeoutExpired("ssh", 120)
        with self.assertRaisesRegex(ProxmoxSummaryError, "Timed out reading node status"):
            get_node_summary(_host())

    @patch("lib.proxmox_summary._ssh_run")
    def test_reports_guest_inventory_failure(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = [_ok(_STATUS_OUTPUT), _ok(_RESOURCES_OUTPUT), _ok(), _fail()]
        with self.assertRaisesRegex(ProxmoxSummaryError, "VM inventory"):
            get_node_summary(_host())


class TestFormatNodeSummary(unittest.TestCase):
    def _summary(self, **kw) -> NodeSummary:
        defaults = dict(
            node_name="pve1",
            cpu_usage=0.15,
            cpu_count=8,
            memory_used=4 * 1024 ** 3,
            memory_total=16 * 1024 ** 3,
            swap_used=0,
            swap_total=0,
            disk_used=20 * 1024 ** 3,
            disk_total=100 * 1024 ** 3,
            uptime_seconds=3661,
            guests_running=2,
            guests_stopped=1,
            load_avg=[0.5, 0.4, 0.3],
        )
        defaults.update(kw)
        return NodeSummary(**defaults)

    def test_contains_node_name(self) -> None:
        out = format_node_summary(self._summary())
        self.assertIn("pve1", out)

    def test_contains_cpu_percentage(self) -> None:
        out = format_node_summary(self._summary())
        self.assertIn("15.0%", out)

    def test_contains_guest_counts(self) -> None:
        out = format_node_summary(self._summary())
        self.assertIn("2 running", out)
        self.assertIn("1 stopped", out)

    def test_hides_swap_when_zero(self) -> None:
        out = format_node_summary(self._summary(swap_total=0))
        self.assertNotIn("Swap", out)

    def test_shows_swap_when_present(self) -> None:
        out = format_node_summary(self._summary(swap_total=4 * 1024 ** 3))
        self.assertIn("Swap", out)

    def test_bar_full(self) -> None:
        self.assertEqual(_bar(1.0, width=4), "[####]")

    def test_bar_empty(self) -> None:
        self.assertEqual(_bar(0.0, width=4), "[....]")

    def test_bar_half(self) -> None:
        self.assertEqual(_bar(0.5, width=4), "[##..]")

    def test_fmt_bytes_gib(self) -> None:
        self.assertIn("GiB", format_bytes(2 * 1024 ** 3))

    def test_fmt_bytes_mib(self) -> None:
        self.assertIn("MiB", format_bytes(512 * 1024 ** 2))


if __name__ == "__main__":
    unittest.main()
