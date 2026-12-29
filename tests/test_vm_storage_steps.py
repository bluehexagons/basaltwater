"""Tests for fail-closed VM data-disk setup."""

from __future__ import annotations

import json
import os
import shlex
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import call, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from common import storage_steps
from lib.config import SetupConfig
from lib.vm_storage import VMStorageCache, VMStorageMount, parse_storage_mount
from lib.vm_storage import storage_disk_serial
from lib.proxmox import vm as proxmox_vm
from common import swap_steps


def _result(*, returncode: int = 0, stdout: str = "", stderr: str = ""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class TestMountDeclaration(unittest.TestCase):
    def test_compression_may_follow_any_optional_value(self):
        for spec in (["data", "/srv/data", "btrfs", "compress=zstd"],
                     ["data", "/srv/data", "btrfs", "empty", "compress=zstd"],
                     ["data", "/srv/data", "compress=zstd", "btrfs"]):
            with self.subTest(spec=spec):
                self.assertEqual(parse_storage_mount(spec),
                                 VMStorageMount("data", "/srv/data", "btrfs", compression="zstd"))
        self.assertEqual(parse_storage_mount(["data", "/srv/data"]), VMStorageMount("data", "/srv/data"))

    def test_unusable_declarations_are_rejected(self):
        for options, message in (
            (["compress=zstd"], "requires btrfs"),
            (["xfs", "compress=zstd"], "requires btrfs"),
            (["btrfs", "compress=lzo"], "accepts compress=zstd"),
            (["btrfs", "compress=zstd:16"], "accepts compress=zstd"),
            (["btrfs", "compress=zstd,nodatasum"], "accepts compress=zstd"),
            (["btrfs", "compress=zstd", "compress=zstd:3"], "requires NAME PATH"),
            (["btrfs", "empty", "noatime"], "requires NAME PATH"),
            (["zfs"], "must be ext4"),
        ):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, message):
                parse_storage_mount(["data", "/srv/data", *options])


