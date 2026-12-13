"""Tests for lib/proxmox_network.py."""

from __future__ import annotations

import subprocess
import unittest
from unittest.mock import MagicMock, patch

from lib.proxmox_hosts import ProxmoxHost, ProxmoxHostFacts
from lib.proxmox_network import suggest_free_ips


def _ok(stdout: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], 0, stdout, "")


def _inventory() -> list[subprocess.CompletedProcess[str]]:
    return [
        _ok("vmbr0\nvmbr1\n"),
        _ok('[{"dev":"vmbr1","gateway":"192.0.2.1"},{"dev":"vmbr0","gateway":"192.0.2.6"}]'),
        _ok("2: vmbr0 inet 198.51.100.2/30 scope global vmbr0\n"
            "3: vmbr1 inet 192.0.2.2/24 scope global vmbr1\n"
            "3: vmbr1 inet 192.0.2.3/24 scope global secondary vmbr1\n"),
        _ok("ip=192.0.2.4\n"),
        _ok("192.0.2.5 lladdr 02:00:00:00:00:01 REACHABLE\n"),
    ]


@patch("lib.proxmox_guest._ssh_run")
class TestSuggestFreeIps(unittest.TestCase):
    def setUp(self) -> None:
        self.host = ProxmoxHost(name="pve1", address="192.0.2.7")

    def test_excludes_node_addresses_guests_neighbours_and_gateways(self, run: MagicMock) -> None:
        run.side_effect = _inventory()
        self.assertEqual(suggest_free_ips(self.host, count=2), ["192.0.2.8", "192.0.2.9"])
        self.assertIn("/etc/pve/nodes/*/", run.call_args_list[3].args[3])
        self.assertIn("dev vmbr1", run.call_args.args[3])

    def test_bridge_precedence_and_small_subnet(self, run: MagicMock) -> None:
        for explicit, saved, discovered in (
            ("vmbr0", "vmbr1", "vmbr1"),
            (None, "vmbr0", "vmbr1"),
            (None, None, "vmbr0"),
        ):
            with self.subTest(explicit=explicit, saved=saved, discovered=discovered):
                self.host.default_bridge = saved
                self.host.facts = ProxmoxHostFacts(default_bridge=discovered)
                run.side_effect = _inventory()
                self.assertEqual(suggest_free_ips(self.host, bridge=explicit), ["198.51.100.1"])
                self.assertIn("dev vmbr0", run.call_args.args[3])

    def test_no_route_or_known_peers(self, run: MagicMock) -> None:
        run.side_effect = [_ok("vmbr0\n"), _ok("[]"), _ok("2: vmbr0 inet 192.0.2.1/30\n"), _ok(), _ok()]
        self.assertEqual(suggest_free_ips(self.host), ["192.0.2.2"])

    def test_failed_inventory_never_offers_addresses(self, run: MagicMock) -> None:
        for index in range(len(_inventory())):
            with self.subTest(index=index):
                inventory = _inventory()
                inventory[index].returncode = 1
                run.side_effect = inventory
                self.assertEqual(suggest_free_ips(self.host), [])
        run.side_effect = subprocess.TimeoutExpired("ssh", 5)
        self.assertEqual(suggest_free_ips(self.host), [])

    def test_missing_or_malformed_address_data(self, run: MagicMock) -> None:
        for index, data in ((0, ""), (1, '[{"dev":"eno1"}]'), (2, ""), (2, "3: vmbr1 inet bad/24"),
                            (3, "ip=invalid"), (4, "invalid")):
            with self.subTest(index=index, data=data):
                inventory = _inventory()
                inventory[index] = _ok(data)
                run.side_effect = inventory
                self.assertEqual(suggest_free_ips(self.host), [])

    def test_empty_request_and_invalid_saved_bridge_do_not_contact_host(self, run: MagicMock) -> None:
        self.assertEqual(suggest_free_ips(self.host, count=0), [])
        self.host.default_bridge = "not an interface"
        self.assertEqual(suggest_free_ips(self.host), [])
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
