"""Tests for generic network inventory persistence and validation."""

from __future__ import annotations

import multiprocessing
import json
import os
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
    load_network_profiles,
    get_network_inventory_path,
    save_network_profile,
    save_network_profiles,
    upsert_network_profile,
    validate_network_subnet,
)


def _save_network_profile_worker(
    workspace: str,
    profile_name: str,
    start_event,
) -> None:
    """Create one profile after all worker processes are ready."""

    start_event.wait()
    save_network_profile(NetworkProfile(name=profile_name), workspace)


class TestNetworkInventory(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = self.tmp.name

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_saves_and_loads_profile(self) -> None:
        profile = NetworkProfile(
            name="homelab",
            management_sources=["192.168.1.0/24"],
            control_plane=["10.0.0.10"],
            guest_networks=["10.20.0.0/24"],
            subnets=[
                NetworkSubnet(
                    name="servers",
                    cidr="10.20.0.0/24",
                    zone="guests",
                    vlan_id=20,
                )
            ],
        )

        upsert_network_profile(profile, self.workspace)

        loaded = load_network_profiles(self.workspace)
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0].name, "homelab")
        self.assertEqual(loaded[0].subnets[0].vlan_id, 20)

    def test_rejects_invalid_cidr(self) -> None:
        profile = NetworkProfile(name="bad", management_sources=["not-a-cidr"])

        with self.assertRaises(ValueError):
            upsert_network_profile(profile, self.workspace)

    def test_invalid_inventory_blocks_updates_without_losing_records(self):
        path = get_network_inventory_path(self.workspace)
        payloads = [
            {}, {'version': 2, 'profiles': []}, {'profiles': None}, {'profiles': [False]},
            {'profiles': [{'name': 'lab', 'hosts': [False]}]},
            {'profiles': [{'name': 'lab', 'subnets': [None]}]},
            {'profiles': [{'name': 'lab', 'management_sources': False}]},
            {'profiles': [{'name': 'lab', 'hosts': [{'name': 'host', 'address': '10.0.0.1', 'roles': [1]}]}]},
            {'profiles': [{'name': 12}]},
            {'profiles': [{'name': 'lab'}, {'name': 'LAB'}]},
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                content = json.dumps(payload)
                with open(path, 'w') as stream:
                    stream.write(content)
                with self.assertRaises(ValueError):
                    upsert_network_profile(NetworkProfile(name='new'), self.workspace)
                with self.assertRaises(ValueError):
                    save_network_profiles([NetworkProfile(name='new')], self.workspace)
                with open(path) as stream:
                    self.assertEqual(stream.read(), content)

    def test_linked_and_special_inventory_files_block_updates(self):
        path = get_network_inventory_path(self.workspace)
        external = os.path.join(self.workspace, 'external.json')
        with open(external, 'w') as stream:
            stream.write('{"profiles":[]}')
        os.symlink(external, path)
        with self.assertRaises(ValueError):
            upsert_network_profile(NetworkProfile(name='new'), self.workspace)
        self.assertTrue(os.path.islink(path))
        os.unlink(path)
        os.mkfifo(path)
        with self.assertRaises(ValueError):
            load_network_profiles(self.workspace)

    def test_duplicate_profiles_are_rejected_before_writing(self):
        save_network_profile(NetworkProfile(name='original'), self.workspace)
        with self.assertRaisesRegex(ValueError, 'Duplicate network profile'):
            save_network_profiles([NetworkProfile(name='lab'), NetworkProfile(name='LAB')], self.workspace)
        self.assertEqual(load_network_profiles(self.workspace)[0].name, 'original')

    def test_rejects_invalid_vlan(self) -> None:
        profile = NetworkProfile(
            name="bad",
            subnets=[
                NetworkSubnet(
                    name="servers",
                    cidr="10.20.0.0/24",
                    zone="guests",
                    vlan_id=4095,
                )
            ],
        )

        with self.assertRaises(ValueError):
            upsert_network_profile(profile, self.workspace)

    def test_oversize_edit_preserves_readable_inventory(self):
        original = NetworkProfile(name="lab")
        path = save_network_profiles([original], self.workspace)
        with patch("lib.network_inventory.DEFAULT_JSON_MAX_BYTES", os.path.getsize(path)):
            with self.assertRaisesRegex(ValueError, "exceeds"):
                add_network_host("lab", NetworkHost("edge", "192.0.2.1"), self.workspace)
        self.assertEqual(load_network_profiles(self.workspace), [original])

    def test_writes_reject_nested_types_the_reader_cannot_decode(self):
        original = NetworkProfile("lab")
        save_network_profile(original, self.workspace)
        for invalid in (
            NetworkProfile("lab", subnets=[NetworkSubnet("web", "192.0.2.0/24", vlan_id=True)]),
            NetworkProfile("lab", hosts=[NetworkHost("web", "192.0.2.1", roles="ops")]),
            NetworkProfile("lab", hosts=[NetworkHost("web", "192.0.2.1", profile_ref=5)]),
        ):
            with self.subTest(profile=invalid):
                with self.assertRaises(ValueError):
                    save_network_profile(invalid, self.workspace)
                self.assertEqual(load_network_profiles(self.workspace), [original])

    def test_replace_cannot_combine_distinct_hosts_in_either_order(self):
        first = NetworkHost("one", "192.0.2.1")
        second = NetworkHost("two", "2001:db8::2")
        for hosts in ([first, second], [second, first]):
            profile = NetworkProfile(name="lab", hosts=hosts)
            save_network_profile(profile, self.workspace)
            with self.assertRaisesRegex(ValueError, "multiple"):
                add_network_host("lab", NetworkHost("ONE", "2001:0db8::2"), self.workspace, replace=True)
            self.assertEqual(load_network_profiles(self.workspace), [profile])

    def test_rejects_names_that_cannot_be_looked_up(self):
        with self.assertRaisesRegex(ValueError, "whitespace"):
            save_network_profile(NetworkProfile(name=" lab "), self.workspace)
        save_network_profile(NetworkProfile(name="lab"), self.workspace)
        with self.assertRaisesRegex(ValueError, "whitespace"):
            add_network_host("lab", NetworkHost("edge ", "192.0.2.1"), self.workspace)

    def test_add_host_to_profile(self) -> None:
        upsert_network_profile(NetworkProfile(name="homelab"), self.workspace)

        profile = add_network_host(
            "homelab",
            NetworkHost(
                name="pve1",
                address="10.0.0.10",
                provider="proxmox",
                roles=["control-plane"],
            ),
            self.workspace,
        )

        self.assertEqual(profile.hosts[0].name, "pve1")
        self.assertEqual(profile.hosts[0].provider, "proxmox")

    def test_duplicate_host_requires_replace(self) -> None:
        upsert_network_profile(NetworkProfile(name="homelab"), self.workspace)
        host = NetworkHost(name="pve1", address="10.0.0.10")
        add_network_host("homelab", host, self.workspace)

        with self.assertRaises(ValueError):
            add_network_host("homelab", host, self.workspace)

    def test_save_network_profile_replaces_existing_profile(self) -> None:
        upsert_network_profile(NetworkProfile(name="homelab"), self.workspace)

        save_network_profile(
            NetworkProfile(
                name="homelab",
                management_sources=["192.168.1.0/24"],
            ),
            self.workspace,
        )

        loaded = load_network_profiles(self.workspace)
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0].management_sources, ["192.168.1.0/24"])

    def test_save_network_profile_skips_unchanged_write(self) -> None:
        profile = NetworkProfile(name="homelab", management_sources=["192.168.1.0/24"])
        save_network_profile(profile, self.workspace)

        with patch(
            "lib.network_inventory._save_network_profiles_unlocked",
        ) as mock_save_profiles:
            loaded = save_network_profile(profile, self.workspace)

        self.assertEqual(loaded.management_sources, ["192.168.1.0/24"])
        mock_save_profiles.assert_not_called()

    def test_concurrent_profile_updates_do_not_lose_records(self) -> None:
        context = multiprocessing.get_context("fork")
        start_event = context.Event()
        processes = [
            context.Process(
                target=_save_network_profile_worker,
                args=(self.workspace, f"profile-{index}", start_event),
            )
            for index in range(6)
        ]
        for process in processes:
            process.start()
        start_event.set()
        for process in processes:
            process.join(timeout=10)
            self.assertEqual(process.exitcode, 0)

        self.assertEqual(
            {profile.name for profile in load_network_profiles(self.workspace)},
            {f"profile-{index}" for index in range(6)},
        )

    def test_subnet_from_dict_defers_vlan_validation(self) -> None:
        subnet = NetworkSubnet.from_dict(
            {
                "name": "servers",
                "cidr": "10.20.0.0/24",
                "vlan_id": "not-a-vlan",
            }
        )

        with self.assertRaises(ValueError):
            validate_network_subnet(subnet)


if __name__ == "__main__":
    unittest.main()