class TestDiskIdentity(unittest.TestCase):
    def test_swap_retains_legacy_identity_and_rejects_replacement(self):
        from lib.swap_config import SwapDevice
        config = SetupConfig(host="host", username="agent", system_type="server_web")
        prior = {"provider_owned": True, "source": "swap", "serial": "it-swap",
                 "size": "2G", "uuid": "12345678-abcd", "priority": 100}
        disk = {"path": "/dev/sdc", "serial": "it-swap", "fstype": "swap"}
        with (patch.object(swap_steps, "_find_declared_disk", return_value=disk),
              patch.object(swap_steps, "_swap_uuid", return_value=prior["uuid"]) as uuid,
              patch.object(swap_steps, "_wipefs_signatures", return_value=["swap"]),
              patch.object(swap_steps, "_active_swap_inventory", return_value={"/dev/sdc": 100}),
              patch.object(swap_steps, "run") as run):
            record = swap_steps._ensure_swap_device(config, SwapDevice("swap", "swap"), prior)
            self.assertEqual(record["serial"], "it-swap")
            self.assertEqual(record["path"], "/dev/sdc")
            uuid.return_value = "aaaaaaaa-bbbb"
            with self.assertRaisesRegex(RuntimeError, "UUID changed"):
                swap_steps._ensure_swap_device(config, SwapDevice("swap", "swap"), prior)
            disk["serial"] = "bw-swap"
            with self.assertRaisesRegex(RuntimeError, "identity changed"):
                swap_steps._ensure_swap_device(config, SwapDevice("swap", "swap"), prior)
            run.assert_not_called()

    def test_new_serial_preserves_full_maximum_length_name(self):
        self.assertEqual(storage_disk_serial("a" * 17), "bw-" + "a" * 17)
        self.assertEqual(len(storage_disk_serial("a" * 17)), 20)

    @patch("common.storage_steps._lsblk")
    def test_old_and_new_serials_are_discovered_but_ambiguous_pair_is_rejected(self, lsblk):
        for serial in ("it-data", "bw-data"):
            lsblk.return_value = [{"type": "disk", "serial": serial, "size": 2 * 1024**3}]
            self.assertEqual(storage_steps._find_declared_disk("bw-data", "2G")["serial"], serial)
        lsblk.return_value.append({"type": "disk", "serial": "it-data", "size": 2 * 1024**3})
        with self.assertRaisesRegex(RuntimeError, "found 2"):
            storage_steps._find_declared_disk("bw-data", "2G")

    def test_provider_mixed_generation_and_duplicate_identity(self):
        hardware = {name: proxmox_vm.VMDiskHardware(name, True, False) for name in ("data", "new")}
        vm = proxmox_vm._parse_existing_vm(123,
            "scsi1: bulk:old,serial=it-data,size=2G\n"
            "scsi2: bulk:new,serial=bw-new,size=2G\n")
        managed = proxmox_vm._existing_managed_disks(vm, hardware)
        self.assertIn("serial=it-data", managed["data"][1])
        self.assertIn("serial=bw-new", managed["new"][1])
        duplicate = proxmox_vm._parse_existing_vm(123,
            "scsi1: bulk:old,serial=it-data,size=2G\n"
            "scsi2: bulk:other,serial=bw-data,size=2G\n")
        with self.assertRaisesRegex(proxmox_vm.ProvisionError, "multiple provider disks"):
            proxmox_vm._existing_managed_disks(duplicate, hardware)

    def test_state_reader_preserves_serial_and_rejects_corruption(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "vm-storage.json"
            with patch.object(storage_steps, "STORAGE_STATE_FILE", str(path)):
                self.assertEqual(storage_steps._load_storage_state(), {})
                state = {"schema_version": 2, "caches": [], "mounts": [{"name": "data", "serial": "it-data", "uuid": "12345678-abcd"}]}
                path.write_text(json.dumps(state))
                self.assertEqual(storage_steps._load_storage_state(), state)
                state["mounts"].append(state["mounts"][0])
                path.write_text(json.dumps(state))
                with self.assertRaisesRegex(RuntimeError, "Duplicate"):
                    storage_steps._load_storage_state()
                path.write_text("broken")
                with self.assertRaisesRegex(RuntimeError, "Could not read"):
                    storage_steps._load_storage_state()

    def test_incomplete_state_cannot_reset_disk_identities(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'vm-storage.json')
            for state in ({'schema_version': 2}, {'schema_version': 2, 'mounts': []},
                          {'schema_version': 2, 'caches': []},
                          {'schema_version': 1, 'caches': []}):
                with self.subTest(state=state), open(path, 'w') as state_file:
                    json.dump(state, state_file)
                with patch.object(storage_steps, 'STORAGE_STATE_FILE', path):
                    with self.assertRaisesRegex(RuntimeError, 'Invalid managed VM storage'):
                        storage_steps._load_storage_state()

    def test_unsafe_or_oversized_state_is_rejected_without_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            target = os.path.join(directory, 'target')
            with open(target, 'w') as state_file:
                state_file.write(' ' * (1024 * 1024 + 1))
            fifo, link = os.path.join(directory, 'fifo'), os.path.join(directory, 'link')
            os.mkfifo(fifo)
            os.symlink(target, link)
            for path in (target, fifo, link, directory):
                with (self.subTest(path=path), patch.object(storage_steps, 'STORAGE_STATE_FILE', path),
                      patch.object(storage_steps, '_run_capture') as run):
                    with self.assertRaises(RuntimeError):
                        storage_steps._load_storage_state()
                    run.assert_not_called()
            self.assertEqual(os.path.getsize(target), 1024 * 1024 + 1)

    @patch("common.storage_steps._lsblk")
    def test_shared_mapper_can_appear_under_multiple_backing_disks(self, mock_lsblk):
        mapper = {"path": "/dev/mapper/it_data-data", "type": "lvm", "fstype": "ext4"}
        mock_lsblk.return_value = [
            {"path": "/dev/sdb", "children": [mapper]},
            {"path": "/dev/sdc", "children": [mapper.copy()]},
        ]
        self.assertEqual(storage_steps._find_device_by_path(mapper["path"]), mapper)
        mock_lsblk.return_value[1]["children"][0]["fstype"] = "xfs"
        with self.assertRaisesRegex(RuntimeError, "conflicting device"):
            storage_steps._find_device_by_path(mapper["path"])

    @patch("common.storage_steps._lsblk")
    def test_requires_exactly_one_matching_serial(self, mock_lsblk):
        mock_lsblk.return_value = [
            {"type": "disk", "serial": "it-data", "size": 2 * 1024**3},
            {"type": "disk", "serial": "it-data", "size": 2 * 1024**3},
        ]

        with self.assertRaisesRegex(RuntimeError, "exactly one.*found 2"):
            storage_steps._find_declared_disk("it-data", "1G")

    @patch("common.storage_steps._lsblk")
    def test_rejects_disk_smaller_than_declaration(self, mock_lsblk):
        mock_lsblk.return_value = [
            {"type": "disk", "serial": "it-data", "size": 1024**3},
        ]

        with self.assertRaisesRegex(RuntimeError, "smaller than declared"):
            storage_steps._find_declared_disk("it-data", "2G")

    @patch("common.storage_steps.time.sleep")
    @patch("common.storage_steps._run_capture")
    @patch("common.storage_steps._find_declared_disk")
    def test_waits_for_hot_added_disk_to_reach_guest(
        self,
        mock_find,
        mock_run,
        mock_sleep,
    ):
        disk = {"type": "disk", "serial": "it-data", "size": 2 * 1024**3}
        mock_find.side_effect = [
            storage_steps._MissingDeclaredDisk(
                "Expected exactly one VM data disk with serial 'it-data'; found 0"
            ),
            disk,
        ]

        self.assertIs(
            storage_steps._wait_for_declared_disk("it-data", "2G"),
            disk,
        )
        mock_run.assert_called_once_with("udevadm settle", check=False)
        mock_sleep.assert_called_once_with(1)


class TestDiskPreparationSafety(unittest.TestCase):
    def test_new_disk_is_initialized_only_when_blank(self):
        disk = {"path": "/dev/sdb", "type": "disk", "serial": "bw-data", "children": []}
        for change, wipefs, message in (
            ({}, _result(returncode=1, stderr="permission denied"), "Could not inspect"),
            ({}, _result(stdout="ext4\n"), "signatures found: ext4"),
            ({"fstype": "ext4"}, _result(), "Refusing nonblank"),
            ({"pttype": "dos"}, _result(), "Refusing nonblank"),
            ({"mountpoints": ["/srv/other"]}, _result(), "Refusing nonblank"),
        ):
            with (
                self.subTest(change=change, message=message),
                patch.object(storage_steps, "_run_capture", return_value=wipefs) as run,
                self.assertRaisesRegex(RuntimeError, message),
            ):
                storage_steps._data_device("data", disk | change, "bw-data", "2G")
            self.assertTrue(all(item.args[0].startswith("wipefs ") for item in run.call_args_list))

    def test_plain_partition_rejects_partition_below_declared_capacity(self):
        declared_bytes = 128 * 1024**3
        for partition_size in (
            8 * 1024**3,
            declared_bytes - 2 * 1024**2 - 1,
        ):
            with self.subTest(partition_size=partition_size):
                disk = {
                    "path": "/dev/sdb",
                    "type": "disk",
                    "pttype": "gpt",
                    "children": [
                        {
                            "type": "part",
                            "path": "/dev/sdb1",
                            "size": partition_size,
                        }
                    ],
                }

                with patch.object(storage_steps, "_run_capture") as run:
                    with self.assertRaisesRegex(
                        RuntimeError, "partition.*smaller than declared"
                    ):
                        storage_steps._verified_partition(disk, "bw-data", "128G")

                run.assert_not_called()

    def test_plain_partition_allows_normal_gpt_alignment_overhead(self):
        declared_bytes = 128 * 1024**3
        disk = {
            "path": "/dev/sdb",
            "type": "disk",
            "pttype": "gpt",
            "children": [
                {
                    "type": "part",
                    "path": "/dev/sdb1",
                    "size": declared_bytes - 2 * 1024**2,
                }
            ],
        }

        self.assertEqual(
            storage_steps._verified_partition(disk, "bw-data", "128G"),
            "/dev/sdb1",
        )

    def test_plain_partition_rejects_missing_or_invalid_partition_size(self):
        invalid_sizes = (None, "unknown", 0, -1, 1.5, True)
        for size in invalid_sizes:
            with self.subTest(size=size):
                partition = {"type": "part", "path": "/dev/sdb1"}
                if size is not None:
                    partition["size"] = size
                disk = {"path": "/dev/sdb", "pttype": "gpt", "children": [partition]}
                with self.assertRaisesRegex(RuntimeError, "did not report a valid size"):
                    storage_steps._verified_partition(disk, "bw-data", "2G")

    @patch("common.storage_steps._lsblk")
    def test_refuses_existing_wrong_filesystem(self, mock_lsblk):
        mock_lsblk.return_value = [
            {
                "type": "disk",
                "children": [
                    {
                        "type": "part",
                        "path": "/dev/sdb1",
                        "fstype": "xfs",
                    }
                ],
            }
        ]

        with self.assertRaisesRegex(RuntimeError, "contains xfs, expected ext4"):
            storage_steps._ensure_filesystem("/dev/sdb1", "ext4")

    def test_btrfs_declaration_never_adopts_or_reformats_an_ext4_partition(self):
        with (
            patch.object(
                storage_steps,
                "_find_device_by_path",
                return_value={"fstype": "ext4"},
            ),
            patch.object(storage_steps, "_run_capture") as run,
        ):
            with self.assertRaisesRegex(RuntimeError, "contains ext4, expected btrfs"):
                storage_steps._ensure_filesystem("/dev/sdb1", "btrfs")

        run.assert_not_called()

    def test_formats_blank_btrfs_with_single_data_and_dup_metadata(self):
        with (
            patch.object(storage_steps, "_find_device_by_path", return_value={}),
            patch.object(storage_steps, "_wipefs_signatures", return_value=[]),
            patch.object(
                storage_steps, "_filesystem_uuid", return_value="12345678-abcd"
            ),
            patch.object(storage_steps, "_run_capture", return_value=_result()) as run,
        ):
            uuid = storage_steps._ensure_filesystem("/dev/sdb1", "btrfs")

        self.assertEqual(uuid, "12345678-abcd")
        run.assert_has_calls(
            [
                call("mkfs.btrfs -d single -m dup /dev/sdb1"),
                call("udevadm settle"),
            ]
        )

    @patch("common.storage_steps._run_capture")
    def test_findmnt_parent_mount_is_not_accepted(self, mock_run):
        mock_run.return_value = _result(
            stdout=json.dumps(
                {
                    "filesystems": [
                        {"source": "/dev/sda1", "fstype": "ext4", "target": "/"}
                    ]
                }
            )
        )

        self.assertIsNone(storage_steps._mounted_info("/srv/data"))

    @patch("common.storage_steps._run_capture")
    def test_btrfs_top_level_mount_source_is_available_for_uuid_check(self, mock_run):
        mock_run.return_value = _result(
            stdout=json.dumps(
                {
                    "filesystems": [
                        {
                            "source": "/dev/sdb1",
                            "fstype": "btrfs",
                            "target": "/srv/data",
                            "fsroot": "/",
                        }
                    ]
                }
            )
        )

        self.assertEqual(
            storage_steps._mounted_info("/srv/data"),
            ("/dev/sdb1", "btrfs"),
        )
        command = mock_run.call_args.args[0]
        self.assertIn("--nofsroot", command)
        self.assertIn("FSROOT", command)

    @patch("common.storage_steps._run_capture")
    def test_btrfs_nonroot_subvolume_mount_is_rejected(self, mock_run):
        mock_run.return_value = _result(
            stdout=json.dumps(
                {
                    "filesystems": [
                        {
                            "source": "/dev/sdb1[/@data]",
                            "fstype": "btrfs",
                            "target": "/srv/data",
                            "fsroot": "/@data",
                        }
                    ]
                }
            )
        )

        with self.assertRaisesRegex(RuntimeError, "Btrfs subvolume mount"):
            storage_steps._mounted_info("/srv/data")

    def test_btrfs_active_mount_verifies_the_mounted_source_uuid(self):
        mount = VMStorageMount("data", "/srv/data", "btrfs", "empty")
        with (
            patch.object(
                storage_steps,
                "_mounted_info",
                return_value=("/dev/sdb1", "btrfs"),
            ),
            patch.object(
                storage_steps,
                "_filesystem_uuid",
                side_effect=("12345678-abcd", "aaaaaaaa-bbbb"),
            ) as filesystem_uuid,
        ):
            self.assertEqual(
                storage_steps._verify_active_mount(mount, "12345678-abcd"),
                ("/dev/sdb1", "btrfs"),
            )
            with self.assertRaisesRegex(RuntimeError, "expected 12345678-abcd"):
                storage_steps._verify_active_mount(mount, "12345678-abcd")
        filesystem_uuid.assert_has_calls(
            [call("/dev/sdb1"), call("/dev/sdb1")]
        )

    @patch("common.storage_steps._run_capture")
    def test_rejects_uuid_unsafe_for_systemd_unit(self, mock_run):
        mock_run.return_value = _result(stdout="valid-looking%specifier\n")

        with self.assertRaisesRegex(RuntimeError, "filesystem UUID"):
            storage_steps._filesystem_uuid("/dev/sdb1")


class _Interrupted(Exception):
    """Setup stopped before a command that changes storage."""


class _FakeLVM:
    """Track volume groups across the native commands storage setup runs.

    ``stop_before`` interrupts setup before that many changes have been made.
    """

    CHANGES = ("vgcreate", "vgextend", "vgreduce", "pvremove", "lvcreate", "lvconvert", "lvremove")

    def __init__(self, *serials: str) -> None:
        self.disks = {serial: f"/dev/sd{chr(ord('b') + index)}" for index, serial in enumerate(serials)}
        self.labels: dict[str, str] = {}
        self.volumes: dict[str, dict[str, str]] = {}
        self.commands: list[str] = []
        self.stop_before: int | None = None

    def lsblk(self) -> list[dict]:
        return [self.disk(serial) for serial in self.disks]

    def disk(self, serial: str, _size: str = "") -> dict:
        path = self.disks[serial]
        group = self.labels.get(path)
        children = [
            {"type": "lvm", "path": f"/dev/mapper/{group}-{name}"}
            for name in self.volumes.get(group or "", {})
        ]
        return {"type": "disk", "path": path, "serial": serial, "size": 2**40, "children": children,
                "fstype": "LVM2_member" if path in self.labels else None}

    def run(self, command: str, *, check: bool = True):
        del check
        words = shlex.split(command)
        if words[0] in self.CHANGES:
            if self.stop_before is not None and len(self.commands) >= self.stop_before:
                raise _Interrupted(command)
            self.commands.append(command)
            getattr(self, words[0])(words)
        elif words[0] == "pvs":
            return _result(stdout=f"  {self.labels[words[-1]]}\n")
        elif words[0] == "lvs":
            if words[-1] not in self.volumes:
                return _result(returncode=5, stderr="Volume group not found")
            return _result(stdout="".join(
                f"  {name}|{mode}\n" for name, mode in self.volumes[words[-1]].items()))
        elif words[0] not in {"wipefs", "udevadm"}:
            raise AssertionError(f"Unexpected storage command: {command}")
        return _result()

    def vgcreate(self, words):
        assert words[-1] not in self.labels or self.labels[words[-1]] == ""
        self.labels[words[-1]] = words[-2]
        self.volumes[words[-2]] = {}

    def vgextend(self, words):
        assert self.labels.get(words[-1], "") == ""
        assert words[-2] in self.volumes
        self.labels[words[-1]] = words[-2]

    def vgreduce(self, words):
        assert self.labels[words[-1]] == words[-2]
        self.labels[words[-1]] = ""

    def pvremove(self, words):
        assert self.labels[words[-1]] == ""
        del self.labels[words[-1]]

    def lvcreate(self, words):
        name = words[words.index("--name") + 1]
        assert self.labels[words[-1]] == words[-2]
        assert name not in self.volumes[words[-2]]
        self.volumes[words[-2]][name] = ""

    def lvconvert(self, words):
        group = words[-1].split("/")[0]
        if "--uncache" in words:
            assert self.volumes[group]["data"]
            self.volumes[group]["data"] = ""
            return
        assert "cache" in self.volumes[group]
        del self.volumes[group]["cache"]
        self.volumes[group]["data"] = words[words.index("--cachemode") + 1]

    def lvremove(self, words):
        group, name = words[-1].split("/")
        del self.volumes[group][name]


class TestLVMStorage(unittest.TestCase):
    CACHE = VMStorageCache("data", "cache")

    def _lvm(self, *serials: str) -> _FakeLVM:
        lvm = _FakeLVM(*serials)
        self.enterContext(patch.object(storage_steps, "_run_capture", side_effect=lvm.run))
        self.enterContext(patch.object(storage_steps, "_lsblk", side_effect=lvm.lsblk))
        return lvm

    def _attach(self, lvm, **recorded):
        return storage_steps._prepare_lvm_cache(
            self.CACHE, data_disk=lvm.disk("bw-data"), cache_disk=lvm.disk("bw-cache"), **recorded)

    def _repeat_until_done(self, lvm, operation):
        """Stop before each storage change in turn, then let a rerun finish."""
        for stop in range(20):
            lvm.stop_before = stop
            try:
                return operation()
            except _Interrupted:
                continue
        self.fail("Setup never finished after interruptions")

    def test_blank_disk_gets_its_own_volume_after_any_interruption(self):
        lvm = self._lvm("bw-data")
        device, group = self._repeat_until_done(
            lvm, lambda: storage_steps._data_device("data", lvm.disk("bw-data"), "bw-data", "2G"))
        self.assertEqual((device, group), ("/dev/mapper/basaltwater_data-data", "basaltwater_data"))
        self.assertEqual([command.split()[0] for command in lvm.commands], ["vgcreate", "lvcreate"])

    def test_cache_joins_a_new_or_existing_data_volume_after_any_interruption(self):
        for existing in (False, True):
            with self.subTest(existing=existing):
                lvm = self._lvm("bw-data", "bw-cache")
                mounted = None
                if existing:
                    _device, group = storage_steps._data_device("data", lvm.disk("bw-data"), "bw-data", "2G")
                    mounted = {"volume_group": group}
                    lvm.commands.clear()
                record = self._repeat_until_done(lvm, lambda: self._attach(lvm, mounted=mounted))
                self.assertEqual(lvm.volumes, {"basaltwater_data": {"data": "writethrough"}})
                self.assertEqual(record["device"], "/dev/mapper/basaltwater_data-data")
                self.assertEqual(record["cache_serial"], "bw-cache")
                if existing:
                    self.assertFalse(any("/dev/sdb" in command for command in lvm.commands))
                lvm.commands.clear()
                self.assertEqual(self._attach(lvm, prior=record), record)
                self.assertEqual(lvm.commands, [])

    def test_removed_cache_leaves_data_in_place_after_any_interruption(self):
        lvm = self._lvm("bw-data", "bw-cache")
        record = self._attach(lvm)
        lvm.commands.clear()
        self._repeat_until_done(lvm, lambda: storage_steps._remove_lvm_cache(record))
        self.assertEqual(lvm.volumes, {"basaltwater_data": {"data": ""}})
        self.assertIsNone(lvm.disk("bw-cache")["fstype"])
        self.assertTrue(lvm.commands[0].startswith("lvconvert --yes --uncache "))
        lvm.commands.clear()
        storage_steps._remove_lvm_cache(record)
        self.assertEqual(lvm.commands, [])
        self.assertEqual(self._attach(lvm)["mode"], "writethrough")

    def test_retained_volume_group_name_is_recorded_without_relabeling(self):
        lvm = self._lvm("it-data", "it-cache")
        lvm.labels = {"/dev/sdb": "it_data", "/dev/sdc": "it_data"}
        lvm.volumes = {"it_data": {"data": "writethrough"}}
        disks = {"data_disk": lvm.disk("it-data"), "cache_disk": lvm.disk("it-cache")}
        record = storage_steps._prepare_lvm_cache(self.CACHE, **disks)
        self.assertEqual(record["volume_group"], "it_data")
        self.assertEqual(record["data_serial"], "it-data")
        self.assertEqual(record["device"], "/dev/mapper/it_data-data")
        self.assertEqual(storage_steps._prepare_lvm_cache(self.CACHE, prior=record, **disks), record)
        self.assertEqual(lvm.commands, [])

    def test_recorded_storage_is_never_initialized_again(self):
        prior = {"data_name": "data", "cache_name": "cache", "volume_group": "basaltwater_data"}
        for labels, volumes, recorded, message in (
            ({}, {}, {"prior": prior}, "volume group is missing"),
            ({}, {}, {"mounted": {"volume_group": "basaltwater_data"}}, "now blank"),
            ({}, {}, {"mounted": {}}, "now blank"),
            ({"/dev/sdb": "basaltwater_data"}, {"basaltwater_data": {}}, {"prior": prior}, "volume is missing"),
            ({"/dev/sdb": "basaltwater_data"}, {"basaltwater_data": {"data": ""}}, {"prior": prior}, "disk is missing"),
            ({"/dev/sdb": "basaltwater_data", "/dev/sdc": "basaltwater_data"},
             {"basaltwater_data": {"data": ""}}, {"prior": prior}, "cache is missing"),
            ({"/dev/sdb": "other"}, {"other": {}}, {}, "belongs to LVM volume group other"),
            ({"/dev/sdb": "basaltwater_data", "/dev/sdc": "other"},
             {"basaltwater_data": {"data": ""}, "other": {}}, {}, "does not own"),
        ):
            with self.subTest(message=message):
                lvm = self._lvm("bw-data", "bw-cache")
                lvm.labels, lvm.volumes = dict(labels), dict(volumes)
                with self.assertRaisesRegex(RuntimeError, message):
                    self._attach(lvm, **recorded)
                self.assertEqual(lvm.commands, [])

    def test_cache_mode_and_disk_changes_are_refused(self):
        lvm = self._lvm("bw-data", "bw-cache")
        record = self._attach(lvm)
        lvm.commands.clear()
        for cache, message in (
            (VMStorageCache("data", "cache", "writeback"), "expected writeback"),
            (VMStorageCache("data", "other"), "device selection changed"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(RuntimeError, message):
                storage_steps._prepare_lvm_cache(
                    cache, data_disk=lvm.disk("bw-data"), cache_disk=lvm.disk("bw-cache"), prior=record)
        self.assertEqual(lvm.commands, [])

    def test_plain_partition_explains_how_to_get_a_cache(self):
        lvm = self._lvm("bw-data", "bw-cache")
        disk = {"path": "/dev/sdb", "pttype": "gpt", "children": [{"type": "part", "path": "/dev/sdb1"}]}
        with self.assertRaisesRegex(RuntimeError, "plain partition.*copy the data"):
            storage_steps._prepare_lvm_cache(self.CACHE, data_disk=disk, cache_disk=lvm.disk("bw-cache"))
        self.assertEqual(lvm.commands, [])


class TestPrepareMount(unittest.TestCase):
    def test_recorded_identity_or_uuid_drift_never_formats(self):
        with tempfile.TemporaryDirectory() as directory:
            disk = {
                "path": "/dev/sdc",
                "serial": "it-data",
                "pttype": "gpt",
                "children": [
                    {
                        "type": "part",
                        "path": "/dev/sdc1",
                        "size": 2 * 1024**3,
                    }
                ],
            }
            prior = {"serial": "it-data", "uuid": "12345678-abcd"}
            with (patch.object(storage_steps, "_wait_for_declared_disk", return_value=disk),
                  patch.object(storage_steps, "_mounted_info", return_value=None),
                  patch.object(storage_steps, "_filesystem_uuid", return_value="aaaaaaaa-bbbb"),
                  patch.object(storage_steps, "_ensure_filesystem") as format_disk):
                for serial in ("it-data", "bw-data"):
                    disk["serial"] = serial
                    with self.assertRaisesRegex(RuntimeError, "Recorded VM"):
                        storage_steps._prepare_mount(VMStorageMount("data", directory), "2G", "bw-data", "scsi1", prior=prior)
                format_disk.assert_not_called()

    def test_discovery_records_actual_legacy_serial(self):
        with tempfile.TemporaryDirectory() as directory:
            with (patch.object(storage_steps, "_wait_for_declared_disk", return_value={"serial": "it-data"}),
                  patch.object(storage_steps, "_mounted_info", return_value=None),
                  patch.object(storage_steps, "_data_device", return_value=("/dev/sdb1", None)),
                  patch.object(storage_steps, "_ensure_filesystem", return_value="12345678-abcd"),
                  patch.object(storage_steps, "_systemd_mount_unit", return_value="srv-data.mount"),
                  patch.object(storage_steps, "_verify_active_mount", return_value=("/dev/sdb1", "ext4")),
                  patch.object(storage_steps, "_run_capture"),
                  patch.object(storage_steps, "write_text_atomic"),
                  patch.object(storage_steps, "write_json_atomic") as write):
                record = storage_steps._prepare_mount(VMStorageMount("data", directory), "2G", "bw-data", "scsi1")
                self.assertEqual(record["serial"], "it-data")
                self.assertEqual(write.call_args.args[1]["serial"], "it-data")

    def test_nonempty_mount_path_is_rejected_before_disk_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            with open(os.path.join(directory, "existing"), "w", encoding="utf-8") as file_obj:
                file_obj.write("preserve")
            mount = VMStorageMount("agent-data", directory, "ext4", "empty")
            with (
                patch("common.storage_steps._mounted_info", return_value=None),
                patch("common.storage_steps._find_declared_disk") as find_disk,
                patch("common.storage_steps._data_device") as prepare,
            ):
                with self.assertRaisesRegex(RuntimeError, "must be empty"):
                    storage_steps._prepare_mount(
                        mount,
                        "64G",
                        "it-agent-data",
                        "scsi1",
                    )

            find_disk.assert_not_called()
            prepare.assert_not_called()

    def test_writes_native_mount_unit_and_marker_after_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            mount = VMStorageMount("agent-data", directory, "ext4", "empty")
            mounted = ("/dev/sdb1", "ext4")
            with (
                patch("common.storage_steps._find_declared_disk", return_value={}),
                patch(
                    "common.storage_steps._data_device",
                    return_value=("/dev/sdb1", None),
                ),
                patch(
                    "common.storage_steps._ensure_filesystem",
                    return_value="filesystem-uuid",
                ),
                patch(
                    "common.storage_steps._mounted_info",
                    side_effect=[None, mounted],
                ),
                patch(
                    "common.storage_steps._filesystem_uuid",
                    return_value="filesystem-uuid",
                ),
                patch(
                    "common.storage_steps._systemd_mount_unit",
                    return_value="srv-agent.mount",
                ),
                patch("common.storage_steps._run_capture") as mock_run,
                patch("common.storage_steps.write_text_atomic") as mock_text,
                patch("common.storage_steps.write_json_atomic") as mock_json,
            ):
                record = storage_steps._prepare_mount(
                    mount,
                    "64G",
                    "it-agent-data",
                    "scsi1",
                )

        unit_path, unit_text = mock_text.call_args.args[:2]
        self.assertEqual(unit_path, "/etc/systemd/system/srv-agent.mount")
        self.assertIn("What=/dev/disk/by-uuid/filesystem-uuid", unit_text)
        self.assertIn(f"Where={directory}", unit_text)
        self.assertIn("Options=defaults\n", unit_text)
        self.assertIn("RequiredBy=local-fs.target\n", unit_text)
        self.assertNotIn("WantedBy=local-fs.target", unit_text)
        self.assertNotIn("nofail", unit_text)
        mock_run.assert_has_calls(
            [
                call("systemctl daemon-reload"),
                call("systemctl reenable srv-agent.mount"),
                call("systemctl start srv-agent.mount"),
            ]
        )
        self.assertEqual(
            mock_json.call_args.args[0],
            os.path.join(directory, storage_steps.STORAGE_MARKER),
        )
        self.assertEqual(record["uuid"], "filesystem-uuid")
        self.assertEqual(record["bus_slot"], "scsi1")

    def test_btrfs_mount_unit_selects_the_top_level_subvolume(self):
        self.assertIn("Options=defaults,subvolid=5\n", self.btrfs_unit())
        self.assertIn("Options=defaults,subvolid=5,compress=zstd:3\n", self.btrfs_unit("compress=zstd:3"))

    def btrfs_unit(self, *options):
        with tempfile.TemporaryDirectory() as directory:
            mount = parse_storage_mount(["data", directory, "btrfs", *options])
            with (
                patch.object(
                    storage_steps,
                    "_wait_for_declared_disk",
                    return_value={"serial": "it-data"},
                ),
                patch.object(storage_steps, "_mounted_info", return_value=None),
                patch.object(
                    storage_steps, "_data_device", return_value=("/dev/sdb1", None)
                ),
                patch.object(
                    storage_steps,
                    "_ensure_filesystem",
                    return_value="12345678-abcd",
                ),
                patch.object(
                    storage_steps,
                    "_verify_active_mount",
                    return_value=("/dev/sdb1", "btrfs"),
                ),
                patch.object(
                    storage_steps, "_systemd_mount_unit", return_value="srv-data.mount"
                ),
                patch.object(storage_steps, "_run_capture"),
                patch.object(storage_steps, "write_text_atomic") as write_text,
                patch.object(storage_steps, "write_json_atomic"),
            ):
                storage_steps._prepare_mount(
                    mount, "64G", "bw-data", "scsi1"
                )

        return write_text.call_args.args[1]

    def test_rerun_verifies_existing_mount_before_rewriting_unit(self):
        with tempfile.TemporaryDirectory() as directory:
            mount = VMStorageMount("git-data", directory, "xfs", "empty")
            mounted = ("/dev/sdc1", "xfs")
            with (
                patch(
                    "common.storage_steps._find_declared_disk",
                    return_value={"children": [{"type": "part"}]},
                ),
                patch(
                    "common.storage_steps._data_device",
                    return_value=("/dev/sdc1", None),
                ),
                patch(
                    "common.storage_steps._ensure_filesystem",
                    return_value="existing-uuid",
                ),
                patch(
                    "common.storage_steps._mounted_info",
                    side_effect=[mounted, mounted, mounted],
                ),
                patch(
                    "common.storage_steps._filesystem_uuid",
                    return_value="existing-uuid",
                ),
                patch(
                    "common.storage_steps._systemd_mount_unit",
                    return_value="srv-git.mount",
                ),
                patch("common.storage_steps._run_capture") as run,
                patch("common.storage_steps.write_text_atomic"),
                patch("common.storage_steps.write_json_atomic"),
            ):
                storage_steps._prepare_mount(
                    mount,
                    "128G",
                    "it-git-data",
                    "scsi2",
                )

        run.assert_has_calls(
            [
                call("systemctl daemon-reload"),
                call("systemctl reenable srv-git.mount"),
                call("systemctl start srv-git.mount"),
            ]
        )


class TestHardDriveScheduler(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.rule = os.path.join(root, "rules.d/90-basaltwater-hard-drives.rules")
        os.mkdir(os.path.dirname(self.rule))
        self.enterContext(patch.object(storage_steps, "_HARD_DRIVE_RULE", self.rule))

    def test_applies_once_to_disks_that_are_present_and_attached_later(self):
        with patch.object(storage_steps, "_run_capture", return_value=_result()) as run:
            storage_steps._prefer_foreground_work_on_hard_drives()
            self.assertEqual([item.args[0].split()[1] for item in run.call_args_list],
                             ["control", "trigger", "settle"])
            run.reset_mock()
            storage_steps._prefer_foreground_work_on_hard_drives()
            run.assert_not_called()
        with open(self.rule, encoding="utf-8") as stream:
            rule = stream.read()
        lines = rule.splitlines()[1:]
        for line, serial in zip(lines, ("ID_SCSI_SERIAL", "ID_SERIAL_SHORT"), strict=True):
            self.assertIn('ACTION=="add|change"', line)
            # Only disks that setup manages, so never the root disk.
            self.assertIn(f'ENV{{{serial}}}=="bw-*|it-*"', line)
            self.assertIn('ATTR{queue/rotational}=="1", ATTR{queue/scheduler}="bfq"', line)

    def test_setup_continues_when_devices_cannot_be_refreshed(self):
        with (patch.object(storage_steps, "_run_capture", return_value=_result(returncode=1)) as run,
              patch("builtins.print") as output):
            storage_steps._prefer_foreground_work_on_hard_drives()
        run.assert_called_once()
        self.assertIn("after the next restart", output.call_args.args[0])


class TestSetupVMStorage(unittest.TestCase):
    def setUp(self):
        self.missing_packages = self.enterContext(patch.object(storage_steps, "missing_packages", return_value=[]))
        self.schedule = self.enterContext(patch.object(storage_steps, "_prefer_foreground_work_on_hard_drives"))

    def test_btrfs_progs_is_installed_only_for_btrfs_mounts(self):
        self.missing_packages.side_effect = list
        for filesystem in ("ext4", "xfs", "btrfs"):
            with self.subTest(filesystem=filesystem), tempfile.TemporaryDirectory() as root:
                config = SetupConfig(
                    host="host",
                    username="agent",
                    system_type="server_web",
                    machine_type="vm",
                    container_storage=[["data", "bulk", "2G"]],
                    storage_mounts=[["data", "/srv/data", filesystem]],
                )
                with (
                    patch.object(
                        storage_steps,
                        "STORAGE_STATE_FILE",
                        os.path.join(root, "state.json"),
                    ),
                    patch.object(storage_steps, "is_dry_run", return_value=False),
                    patch.object(
                        storage_steps, "_run_capture", return_value=_result()
                    ) as run,
                    patch.object(storage_steps, "_prepare_mount", return_value={}),
                ):
                    storage_steps.setup_vm_storage(config)

                install_command = next(
                    item.args[0]
                    for item in run.call_args_list
                    if item.args[0].startswith("apt-get install")
                )
                self.assertEqual(
                    "btrfs-progs" in install_command,
                    filesystem == "btrfs",
                )

    def test_installed_storage_packages_skip_apt_install(self):
        with tempfile.TemporaryDirectory() as root:
            config = SetupConfig(
                host="host",
                username="agent",
                system_type="server_web",
                machine_type="vm",
                container_storage=[["data", "bulk", "2G"]],
                storage_mounts=[["data", "/srv/data", "ext4"]],
            )
            with (
                patch.object(storage_steps, "STORAGE_STATE_FILE", os.path.join(root, "state.json")),
                patch.object(storage_steps, "is_dry_run", return_value=False),
                patch.object(storage_steps, "_run_capture", return_value=_result()) as run,
                patch.object(storage_steps, "_prepare_mount", return_value={}),
            ):
                storage_steps.setup_vm_storage(config)
            self.missing_packages.assert_called_once()
            run.assert_not_called()
            self.schedule.assert_called_once_with()

    def test_mount_failure_retains_completed_cache_identity(self):
        config = SetupConfig(host='host', username='agent', system_type='server_web',
                             container_storage=[['data', 'bulk', '2G'], ['cache', 'fast', '1G']],
                             storage_mounts=[['data', '/srv/data']], storage_caches=[['data', 'cache']])
        cache = {'data_name': 'data', 'cache_name': 'cache', 'mode': 'writethrough',
                 'volume_group': 'basaltwater_data', 'device': '/dev/mapper/basaltwater_data-data',
                 'data_serial': 'bw-data', 'cache_serial': 'bw-cache'}
        with (tempfile.TemporaryDirectory() as root,
              patch.object(storage_steps, 'STORAGE_STATE_FILE', os.path.join(root, 'state.json')),
              patch.object(storage_steps, 'is_dry_run', return_value=False),
              patch.object(storage_steps, '_run_capture', return_value=_result()),
              patch.object(storage_steps, '_find_declared_disk', return_value={}),
              patch.object(storage_steps, '_prepare_lvm_cache', return_value=cache),
              patch.object(storage_steps, '_prepare_mount', side_effect=RuntimeError('mount failed'))):
            with self.assertRaisesRegex(RuntimeError, 'mount failed'):
                storage_steps.setup_vm_storage(config)
            state = storage_steps._load_storage_state()
            self.assertEqual(state['mounts'], [])
            self.assertEqual(state['caches'][0]['data_serial'], 'bw-data')
            self.assertEqual(state['caches'][0]['volume_group'], 'basaltwater_data')

    def test_later_mount_failure_retains_completed_and_previous_identities(self):
        from pathlib import Path

        config = SetupConfig(host='host', username='agent', system_type='server_web',
                             container_storage=[['first', 'bulk', '2G'], ['second', 'bulk', '2G']],
                             storage_mounts=[['first', '/srv/first'], ['second', '/srv/second']])
        completed = {'name': 'first', 'serial': 'bw-first', 'uuid': '12345678-abcd'}
        retained = {'name': 'retained', 'serial': 'bw-retained', 'uuid': 'aaaaaaaa-bbbb'}
        with (tempfile.TemporaryDirectory() as root,
              patch.object(storage_steps, 'STORAGE_STATE_FILE', os.path.join(root, 'state.json')),
              patch.object(storage_steps, 'is_dry_run', return_value=False),
              patch.object(storage_steps, '_run_capture', return_value=_result()),
              patch.object(storage_steps, '_prepare_mount', side_effect=[completed, RuntimeError('second failed')])):
            storage_steps._write_storage_state([retained], [])
            with self.assertRaisesRegex(RuntimeError, 'second failed'):
                storage_steps.setup_vm_storage(config)
            state = json.loads(Path(storage_steps.STORAGE_STATE_FILE).read_text())
            self.assertEqual({record['name'] for record in state['mounts']}, {'first', 'retained'})
            self.assertEqual(next(item for item in state['mounts'] if item['name'] == 'first')['uuid'], completed['uuid'])
            self.assertEqual(storage_steps._load_storage_state(), state)

    def test_cached_origin_mount_uses_mapper_and_records_cache_state(self):
        config = SetupConfig(
            host="host",
            username="deploy",
            system_type="server_web",
            machine_type="vm",
            container_storage=[
                ["root", "local-lvm", "32G"],
                ["data", "bulk-lvm", "3T"],
                ["data-cache", "local-lvm", "128G"],
            ],
            storage_mounts=[["data", "/srv/data", "xfs"]],
            storage_caches=[["data", "data-cache"]],
        )
        disks = {
            "bw-data": {"path": "/dev/sdb", "serial": "it-data"},
            "bw-data-cache": {"path": "/dev/sdc", "serial": "it-data-cache"},
        }
        cache_record = {
            "data_name": "data",
            "cache_name": "data-cache",
            "device": "/dev/mapper/it_data-data",
        }

        with (
            patch("common.storage_steps.is_dry_run", return_value=False),
            patch("common.storage_steps._load_storage_state", return_value={}),
            patch("common.storage_steps._run_capture", return_value=_result()),
            patch(
                "common.storage_steps._find_declared_disk",
                side_effect=lambda serial, _size: disks[serial],
            ),
            patch(
                "common.storage_steps._prepare_lvm_cache",
                return_value=cache_record.copy(),
            ) as prepare_cache,
            patch(
                "common.storage_steps._prepare_mount",
                return_value={"name": "data"},
            ) as prepare_mount,
            patch("common.storage_steps.write_json_atomic") as write_state,
        ):
            storage_steps.setup_vm_storage(config)

        prepare_cache.assert_called_once()
        self.assertEqual(
            prepare_mount.call_args.kwargs["cache_record"]["device"],
            "/dev/mapper/it_data-data",
        )
        self.assertEqual(
            prepare_mount.call_args.kwargs["cache_record"]["cache_pool"],
            "local-lvm",
        )
        state = write_state.call_args.args[1]
        self.assertEqual(state["schema_version"], 2)
        self.assertEqual(state["caches"][0]["data_pool"], "bulk-lvm")


class TestDeclaredMountAssertion(unittest.TestCase):
    def test_non_normalized_paths_are_rejected_before_mount_matching(self):
        config = SetupConfig(
            host="host",
            username="git",
            system_type="server_web",
            storage_mounts=[["git-data", "/srv/data"]],
        )
        paths = (
            "/srv/data/../outside-gogs",
            "/srv/data/./gogs",
            "/srv/data//gogs",
            "//srv/data/gogs",
            "/srv/data/gogs/",
        )

        with (
            patch.object(storage_steps, "_verify_active_mount") as verify,
            patch.object(storage_steps, "read_json_file") as read_marker,
        ):
            for path in paths:
                with self.subTest(path=path):
                    with self.assertRaisesRegex(ValueError, "normalized absolute path"):
                        storage_steps.assert_declared_storage_mount(config, path)

        verify.assert_not_called()
        read_marker.assert_not_called()

    def test_marker_symlinks_and_special_files_block_application_writes(self):
        with tempfile.TemporaryDirectory() as root:
            marker = os.path.join(root, storage_steps.STORAGE_MARKER)
            target = os.path.join(root, 'target.json')
            with open(target, 'w') as state_file:
                json.dump({'name': 'data', 'uuid': '12345678-abcd'}, state_file)
            config = SetupConfig(host='host', username='agent', system_type='server_web',
                                 storage_mounts=[['data', root]])
            for special in ('link', 'fifo'):
                if special == 'link':
                    os.symlink(target, marker)
                else:
                    os.mkfifo(marker)
                with self.subTest(special=special), patch.object(storage_steps, '_verify_active_mount') as verify:
                    with self.assertRaises(RuntimeError):
                        storage_steps.assert_declared_storage_mount(config, root)
                    verify.assert_not_called()
                os.unlink(marker)

    def test_application_write_requires_matching_active_mount(self):
        with tempfile.TemporaryDirectory() as directory:
            marker_path = os.path.join(directory, storage_steps.STORAGE_MARKER)
            with open(marker_path, "w", encoding="utf-8") as file_obj:
                json.dump({"name": "agent-data", "uuid": "data-uuid"}, file_obj)
            config = SetupConfig(
                host="host",
                username="agent",
                system_type="workstation_dev",
                storage_mounts=[["agent-data", directory]],
            )

            with patch("common.storage_steps._verify_active_mount") as verify:
                storage_steps.assert_declared_storage_mount(
                    config,
                    os.path.join(directory, "repos"),
                )

        verify.assert_called_once_with(
            VMStorageMount("agent-data", directory, "ext4", "empty"),
            "data-uuid",
        )

    def test_missing_marker_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            config = SetupConfig(
                host="host",
                username="git",
                system_type="server_web",
                storage_mounts=[["git-data", directory]],
            )

            with self.assertRaisesRegex(RuntimeError, "marker is missing"):
                storage_steps.assert_declared_storage_mount(config, directory)


if __name__ == "__main__":
    unittest.main()
