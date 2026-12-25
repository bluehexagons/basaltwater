"""Tests for fail-closed VM data-disk setup."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import call, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from common import storage_steps
from lib.config import SetupConfig
from lib.vm_storage import VMStorageCache, VMStorageMount
from lib.vm_storage import storage_disk_serial
from lib.proxmox import vm as proxmox_vm
from common import swap_steps


def _result(*, returncode: int = 0, stdout: str = "", stderr: str = ""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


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
    @patch("common.storage_steps._run_capture")
    def test_failed_signature_scan_never_partitions_disk(self, mock_run):
        mock_run.return_value = _result(returncode=1, stderr="permission denied")
        with self.assertRaisesRegex(RuntimeError, "Could not inspect"):
            storage_steps._partition_for_mount(
                {"path": "/dev/sdb", "children": []}, "it-data", "2G"
            )
        self.assertEqual(mock_run.call_count, 1)
        self.assertTrue(mock_run.call_args.args[0].startswith("wipefs "))

    @patch("common.storage_steps._wipefs_signatures", return_value=["ext4"])
    def test_refuses_signatures_on_unpartitioned_disk(self, _signatures):
        disk = {
            "path": "/dev/sdb",
            "type": "disk",
            "size": 2 * 1024**3,
            "serial": "it-data",
            "children": [],
        }

        with self.assertRaisesRegex(RuntimeError, "signatures found: ext4"):
            storage_steps._partition_for_mount(disk, "it-data", "2G")

    def test_partition_for_mount_rejects_partition_below_declared_capacity(self):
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
                        storage_steps._partition_for_mount(disk, "bw-data", "128G")

                run.assert_not_called()

    def test_partition_for_mount_allows_normal_gpt_alignment_overhead(self):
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
            storage_steps._partition_for_mount(disk, "bw-data", "128G"),
            "/dev/sdb1",
        )

    def test_partition_for_mount_rejects_missing_or_invalid_partition_size(self):
        invalid_sizes = (None, "unknown", 0, -1, 1.5, True)
        for size in invalid_sizes:
            with self.subTest(size=size):
                partition = {"type": "part", "path": "/dev/sdb1"}
                if size is not None:
                    partition["size"] = size
                disk = {"path": "/dev/sdb", "pttype": "gpt", "children": [partition]}
                with self.assertRaisesRegex(RuntimeError, "did not report a valid size"):
                    storage_steps._partition_for_mount(disk, "bw-data", "2G")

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


class TestLVMCachePreparation(unittest.TestCase):
    @patch("common.storage_steps._find_device_by_path", return_value={"type": "lvm"})
    @patch("common.storage_steps._run_capture")
    def test_discovers_and_records_legacy_vg_without_relabeling(self, run, _find):
        def result(command, **_kwargs):
            return _result(stdout="it_data\n" if command.startswith("pvs ") else "writethrough\n")
        run.side_effect = result
        disks = {"data_disk": {"path": "/dev/sdb", "fstype": "LVM2_member", "serial": "it-data"},
                 "cache_disk": {"path": "/dev/sdc", "fstype": "LVM2_member", "serial": "it-cache"}}
        record = storage_steps._prepare_lvm_cache(VMStorageCache("data", "cache"), **disks)
        self.assertEqual(record["volume_group"], "it_data")
        self.assertEqual(record["data_serial"], "it-data")
        self.assertEqual(record["device"], "/dev/mapper/it_data-data")
        self.assertTrue(all(item.args[0].startswith(("pvs ", "lvs ")) for item in run.call_args_list))
        run.reset_mock()
        storage_steps._prepare_lvm_cache(VMStorageCache("data", "cache"), prior=record, **disks)
        self.assertTrue(all(item.args[0].startswith(("pvs ", "lvs ")) for item in run.call_args_list))

    @patch("common.storage_steps._run_capture", return_value=_result(returncode=5))
    def test_missing_recorded_cache_never_initializes_disks(self, run):
        with self.assertRaisesRegex(RuntimeError, "Recorded LVM cache is missing"):
            storage_steps._prepare_lvm_cache(VMStorageCache("data", "cache"),
                data_disk={"path": "/dev/sdb"}, cache_disk={"path": "/dev/sdc"},
                prior={"volume_group": "it_data", "cache_name": "cache"})
        self.assertEqual(run.call_count, 1)

    @patch("common.storage_steps._find_device_by_path", return_value={"type": "lvm"})
    @patch("common.storage_steps._wipefs_signatures", return_value=[])
    @patch("common.storage_steps._run_capture")
    def test_creates_writethrough_cache_from_two_blank_disks(
        self,
        mock_run,
        _wipefs,
        _find_device,
    ):
        def run_side_effect(command: str, **_kwargs: object):
            if command.startswith("lvs "):
                return _result(returncode=5)
            return _result()

        mock_run.side_effect = run_side_effect
        record = storage_steps._prepare_lvm_cache(
            VMStorageCache("data", "cache"),
            data_disk={"path": "/dev/sdb", "children": []},
            cache_disk={"path": "/dev/sdc", "children": []},
        )

        commands = [item.args[0] for item in mock_run.call_args_list]
        self.assertIn(
            "pvcreate --yes --zero y -- /dev/sdb /dev/sdc",
            commands,
        )
        self.assertIn(
            "lvconvert --yes --type cache --cachevol basaltwater_data/cache "
            "--cachemode writethrough basaltwater_data/data",
            commands,
        )
        self.assertEqual(record["device"], "/dev/mapper/basaltwater_data-data")

    @patch("common.storage_steps._find_device_by_path", return_value={"type": "lvm"})
    @patch("common.storage_steps._wipefs_signatures", return_value=[])
    @patch("common.storage_steps._run_capture")
    def test_failed_conversion_removes_new_vg_and_pvs(
        self,
        mock_run,
        _wipefs,
        _find_device,
    ):
        def run_side_effect(command: str, **_kwargs: object):
            if command.startswith("lvs "):
                return _result(returncode=5)
            if command.startswith("lvconvert "):
                raise RuntimeError("conversion failed")
            return _result()

        mock_run.side_effect = run_side_effect

        with self.assertRaisesRegex(RuntimeError, "conversion failed"):
            storage_steps._prepare_lvm_cache(
                VMStorageCache("data", "cache"),
                data_disk={"path": "/dev/sdb", "children": []},
                cache_disk={"path": "/dev/sdc", "children": []},
            )

        commands = [item.args[0] for item in mock_run.call_args_list]
        self.assertIn("vgremove --yes --force basaltwater_data", commands)
        self.assertIn(
            "pvremove --yes -- /dev/sdb /dev/sdc",
            commands,
        )

    @patch("common.storage_steps._wipefs_signatures", return_value=[])
    @patch("common.storage_steps._run_capture")
    def test_failed_pv_creation_or_vg_cleanup_preserves_pv_labels(self, mock_run, _wipefs):
        for failed_command in ("pvcreate ", "vgremove "):
            with self.subTest(failed_command=failed_command):
                mock_run.reset_mock()

                def run_side_effect(command, **_kwargs):
                    if command.startswith("lvs "):
                        return _result(returncode=5)
                    if command.startswith("pvcreate ") and failed_command == "pvcreate ":
                        raise RuntimeError("creation failed")
                    if command.startswith("lvconvert "):
                        raise RuntimeError("conversion failed")
                    if command.startswith("vgremove "):
                        return _result(returncode=5)
                    return _result()

                mock_run.side_effect = run_side_effect
                with self.assertRaises(RuntimeError):
                    storage_steps._prepare_lvm_cache(
                        VMStorageCache("data", "cache"),
                        data_disk={"path": "/dev/sdb", "children": []},
                        cache_disk={"path": "/dev/sdc", "children": []},
                    )
                self.assertFalse(any(
                    item.args[0].startswith("pvremove ") for item in mock_run.call_args_list
                ))

    @patch("common.storage_steps._find_device_by_path", return_value={"type": "lvm"})
    @patch("common.storage_steps._verify_lvm_physical_volume")
    @patch("common.storage_steps._run_capture")
    def test_rerun_verifies_existing_cache_mode_and_pvs(
        self,
        mock_run,
        mock_verify_pv,
        _find_device,
    ):
        mock_run.return_value = _result(stdout=" writethrough \n")

        storage_steps._prepare_lvm_cache(
            VMStorageCache("data", "cache"),
            data_disk={"path": "/dev/sdb", "children": [{"type": "lvm"}]},
            cache_disk={"path": "/dev/sdc", "children": [{"type": "lvm"}]},
        )

        self.assertEqual(mock_verify_pv.call_count, 2)

    @patch("common.storage_steps._run_capture")
    def test_rejects_cache_mode_drift(self, mock_run):
        mock_run.return_value = _result(stdout="writeback\n")

        with self.assertRaisesRegex(RuntimeError, "expected writethrough"):
            storage_steps._prepare_lvm_cache(
                VMStorageCache("data", "cache"),
                data_disk={"path": "/dev/sdb"},
                cache_disk={"path": "/dev/sdc"},
            )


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
                  patch.object(storage_steps, "_partition_for_mount", return_value="/dev/sdb1"),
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
                patch("common.storage_steps._partition_for_mount") as partition,
            ):
                with self.assertRaisesRegex(RuntimeError, "must be empty"):
                    storage_steps._prepare_mount(
                        mount,
                        "64G",
                        "it-agent-data",
                        "scsi1",
                    )

            find_disk.assert_not_called()
            partition.assert_not_called()

    def test_writes_native_mount_unit_and_marker_after_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            mount = VMStorageMount("agent-data", directory, "ext4", "empty")
            mounted = ("/dev/sdb1", "ext4")
            with (
                patch("common.storage_steps._find_declared_disk", return_value={}),
                patch(
                    "common.storage_steps._partition_for_mount",
                    return_value="/dev/sdb1",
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
        with tempfile.TemporaryDirectory() as directory:
            mount = VMStorageMount("data", directory, "btrfs", "empty")
            with (
                patch.object(
                    storage_steps,
                    "_wait_for_declared_disk",
                    return_value={"serial": "it-data"},
                ),
                patch.object(storage_steps, "_mounted_info", return_value=None),
                patch.object(
                    storage_steps, "_partition_for_mount", return_value="/dev/sdb1"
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

        self.assertIn("Options=defaults,subvolid=5\n", write_text.call_args.args[1])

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
                    "common.storage_steps._partition_for_mount",
                    return_value="/dev/sdc1",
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


class TestSetupVMStorage(unittest.TestCase):
    def test_btrfs_progs_is_installed_only_for_btrfs_mounts(self):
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
                        storage_steps,
                        "missing_packages",
                        side_effect=lambda pkgs: list(pkgs),
                    ),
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
                patch.object(storage_steps, "missing_packages", return_value=[]),
                patch.object(storage_steps, "_run_capture", return_value=_result()) as run,
                patch.object(storage_steps, "_prepare_mount", return_value={}),
            ):
                storage_steps.setup_vm_storage(config)
            run.assert_not_called()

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
            prepare_mount.call_args.kwargs["prepared_device"],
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
