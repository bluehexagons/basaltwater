"""Exercise converted build toolchain disposal and later local provisioning."""

from __future__ import annotations

from contextlib import nullcontext
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lib import managed_storage, storage_pressure
from lib.builds import storage_maintenance as build_storage_maintenance
from lib.deployment import DeploymentOrchestrator
from lib.maintenance_defaults import build_node_restore_marker


class BuildRuntimeCleanupTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.runtime_uid = os.geteuid() or 65534
        self.runtime_gid = os.getegid() or 65534
        self.names = ("build-converted", "build-local", "build-custom")
        accounts = []
        for name in self.names:
            home = self.directory / name
            runtime = self.runtime(name)
            (runtime / "bin").mkdir(parents=True)
            (runtime / "bin/node").write_text("node fixture")
            (runtime / "lib/node_modules/npm").mkdir(parents=True)
            (home / ".nvm/nvm.sh").write_text("nvm fixture")
            if name == "build-custom":
                (runtime / "lib/node_modules/custom-tool").mkdir()
            for directory, subdirs, files in os.walk(home):
                Path(directory).chmod(0o755)
                for path in [Path(directory), *(Path(directory) / item for item in subdirs + files)]:
                    os.chown(path, self.runtime_uid, self.runtime_gid)
            accounts.append(SimpleNamespace(pw_name=name, pw_uid=self.runtime_uid,
                                            pw_gid=self.runtime_gid, pw_dir=str(home)))
        config = self.directory / "target.json"
        config.touch()
        self.enterContext(patch("common.service_tools.build_target.DEFAULT_CONFIG", str(config)))
        self.lease = self.enterContext(patch("lib.builds.target_maintenance.target_maintenance", side_effect=nullcontext))
        self.verify = self.enterContext(patch.object(build_storage_maintenance, "converted_build_accounts",
                                                     return_value={"build-converted", "build-custom"}))
        self.enterContext(patch.object(managed_storage, "BUILD_HOMES", str(self.directory)))
        self.enterContext(patch.object(managed_storage, "accounts", return_value=accounts))
        self.enterContext(patch.object(managed_storage, "activity", return_value=None))
        self.enterContext(patch.object(managed_storage, "filesystem", return_value={"mount": "/", "free_bytes": 0}))
        self.enterContext(patch.object(storage_pressure, "_process_uids", return_value={self.runtime_uid}))
        self.enterContext(patch.object(storage_pressure, "trusted_path", return_value=True))
        self.in_use = self.enterContext(patch.object(storage_pressure, "process_uses_path", return_value=False))

    def runtime(self, name):
        return self.directory / name / ".nvm/versions/node/v24.22.1"

    def marker(self, name):
        return self.directory / f".{name}.restore-node"

    def test_preview_and_apply_only_reclaim_a_converted_standard_runtime(self):
        preview = storage_pressure.clean_build_versions(target=1, apply=False)
        self.assertEqual({row["status"] for row in preview}, {"preview", "deferred"})
        self.assertTrue(all(self.runtime(name).exists() for name in self.names))
        self.assertFalse(self.marker("build-converted").exists())
        result = storage_pressure.clean_build_versions(target=1, apply=True)
        self.assertEqual([row["path"] for row in result if row["status"] == "cleaned"], [str(self.runtime("build-converted"))])
        self.assertTrue(self.marker("build-converted").is_file())
        self.assertTrue((self.directory / "build-converted/.nvm/nvm.sh").is_file())
        self.assertTrue(self.runtime("build-custom").is_dir())
        self.assertTrue(self.runtime("build-local").is_dir())

    def test_pressure_on_another_mount_does_not_open_the_target(self):
        self.assertEqual(storage_pressure.clean_build_versions(target=0, apply=True, requirements={
            "/tmp": {"required_bytes": 1, "required_inodes": 0},
        }), [])
        self.lease.assert_not_called()
        self.verify.assert_not_called()

    def test_active_use_or_missing_conversion_preserves_the_runtime(self):
        self.in_use.return_value = True
        storage_pressure.clean_build_versions(target=1, apply=True)
        self.assertFalse(self.marker("build-converted").exists())
        self.in_use.return_value = False
        self.verify.return_value = set()
        storage_pressure.clean_build_versions(target=1, apply=True)
        self.assertTrue(self.runtime("build-converted").is_dir())

    def test_mount_inside_version_prevents_reclamation(self):
        with patch.object(storage_pressure, "_mounts", return_value={str(self.runtime("build-converted") / "lib"): "tmpfs"}):
            storage_pressure.clean_build_versions(target=1, apply=True)
        self.assertTrue(self.runtime("build-converted").is_dir())
        self.assertFalse(self.marker("build-converted").exists())


