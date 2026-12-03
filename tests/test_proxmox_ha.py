"""Tests for native Proxmox HA maintenance state."""

from __future__ import annotations

import json
import subprocess
import unittest
from contextlib import nullcontext, redirect_stdout
from io import StringIO
from unittest.mock import patch

from lib.proxmox_ha import parse_ha_maintenance
from lib.proxmox_maintenance import ProxmoxMaintenanceReport
from lib.proxmox_manage import ContainerInfo
from lib.setup_reboot import _restart_local_host


class TestHAMaintenance(unittest.TestCase):
    def setUp(self) -> None:
        self.manager = {
            "master_node": "pve2",
            "timestamp": 998,
            "node_status": {"pve1": "maintenance", "pve2": "online"},
            "node_request": {"pve1": {"maintenance": 1}},
            "service_status": {"vm:101": {"node": "pve2", "state": "started"},
                               "ct:102": {"node": "pve1", "state": "stopped"}},
        }
        self.lrm = {"state": "wait_for_agent_lock", "mode": "maintenance", "timestamp": 1000}
        self.quorum = {"node": "pve1", "quorate": 1}

    def status(self, queue=""):
        return parse_ha_maintenance(f"1000\n{queue}\n--end-ha-queue--\n" + json.dumps({
            "manager_status": self.manager, "lrm_status": {"pve1": self.lrm}, "quorum": self.quorum,
        }), "pve1")

    def test_drained_after_all_active_guests_have_left(self) -> None:
        outgoing = self.manager["service_status"]["vm:101"]
        outgoing.update(node="pve1", state="migrate", target="pve2")
        self.assertFalse(self.status().drained)
        outgoing.update(node="pve2", state="migrate", target="pve1")
        self.assertFalse(self.status().drained)
        outgoing.update(state="started", target=None)
        self.assertTrue(self.status().drained)
        self.assertFalse(self.status("disable-node-maintenance pve1").drained)
        self.lrm["state"] = "active"
        self.assertFalse(self.status().drained)

    def test_release_requires_native_manager_and_agent_agreement(self) -> None:
        self.manager["node_request"].clear()
        self.assertFalse(self.status().available)
        self.manager["node_status"]["pve1"] = "online"
        self.assertFalse(self.status().available)
        self.lrm["mode"] = "active"
        self.assertTrue(self.status().available)
        self.assertFalse(self.status("enable-node-maintenance pve1").available)
        self.assertFalse(self.status("disarm-ha freeze").available)
        self.lrm["state"] = "maintenance"
        self.assertFalse(self.status().available)

    def test_unsafe_native_states_are_rejected(self) -> None:
        for source, key, invalid in (
            (self.lrm, "timestamp", 969),
            (self.lrm, "state", "lost_agent_lock"),
            (self.quorum, "quorate", 0),
            (self.manager["node_status"], "pve2", "fence"),
            (self.manager["service_status"]["vm:101"], "state", "error"),
        ):
            with self.subTest(key=key, invalid=invalid):
                original = source[key]
                source[key] = invalid
                with self.assertRaisesRegex(RuntimeError, "Cannot verify"):
                    self.status()
                source[key] = original

    def test_target_side_restart_refuses_a_new_quorum_loss(self) -> None:
        report = ProxmoxMaintenanceReport("pve1", "192.0.2.10", clustered=True)
        votes = "Quorate: Yes\nTotal votes: 2\nQuorum: 2\n0x00000001 1 pve1 (local)\n"
        with patch("lib.setup_reboot.os.geteuid", return_value=0), \
             patch("lib.setup_reboot.maintenance_lock", return_value=nullcontext(True)), \
             patch("lib.setup_reboot.can_restart_system", return_value=True), \
             patch("lib.setup_reboot.retain_reboot_drain") as retain, \
             patch("lib.proxmox_preflight.check_proxmox_update_safety", return_value=report) as safety, \
             patch("lib.setup_reboot.run", return_value=subprocess.CompletedProcess([], 0, votes)) as run, \
             redirect_stdout(StringIO()):
            self.assertEqual(_restart_local_host(evacuated_ha=True), 1)
        safety.assert_called_once_with(require_evacuated=True, allow_drained_ha=True)
        run.assert_called_once()
        retain.assert_not_called()

    def test_target_side_rolling_restart_refuses_a_new_running_guest(self) -> None:
        report = ProxmoxMaintenanceReport("pve1", "192.0.2.10", running_guests=[
            ContainerInfo(101, "running", "guest", guest_type="vm"),
        ])
        output = StringIO()
        with patch("lib.setup_reboot.os.geteuid", return_value=0), \
             patch("lib.setup_reboot.maintenance_lock", return_value=nullcontext(True)), \
             patch("lib.setup_reboot.can_restart_system", return_value=True), \
             patch("lib.setup_reboot.retain_reboot_drain") as retain, \
             patch("lib.proxmox_preflight._read_config", return_value=""), \
             patch("lib.proxmox_preflight.check_proxmox_package_state"), \
             patch("lib.proxmox_preflight.collect_local_maintenance_report", return_value=report), \
             patch("lib.setup_reboot.run") as run, redirect_stdout(output):
            self.assertEqual(_restart_local_host(rolling_proxmox=True), 1)
        self.assertIn("running guests: 101", output.getvalue())
        run.assert_not_called()
        retain.assert_not_called()
