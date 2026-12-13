"""Tests for importing Proxmox host records into network inventory."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from lib.network_inventory import (
    NetworkHost,
    NetworkProfile,
    NetworkSubnet,
    add_network_host,
    find_network_profile,
    save_network_profile,
)
from lib.network_proxmox import (
    import_proxmox_guest_networks,
    import_registered_proxmox_hosts,
)
from lib.proxmox_hosts import ProxmoxHost, add_proxmox_host
from lib.proxmox_manage import ContainerInfo, ProxmoxManageError


class TestNetworkProxmoxImport(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = self.tmp.name

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_imports_registered_hosts_as_control_plane(self) -> None:
        add_proxmox_host(
            ProxmoxHost(name="pve1", address="10.0.0.10", tags=["prod"]),
            self.workspace,
        )
        add_proxmox_host(
            ProxmoxHost(name="pve2", address="10.0.0.11", tags=["prod"]),
            self.workspace,
        )

        result = import_registered_proxmox_hosts("homelab", self.workspace)

        self.assertEqual([host.name for host in result.imported_hosts], ["pve1", "pve2"])
        profile = find_network_profile("homelab", self.workspace)
        self.assertIsNotNone(profile)
        assert profile is not None
        self.assertEqual(profile.control_plane, ["10.0.0.10", "10.0.0.11"])
        self.assertEqual(profile.hosts[0].provider, "proxmox")
        self.assertEqual(profile.hosts[0].roles, ["control-plane", "proxmox"])
        self.assertEqual(profile.hosts[0].profile_ref, "proxmox:pve1")

    def test_import_is_idempotent(self) -> None:
        add_proxmox_host(ProxmoxHost(name="pve1", address="10.0.0.10"), self.workspace)

        import_registered_proxmox_hosts("homelab", self.workspace)
        import_registered_proxmox_hosts("homelab", self.workspace)

        profile = find_network_profile("homelab", self.workspace)
        self.assertIsNotNone(profile)
        assert profile is not None
        self.assertEqual(len(profile.hosts), 1)
        self.assertEqual(profile.control_plane, ["10.0.0.10"])

    def test_can_filter_by_tag(self) -> None:
        add_proxmox_host(
            ProxmoxHost(name="pve1", address="10.0.0.10", tags=["prod"]),
            self.workspace,
        )
        add_proxmox_host(
            ProxmoxHost(name="pve2", address="10.0.0.11", tags=["lab"]),
            self.workspace,
        )

        result = import_registered_proxmox_hosts(
            "homelab",
            self.workspace,
            tags=["prod"],
        )

        self.assertEqual([host.name for host in result.imported_hosts], ["pve1"])

    @patch("lib.network_proxmox.get_container_config")
    @patch("lib.network_proxmox.list_containers")
    def test_can_filter_by_target_address_case_insensitively(
        self,
        mock_list,
        mock_config,
    ) -> None:
        add_proxmox_host(
            ProxmoxHost(name="pve1", address="Pve1.Example.com"),
            self.workspace,
        )
        mock_list.return_value = [
            ContainerInfo(vmid=100, status="running", name="web", guest_type="lxc"),
        ]
        mock_config.return_value = {
            "net0": "name=eth0,bridge=vmbr20,ip=10.20.0.50/24,tag=20,type=veth"
        }

        result = import_proxmox_guest_networks(
            "homelab",
            self.workspace,
            targets=["pve1.example.com."],
        )

        self.assertEqual(result.scanned_guests, 1)
        self.assertEqual(result.imported_networks, ["10.20.0.0/24"])

    def test_import_requires_registered_hosts(self) -> None:
        with self.assertRaisesRegex(
            ValueError,
            "No Proxmox hosts are registered; run 'proxmox add' first",
        ):
            import_registered_proxmox_hosts("homelab", self.workspace)

    @patch("lib.network_proxmox.list_containers")
    def test_unmatched_explicit_target_stops_before_first_scan(self, scan):
        add_proxmox_host(ProxmoxHost("node", "192.0.2.1"), self.workspace)
        with self.assertRaisesRegex(ValueError, "missing"):
            import_proxmox_guest_networks("lab", self.workspace, targets=["node", "missing"])
        scan.assert_not_called()
        self.assertIsNone(find_network_profile("lab", self.workspace))

    def test_skips_conflicting_non_proxmox_host(self) -> None:
        save_network_profile(
            NetworkProfile(
                name="homelab",
                hosts=[
                    NetworkHost(
                        name="pve1",
                        address="10.0.0.10",
                        provider="generic",
                    )
                ],
            ),
            self.workspace,
        )
        add_proxmox_host(ProxmoxHost(name="pve1", address="10.0.0.10"), self.workspace)

        result = import_registered_proxmox_hosts("homelab", self.workspace)

        self.assertEqual(result.imported_hosts, [])
        self.assertEqual(result.skipped_hosts, ["pve1"])
        profile = find_network_profile("homelab", self.workspace)
        self.assertIsNotNone(profile)
        assert profile is not None
        self.assertEqual(profile.hosts[0].provider, "generic")

    def test_matching_reference_never_overwrites_a_manual_host(self):
        manual = NetworkHost("router", "192.0.2.1", profile_ref="proxmox:node")
        save_network_profile(NetworkProfile("lab", hosts=[manual]), self.workspace)
        add_proxmox_host(ProxmoxHost("node", "192.0.2.2"), self.workspace)
        result = import_registered_proxmox_hosts("lab", self.workspace)
        self.assertEqual(result.skipped_hosts, ["node"])
        self.assertEqual(result.profile.hosts, [manual])
        self.assertEqual(result.profile.control_plane, [])

    def test_address_conflict_is_independent_of_inventory_order(self):
        existing = NetworkHost("node", "192.0.2.1", provider="proxmox")
        manual = NetworkHost("router", "192.0.2.2")
        add_proxmox_host(ProxmoxHost("node", "192.0.2.2"), self.workspace)
        for hosts in ([existing, manual], [manual, existing]):
            original = NetworkProfile("lab", hosts=hosts)
            save_network_profile(original, self.workspace)
            result = import_registered_proxmox_hosts("lab", self.workspace)
            self.assertEqual(result.skipped_hosts, ["node"])
            self.assertEqual(find_network_profile("lab", self.workspace), original)

    def test_skips_address_only_conflict(self) -> None:
        save_network_profile(
            NetworkProfile(
                name="homelab",
                hosts=[
                    NetworkHost(
                        name="printer",
                        address="10.0.0.10",
                        provider="generic",
                    )
                ],
            ),
            self.workspace,
        )
        add_proxmox_host(ProxmoxHost(name="pve1", address="10.0.0.10"), self.workspace)

        result = import_registered_proxmox_hosts("homelab", self.workspace)

        self.assertEqual(result.imported_hosts, [])
        self.assertEqual(result.skipped_hosts, ["pve1"])
        profile = find_network_profile("homelab", self.workspace)
        self.assertIsNotNone(profile)
        assert profile is not None
        self.assertEqual(profile.hosts[0].name, "printer")

    @patch("lib.network_proxmox.get_container_config")
    @patch("lib.network_proxmox.list_containers")
    def test_guest_scan_merges_with_edits_made_during_remote_reads(self, mock_list, mock_config):
        from lib.concurrency import resource_lock
        from lib.network_inventory import get_network_inventory_path

        save_network_profile(NetworkProfile("lab"), self.workspace)
        add_proxmox_host(ProxmoxHost("node", "192.0.2.1"), self.workspace)
        manual = NetworkHost("printer", "192.0.2.5")
        mock_list.return_value = [ContainerInfo(100, "running", "web", "vm")]

        def concurrent_edit(host, vmid):
            with resource_lock("network-inventory", get_network_inventory_path(self.workspace)):
                pass
            add_network_host("lab", manual, self.workspace)
            return {"ipconfig0": "ip=198.51.100.10/24"}

        mock_config.side_effect = concurrent_edit
        result = import_proxmox_guest_networks("lab", self.workspace)
        self.assertEqual(result.profile.hosts, [manual])
        self.assertEqual(result.profile.guest_networks, ["198.51.100.0/24"])
        self.assertEqual(find_network_profile("lab", self.workspace), result.profile)

    @patch("lib.network_proxmox.get_container_config")
    @patch("lib.network_proxmox.list_containers")
    def test_imports_guest_networks(self, mock_list, mock_config) -> None:
        add_proxmox_host(ProxmoxHost(name="pve1", address="10.0.0.10"), self.workspace)
        mock_list.return_value = [
            ContainerInfo(vmid=100, status="running", name="web", guest_type="lxc"),
            ContainerInfo(vmid=101, status="running", name="db", guest_type="vm"),
        ]
        mock_config.side_effect = [
            {
                "net0": (
                    "name=eth0,bridge=vmbr20,ip=10.20.0.50/24,"
                    "gw=10.20.0.1,tag=20,type=veth"
                )
            },
            {
                "ipconfig0": "ip=10.30.0.60/24,gw=10.30.0.1",
            },
        ]

        result = import_proxmox_guest_networks("homelab", self.workspace)

        self.assertEqual(result.scanned_guests, 2)
        self.assertEqual(result.imported_networks, ["10.20.0.0/24", "10.30.0.0/24"])
        profile = find_network_profile("homelab", self.workspace)
        self.assertIsNotNone(profile)
        assert profile is not None
        self.assertEqual(profile.guest_networks, ["10.20.0.0/24", "10.30.0.0/24"])
        self.assertEqual(profile.subnets[0].zone, "guests")
        self.assertEqual(profile.subnets[0].vlan_id, 20)

    @patch("lib.network_proxmox.get_container_config")
    @patch("lib.network_proxmox.list_containers")
    def test_guest_network_import_skips_failed_config_reads_from_scan_count(
        self,
        mock_list,
        mock_config,
    ) -> None:
        add_proxmox_host(ProxmoxHost(name="pve1", address="10.0.0.10"), self.workspace)
        mock_list.return_value = [
            ContainerInfo(vmid=100, status="running", name="web", guest_type="lxc"),
        ]
        mock_config.side_effect = ProxmoxManageError("boom")

        result = import_proxmox_guest_networks("homelab", self.workspace)

        self.assertEqual(result.scanned_guests, 0)
        self.assertEqual(len(result.skipped_guests), 1)
        self.assertIsNone(find_network_profile("homelab", self.workspace))

    @patch("lib.network_proxmox.get_container_config")
    @patch("lib.network_proxmox.list_containers")
    def test_vm_vlans_follow_the_interface_index_and_merge_with_lxc(self, scan, config):
        add_proxmox_host(ProxmoxHost("node", "192.0.2.1"), self.workspace)
        scan.return_value = [ContainerInfo(101, "running", "db", "vm"), ContainerInfo(102, "running", "web")]
        config.side_effect = [
            {"net0": "virtio=auto,tag=20", "net1": "virtio=auto,tag=30",
             "ipconfig1": "ip=198.51.100.10/24", "ipconfig0": "ip=192.0.2.10/24",
             "network_notes": "ip=203.0.113.10/24"},
            {"net0": "name=eth0,ip=192.0.2.50/24,tag=20"},
        ]
        result = import_proxmox_guest_networks("lab", self.workspace)
        self.assertEqual([(s.cidr, s.vlan_id) for s in result.imported_subnets],
                         [("198.51.100.0/24", 30), ("192.0.2.0/24", 20)])

    @patch("lib.network_proxmox.get_container_config")
    @patch("lib.network_proxmox.list_containers")
    def test_equivalent_cidr_cannot_hide_a_vlan_conflict(self, scan, config):
        add_proxmox_host(ProxmoxHost("node", "192.0.2.1"), self.workspace)
        scan.return_value = [ContainerInfo(101, "running", "db", "vm")]
        config.return_value = {"net0": "virtio=auto,tag=8", "ipconfig0": "ip=192.0.2.10/24"}
        conflict = NetworkSubnet("db", "192.0.2.7/24", "guests", 7)
        match = NetworkSubnet("web", "192.0.2.0/24", "guests", 8)
        for subnets in ([conflict], [match, conflict], [conflict, match]):
            with self.subTest(subnets=subnets):
                original = NetworkProfile("lab", subnets=subnets)
                save_network_profile(original, self.workspace)
                with self.assertRaisesRegex(ValueError, "Conflicting subnet"):
                    import_proxmox_guest_networks("lab", self.workspace)
                self.assertEqual(find_network_profile("lab", self.workspace), original)

    @patch("lib.network_proxmox.get_container_config")
    @patch("lib.network_proxmox.list_containers")
    def test_guest_subnet_names_handle_registry_labels_and_collisions(self, scan, config):
        for name, address in (("Test node", "one.example"), ("Test-node", "two.example")):
            add_proxmox_host(ProxmoxHost(name, address), self.workspace)
        scan.return_value = [ContainerInfo(101, "running", "app")]
        config.side_effect = [{"net0": "ip=192.0.2.10/24"}, {"net0": "ip=198.51.100.10/24"}]
        existing = NetworkSubnet("proxmox-Test-node-101-192-0-2-0-24", "203.0.113.0/24")
        save_network_profile(NetworkProfile("lab", subnets=[existing]), self.workspace)
        result = import_proxmox_guest_networks("lab", self.workspace)
        self.assertEqual([subnet.name for subnet in result.imported_subnets],
                         [existing.name + "-2", "proxmox-Test-node-101-198-51-100-0-24"])
        self.assertEqual(find_network_profile("lab", self.workspace), result.profile)

    @patch("lib.network_proxmox.list_containers")
    def test_timeout_does_not_create_an_empty_profile(self, scan):
        add_proxmox_host(ProxmoxHost("node", "192.0.2.1"), self.workspace)
        scan.side_effect = subprocess.TimeoutExpired(["ssh", "-i", "/example/key"], 20)
        result = import_proxmox_guest_networks("lab", self.workspace)
        self.assertEqual(result.skipped_guests, ["node: guest scan timed out"])
        self.assertIsNone(find_network_profile("lab", self.workspace))

    @patch("lib.network_proxmox.get_container_config")
    @patch("lib.network_proxmox.list_containers")
    def test_guest_network_import_is_idempotent(self, mock_list, mock_config) -> None:
        add_proxmox_host(ProxmoxHost(name="pve1", address="10.0.0.10"), self.workspace)
        mock_list.return_value = [
            ContainerInfo(vmid=100, status="running", name="web", guest_type="lxc"),
        ]
        mock_config.return_value = {
            "net0": "name=eth0,bridge=vmbr20,ip=10.20.0.50/24,tag=20,type=veth"
        }

        import_proxmox_guest_networks("homelab", self.workspace)
        import_proxmox_guest_networks("homelab", self.workspace)

        profile = find_network_profile("homelab", self.workspace)
        self.assertIsNotNone(profile)
        assert profile is not None
        self.assertEqual(profile.guest_networks, ["10.20.0.0/24"])
        self.assertEqual(len(profile.subnets), 1)

    @patch("lib.network_proxmox.get_container_config")
    @patch("lib.network_proxmox.list_containers")
    def test_guest_network_import_ignores_dhcp(self, mock_list, mock_config) -> None:
        add_proxmox_host(ProxmoxHost(name="pve1", address="10.0.0.10"), self.workspace)
        mock_list.return_value = [
            ContainerInfo(vmid=100, status="running", name="web", guest_type="lxc"),
        ]
        mock_config.return_value = {
            "net0": "name=eth0,bridge=vmbr20,ip=dhcp,type=veth"
        }

        result = import_proxmox_guest_networks("homelab", self.workspace)

        self.assertEqual(result.imported_networks, [])
        profile = find_network_profile("homelab", self.workspace)
        self.assertIsNotNone(profile)
        assert profile is not None
        self.assertEqual(profile.guest_networks, [])

    @patch("lib.network_proxmox.get_container_config")
    @patch("lib.network_proxmox.list_containers")
    def test_guest_network_import_rejects_conflicting_vlan_for_same_cidr(
        self,
        mock_list,
        mock_config,
    ) -> None:
        add_proxmox_host(ProxmoxHost(name="pve1", address="10.0.0.10"), self.workspace)
        mock_list.return_value = [
            ContainerInfo(vmid=100, status="running", name="web", guest_type="lxc"),
            ContainerInfo(vmid=101, status="running", name="db", guest_type="vm"),
        ]
        mock_config.side_effect = [
            {"net0": "name=eth0,bridge=vmbr20,ip=10.20.0.50/24,tag=20,type=veth"},
            {"net0": "name=eth0,bridge=vmbr30,ip=10.20.0.60/24,tag=30,type=veth"},
        ]

        with self.assertRaisesRegex(ValueError, "Conflicting subnet definitions"):
            import_proxmox_guest_networks("homelab", self.workspace)


if __name__ == "__main__":
    unittest.main()
