"""Tests for freshness and verification of Proxmox backup evidence."""

from __future__ import annotations

import json
import subprocess
import unittest
from unittest.mock import patch

from lib.proxmox_backup import ProxmoxBackupError, audit_backups
from lib.proxmox_hosts import ProxmoxHost


class TestBackupAudit(unittest.TestCase):
    def setUp(self) -> None:
        self.host = ProxmoxHost("pve", "192.0.2.1")
        self.snapshot = "backup/vm/101/2026-01-15T02:00:00Z"
        self.now = 1768446000
        self.responses = {
            "/nodes/$(hostname -s)/storage": [
                {"storage": pool, "active": 1, "content": "backup"}
                for pool in ("primary", "recovery", "local")
            ],
            "/storage/primary": {"type": "pbs", "server": "pbs.example.test"},
            "/storage/recovery": {"type": "pbs", "server": "recovery.example.test"},
            "/storage/local": {"type": "dir"},
            "/nodes/$(hostname -s)/storage/primary/content": [self.archive("primary")],
            "/nodes/$(hostname -s)/storage/recovery/content": [self.archive("recovery")],
            "/nodes/$(hostname -s)/storage/local/content": [
                self.archive("local", volid="local:backup/vzdump-qemu-101-2026_01_15-02_00_00.vma.zst",
                             format="vma.zst", verification=None),
            ],
        }
        self.enterContext(patch("lib.proxmox_backup.time.time", return_value=self.now))
        self.enterContext(patch("lib.proxmox_backup._ssh_run", side_effect=self.ssh))

    def archive(self, pool, **changes):
        upid = f"UPID:pbs-{pool}:00004F37:0039E469:00000000:69689D30:verificationjob:store\\x3ajob:root@pam:"
        return {"vmid": 101, "volid": f"{pool}:{self.snapshot}", "size": 1024,
                "ctime": self.now - 3600, "format": "pbs-vm", "verification": {"state": "ok", "upid": upid}, **changes}

    def ssh(self, _address, _user, _opts, command, **_kwargs):
        path = command.removeprefix("pvesh get ").split(" --", 1)[0]
        return subprocess.CompletedProcess([command], 0, json.dumps(self.responses[path]), "")

    def test_verified_snapshot_on_distinct_pbs_server(self) -> None:
        report = audit_backups(self.host, 101, "primary", max_age_hours=1, offsite_storage="recovery")
        self.assertTrue(report["healthy"])
        self.assertEqual(report["age_seconds"], 3600)
        self.assertEqual(report["offsite_volume"], f"recovery:{self.snapshot}")
        self.assertEqual(report["offsite_verification"], "ok")
        self.assertNotIn("root@pam", json.dumps(report))

    def test_copied_verification_from_source_is_not_independent(self) -> None:
        primary = self.responses["/nodes/$(hostname -s)/storage/primary/content"][0]["verification"]
        recovery = self.responses["/nodes/$(hostname -s)/storage/recovery/content"][0]["verification"]
        for upid in (primary["upid"], primary["upid"].replace("00004F37", "00003A30")):
            with self.subTest(upid=upid):
                recovery["upid"] = upid
                report = audit_backups(self.host, 101, "primary", offsite_storage="recovery")
                self.assertFalse(report["healthy"])
                self.assertIn("names the primary verification node", report["issues"][0])

    def test_successful_state_requires_a_native_verification_task_id(self) -> None:
        primary = self.responses["/nodes/$(hostname -s)/storage/primary/content"][0]["verification"]
        recovery = self.responses["/nodes/$(hostname -s)/storage/recovery/content"][0]["verification"]
        primary.pop("upid")
        recovery["upid"] = recovery["upid"].replace(":verificationjob:", ":backup:")
        report = audit_backups(self.host, 101, "primary", offsite_storage="recovery")
        self.assertFalse(report["healthy"])
        self.assertEqual(report["issues"], [
            "Newest backup has no valid PBS verification task ID",
            "Off-site copy has no valid PBS verification task ID",
        ])

    def test_failed_and_missing_verification_fail_policy(self) -> None:
        self.responses["/nodes/$(hostname -s)/storage/primary/content"][0]["verification"] = {"state": "failed"}
        self.responses["/nodes/$(hostname -s)/storage/recovery/content"][0].pop("verification")
        report = audit_backups(self.host, 101, "primary", offsite_storage="recovery")
        self.assertFalse(report["healthy"])
        self.assertEqual(report["verification"], "failed")
        self.assertEqual(len(report["issues"]), 2)

    def test_same_timestamp_with_different_contents_is_not_copy_evidence(self) -> None:
        self.responses["/nodes/$(hostname -s)/storage/recovery/content"][0]["size"] += 1
        report = audit_backups(self.host, 101, "primary", offsite_storage="recovery")
        self.assertFalse(report["healthy"])
        self.assertIsNone(report["offsite_volume"])

    def test_rejects_alias_to_same_configured_fingerprint(self) -> None:
        for storage in ("primary", "recovery"):
            self.responses[f"/storage/{storage}"]["fingerprint"] = "AB:CD"
        with self.assertRaisesRegex(ProxmoxBackupError, "different PBS server"):
            audit_backups(self.host, 101, "primary", offsite_storage="recovery")

    def test_local_archive_age_and_empty_latest(self) -> None:
        local = self.responses["/nodes/$(hostname -s)/storage/local/content"]
        local[0]["ctime"] -= 1
        self.assertFalse(audit_backups(self.host, 101, "local", max_age_hours=1)["healthy"])
        self.assertTrue(audit_backups(self.host, 101, "local")["healthy"])
        latest = self.archive("local", volid="local:backup/new.vma.zst", ctime=self.now, size=0)
        local.append(latest)
        report = audit_backups(self.host, 101, "local")
        self.assertEqual(report["volume"], latest["volid"])
        self.assertEqual(report["issues"], ["Newest backup is empty"])

    def test_reused_vmid_requires_an_archive_type_when_both_are_present(self) -> None:
        made_for_container = self.archive(
            "primary", volid="primary:backup/ct/101/2026-01-15T03:00:00Z", format="pbs-ct", ctime=self.now,
        )
        self.responses["/nodes/$(hostname -s)/storage/primary/content"].append(made_for_container)
        with self.assertRaisesRegex(ProxmoxBackupError, "Select one with --guest-type"):
            audit_backups(self.host, 101, "primary")
        vm = audit_backups(self.host, 101, "primary", guest_type="qemu")
        self.assertEqual(vm["volume"], f"primary:{self.snapshot}")
        ct = audit_backups(self.host, 101, "primary", guest_type="lxc")
        self.assertEqual(ct["volume"], made_for_container["volid"])