class ConversionProofTests(unittest.TestCase):
    def test_requires_completed_conversion_and_current_on_disk_prebuilt_release(self):
        with tempfile.TemporaryDirectory() as directory:
            release_root = str(Path(directory) / "site")
            snapshot = {"state": "completed", "applications": {"web": {"root": release_root}}}
            record = dict(root=release_root, request={"project": "site", "source": {"revision": "a" * 40}},
                          operation_id="b" * 32, generation=1, artifact_sha256="c" * 64)
            configuration = dict(roots=dict(artifacts=directory, releases=directory, verify=directory, admission=directory),
                                 max_records=32, max_bytes=10,
                                 policy={"applications": {"web": {"deployment_root": release_root, "project": "site"}}})
            metadata = json.dumps({"git_url": "https://basaltwater.invalid/site.git", "commit_hash": "a" * 40}).encode()
            with patch("lib.builds.conversion._load", return_value=snapshot), \
                 patch("common.service_tools.build_target.load_config", return_value=configuration), \
                 patch("lib.builds.target_artifacts.BuildTargetArtifactStore"), \
                 patch("lib.builds.target_activation.TargetReleaseActivator") as activator, \
                 patch("lib.builds.target_maintenance.read_protected", return_value=metadata) as read:
                activator.return_value._load.return_value = {"applications": {"web": record}}
                self.assertEqual(build_storage_maintenance.converted_build_accounts(), {"build-site"})
                check = activator.return_value.check_expected_releases
                self.assertEqual(check.call_args.kwargs["expected_releases"], [dict(
                    application="web", operation_id="b" * 32, generation=1, artifact_sha256="c" * 64)])
                check.side_effect = ValueError("Admission is superseded")
                self.assertEqual(build_storage_maintenance.converted_build_accounts(), set())
                check.reset_mock()
                read.return_value = metadata.replace(b"basaltwater.invalid", b"source.example.com")
                self.assertEqual(build_storage_maintenance.converted_build_accounts(), set())
                snapshot["state"] = "captured"
                read.return_value = metadata
                self.assertEqual(build_storage_maintenance.converted_build_accounts(), set())
                check.assert_not_called()


class LocalToolchainRestoreTests(unittest.TestCase):
    def test_restore_retries_until_baseline_and_project_install_succeed(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "build-site"
            nvm = home / ".nvm"
            nvm.mkdir(parents=True)
            (nvm / "nvm.sh").touch()
            marker = Path(build_node_restore_marker(str(home)))
            marker.touch()
            manager = DeploymentOrchestrator()
            resolved = subprocess.CompletedProcess([], 0, "v24.22.1", "")
            failed = subprocess.CompletedProcess([], 1, "", "download failed")
            with patch.object(manager, "_build_home", return_value=str(home)), \
                 patch.object(manager, "_run_build_node_cli", side_effect=[resolved, failed, resolved, resolved]), \
                 patch("common.common_steps.install_node_for_user") as baseline:
                with self.assertRaisesRegex(RuntimeError, "download failed"):
                    manager._prepare_build_toolchain(directory, "build-site", ["node"])
                self.assertTrue(marker.is_file())
                manager._prepare_build_toolchain(directory, "build-site")
                self.assertEqual(baseline.call_count, 2)
                baseline.assert_called_with("build-site", str(home))
                self.assertFalse(marker.exists())
