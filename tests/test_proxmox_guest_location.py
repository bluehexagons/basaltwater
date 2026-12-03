"""Saved guest lookup across mutually verified Proxmox nodes."""

from __future__ import annotations

import tempfile
import unittest
from unittest.mock import patch

from lib.proxmox_hosts import ProxmoxHost, ProxmoxHostFacts, add_proxmox_host
from lib.proxmox_manage import ContainerInfo
from lib.proxmox_migrate import locate_moved_vm


class TestMovedGuest(unittest.TestCase):
    def setUp(self) -> None:
        self.workspace = self.enterContext(tempfile.TemporaryDirectory())
        self.source = ProxmoxHost("source", "192.0.2.1")
        self.peer = ProxmoxHost(
            "peer-alias", "192.0.2.2", facts=ProxmoxHostFacts(node_name="pve2"),
        )
        for host in (self.source, self.peer):
            add_proxmox_host(host, self.workspace)
        members = [
            {"name": "pve1", "ip": "198.51.100.1", "online": 1},
            {"name": "pve2", "ip": "198.51.100.2", "online": 1},
        ]
        self.origin = {**members[0], "nodes": members, "ca": "a" * 64}
        self.destination = {**members[1], "nodes": members, "ca": "a" * 64}
        self.row = {"node": "pve2", "vmid": 101, "uid": "test-uid", "type": "qemu"}
        self.guest = ContainerInfo(101, "running", "build", guest_type="vm")
        self.cluster = self.enterContext(patch("lib.proxmox_migrate._cluster"))
        self.cluster.side_effect = [self.origin, self.destination]
        self.inventory = self.enterContext(patch("lib.proxmox_migrate._guests"))
        self.inventory.return_value = [self.row]
        self.names = self.enterContext(patch("lib.proxmox_migrate._run", return_value='{"101":{"name":"build"}}'))
        self.config = self.enterContext(patch("lib.proxmox_migrate._api"))
        self.config.return_value = {"name": "build", "ipconfig0": "ip=203.0.113.10/24"}
        self.local = self.enterContext(patch("lib.proxmox_migrate.list_containers", return_value=[self.guest]))

    def locate(self):
        return locate_moved_vm(self.source, "build", "203.0.113.10", self.workspace)

    def test_matches_registered_peer_and_current_config(self) -> None:
        self.assertEqual(self.locate(), (self.peer, self.guest))
        self.config.assert_called_once_with(
            self.peer, "/nodes/pve2/qemu/101/config", self.workspace, "--current", "1",
        )

    def test_refuses_different_clusters(self) -> None:
        self.destination["ca"] = "b" * 64
        with self.assertRaisesRegex(ValueError, "different Proxmox clusters"):
            self.locate()
        self.config.assert_not_called()

    def test_ignores_stale_sampled_names_and_rejects_ambiguous_current_names(self) -> None:
        self.inventory.return_value = [{**self.row, "name": "old-name"}, {**self.row, "vmid": 102}]
        self.names.return_value = '{"101":{"name":"build"},"102":{"name":"build"}}'
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.locate()
        self.config.assert_not_called()

    def test_refuses_native_uid_disagreement(self) -> None:
        self.inventory.side_effect = [[self.row], [{**self.row, "uid": "replacement"}]]
        with self.assertRaisesRegex(ValueError, "disagree"):
            self.locate()
        self.config.assert_not_called()

    def test_refuses_saved_address_mismatch(self) -> None:
        self.config.return_value["ipconfig0"] = "ip=203.0.113.11/24"
        with self.assertRaisesRegex(ValueError, "saved name and address"):
            self.locate()
        self.local.assert_not_called()
