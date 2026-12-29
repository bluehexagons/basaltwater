"""Verify service interpreter provenance before executing downloaded code."""

from __future__ import annotations

import hashlib
import io
import json
import os
from contextlib import nullcontext
from pathlib import Path
import stat
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lib import service_node


class ServiceNodeTests(unittest.TestCase):
    version = "v24.24.0"

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.current = self.root / "current"
        self.enterContext(patch.object(service_node, "SERVICE_NODE_PARENT", str(self.root)))
        self.enterContext(patch.object(service_node, "SERVICE_NODE_ROOT", str(self.current)))

    def archive(self, member_root: str) -> tuple[Path, str]:
        path = self.root / "node.tar.xz"
        with tarfile.open(path, "w:xz") as archive:
            for name in (f"{member_root}/bin/node", f"{member_root}/lib/node_modules/npm/bin/npm-cli.js"):
                member = tarfile.TarInfo(name)
                member.size = 4
                member.mode = 0o777
                archive.addfile(member, io.BytesIO(b"code"))
            link = tarfile.TarInfo(f"{member_root}/bin/npm")
            link.type = tarfile.SYMTYPE
            link.linkname = "../lib/node_modules/npm/bin/npm-cli.js"
            archive.addfile(link)
        return path, hashlib.sha256(path.read_bytes()).hexdigest()

    def test_untrusted_ownership_mode_or_symlink_prevents_execution(self) -> None:
        for mode, uid in ((stat.S_IFREG | 0o755, 1000), (stat.S_IFREG | 0o775, 0),
                          (stat.S_IFLNK | 0o777, 0)):
            with self.subTest(mode=mode, uid=uid), \
                    patch("lib.release_archive.validate_filesystem_path"), \
                    patch.object(Path, "lstat", return_value=SimpleNamespace(st_mode=mode, st_uid=uid)), \
                    patch.object(service_node, "run") as run:
                with self.assertRaisesRegex(RuntimeError, "root-owned"):
                    service_node._verify_runtime(self.root, self.version)
                run.assert_not_called()

    def test_exact_supported_interpreter_and_sanitized_environment_required(self) -> None:
        with patch.object(service_node, "_root_owned_path"), \
                patch.object(service_node, "run") as run, \
                patch.dict(os.environ, {"NODE_OPTIONS": "--require=untrusted", "NODE_PATH": "/untrusted",
                                        "npm_config_userconfig": "/untrusted/npmrc",
                                        "NODE_EXTRA_CA_CERTS": "/trusted/ca.pem"}):
            for version in ("v20.20.0", "v24.22.0", "v26.12.1", "invalid"):
                run.return_value = SimpleNamespace(stdout=version)
                with self.subTest(version=version), self.assertRaisesRegex(RuntimeError, "requires"):
                    service_node._verify_runtime(self.root, self.version)
            run.return_value = SimpleNamespace(stdout=self.version)
            service_node._verify_runtime(self.root, self.version)
            environment = run.call_args.kwargs["env"]
        self.assertNotIn("NODE_OPTIONS", environment)
        self.assertNotIn("NODE_PATH", environment)
        self.assertNotIn("npm_config_userconfig", environment)
        self.assertEqual(environment["NODE_EXTRA_CA_CERTS"], "/trusted/ca.pem")

    def test_unprivileged_install_never_creates_paths_or_downloads(self) -> None:
        with patch.object(service_node.os, "geteuid", return_value=1000), \
                patch.object(service_node, "directory_fd") as directory, \
                patch.object(service_node, "_download") as download:
            with self.assertRaisesRegex(RuntimeError, "root-owned"):
                service_node.install_service_node()
        directory.assert_not_called()
        download.assert_not_called()

    def test_existing_corrupt_runtime_is_preserved_without_download(self) -> None:
        with patch.object(service_node.os, "geteuid", return_value=0), \
                patch.object(service_node.platform, "machine", return_value="x86_64"), \
                patch.object(service_node.platform, "system", return_value="Linux"), \
                patch.object(service_node, "directory_fd"), \
                patch.object(service_node, "_root_owned_path"), \
                patch.object(service_node, "resource_lock", return_value=nullcontext()), \
                patch.object(service_node.os.path, "lexists", return_value=True), \
                patch.object(service_node, "verify_service_node", side_effect=RuntimeError("corrupt")), \
                patch.object(service_node, "_download") as download:
            with self.assertRaisesRegex(RuntimeError, "corrupt"):
                service_node.install_service_node()
        download.assert_not_called()

    def test_rolling_update_validates_before_replacing_active_link(self) -> None:
        member_root = f"node-{self.version}-linux-x64"
        archive, digest = self.archive(member_root)
        previous = "v24.23.0"
        (self.root / previous).mkdir()
        self.current.symlink_to(previous)
        manifest_digest = "0" * 64

        def download(url, path, *, maximum):
            self.assertEqual(url, f"https://nodejs.org/dist/{self.version}/{path.name}")
            if path.name == "SHASUMS256.txt":
                path.write_text(f"{manifest_digest}  {member_root}.tar.xz\n")
            else:
                path.write_bytes(archive.read_bytes())

        with patch.object(service_node.os, "geteuid", return_value=0), \
                patch.object(service_node.platform, "machine", return_value="x86_64"), \
                patch.object(service_node.platform, "system", return_value="Linux"), \
                patch.object(service_node, "directory_fd"), \
                patch.object(service_node, "_root_owned_path"), \
                patch.object(service_node, "resource_lock", side_effect=lambda *args: nullcontext()), \
                patch.object(service_node, "resolve_node_release", return_value=self.version) as resolve, \
                patch.object(service_node, "verify_service_node", return_value=previous) as active, \
                patch.object(service_node, "_download", side_effect=download) as fetch, \
                patch.object(service_node, "run", return_value=SimpleNamespace(stdout=self.version)) as run:
            with self.assertRaisesRegex(RuntimeError, "checksum"):
                service_node.install_service_node()
            self.assertEqual(os.readlink(self.current), previous)
            self.assertFalse((self.root / self.version).exists())
            run.assert_not_called()
            manifest_digest = digest
            self.assertTrue(service_node.install_service_node())
            self.assertEqual(os.readlink(self.current), self.version)
            self.assertTrue((self.current / "bin/node").is_file())
            self.assertTrue((self.root / previous).exists())
            active.return_value = self.version
            fetch.reset_mock()
            self.assertFalse(service_node.install_service_node())
            self.assertEqual(json.loads((self.root / ".selection.json").read_text()),
                             {"current": self.version, "previous": previous})
            fetch.assert_not_called()
            resolve.assert_called_with("lts/*")
        self.assertFalse(list(self.root.glob('.node-stage-*')))


class ServiceRetentionTests(unittest.TestCase):
    def setUp(self):
        from lib import service_node_storage as storage

        self.storage = storage
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.units = self.root / "units"
        self.units.mkdir()
        self.old, self.other, rollback, current = [
            self.root / version for version in ("v24.22.1", "v24.22.3", "v26.15.0", "v26.15.1")]
        for path in (self.old, self.other, rollback, current):
            for executable in ("bin/node", "lib/node_modules/npm/bin/npm-cli.js"):
                file = path / executable
                file.parent.mkdir(parents=True)
                file.write_text("executable")
        for child in self.root.rglob("*"):
            child.chmod(0o755)
        self.record = self.root / ".selection.json"
        self.record.write_text(json.dumps({"current": current.name, "previous": rollback.name}))
        self.enterContext(patch.object(service_node, "SERVICE_NODE_PARENT", str(self.root)))
        self.enterContext(patch.object(service_node, "verify_service_node", return_value=current.name))
        self.enterContext(patch.object(service_node, "_verify_runtime"))
        self.enterContext(patch.object(service_node, "_root_owned_path"))
        self.enterContext(patch.object(storage, "_OWNER", os.geteuid()))
        self.enterContext(patch.object(storage, "_CONFIG", [str(self.units)]))
        self.enterContext(patch.object(storage, "_mounts", return_value={"/": "ext4"}))
        self.enterContext(patch("lib.managed_storage.filesystem", return_value={"mount": "/", "free_bytes": 0}))
        self.live_scan = storage._live
        self.live = self.enterContext(patch.object(storage, "_live", return_value=False))
        self.lock = self.enterContext(patch.object(storage, "resource_lock", side_effect=lambda *args: nullcontext()))

    def clean(self, apply=True):
        return {Path(row["path"]).name: row for row in self.storage.clean_service_versions(
            apply=apply, requirements={"/": {"required_bytes": 1, "required_inodes": 0}})}

    def test_four_versions_and_partial_retry(self):
        preview = self.clean(False)
        self.assertEqual([row["status"] for row in preview.values()], ["preview"] * 2 + ["protected"] * 2)
        self.assertGreater(preview[self.old.name]["allocated_bytes"], 0)
        self.lock.assert_called_with("service-node", str(self.root))

        def interrupt(name, *, dir_fd):
            (self.root / name / "bin/node").unlink()
            raise OSError("interrupted")

        with patch.object(self.storage.shutil, "rmtree", side_effect=interrupt):
            self.assertEqual(self.clean()[self.old.name]["status"], "failed")
        self.assertFalse(self.old.exists())
        self.assertEqual([row["status"] for row in self.clean().values()], ["cleaned"] * 2 + ["protected"] * 2)
        self.assertEqual(len(self.clean()), 2)

    def test_pins_processes_and_unknown_visibility(self):
        unit = self.units / "example.service"
        unit.write_text(f"ExecStart={self.old}/bin/node")
        self.live.side_effect = lambda paths: self.other in paths
        rows = self.clean()
        self.assertIn("Pinned", rows[self.old.name]["reason"])
        self.assertIn("Live", rows[self.other.name]["reason"])
        unit.unlink()
        self.live.side_effect = PermissionError()
        self.assertEqual(self.clean()[self.old.name]["status"], "deferred")
        self.assertTrue(self.other.exists())

    def test_incomplete_selection_pending_mount_and_lock(self):
        stage = self.root / ".node-stage-example"
        stage.mkdir()
        self.assertIn("Pending", self.clean()[self.old.name]["reason"])
        stage.rmdir()
        with patch.object(self.storage, "_mounts", return_value={"/": "ext4", str(self.old / "bin"): "ext4"}):
            self.assertEqual(self.clean()[self.old.name]["status"], "deferred")
        self.record.unlink()
        self.assertIn("rollback", self.clean()[self.old.name]["reason"])
        self.lock.side_effect = RuntimeError()
        self.assertEqual(self.clean()[self.root.name]["status"], "deferred")
        self.assertTrue(self.old.exists())

    def test_linked_unit_pins_exact_release_and_unavailable_unit_defers(self):
        external = self.root / "external.service"
        external.write_text(f"ExecStart={self.old}/bin/node")
        external.chmod(0o644)
        (self.units / "example.service").symlink_to(external)
        rows = self.clean(False)
        self.assertIn("Pinned", rows[self.old.name]["reason"])
        self.assertEqual(rows[self.other.name]["status"], "preview")
        external.unlink()
        self.assertEqual(self.clean()[self.other.name]["status"], "deferred")
        self.assertTrue(self.other.exists())

    def test_process_view_must_be_complete(self):
        proc = self.root / "proc"
        process = proc / "1"
        process.mkdir(parents=True)
        (proc / "self").symlink_to(str(os.getpid()))
        (proc / str(os.getpid())).mkdir(exist_ok=True)
        (proc / "self/mountinfo").write_text("proc /proc hidepid=2")
        with self.assertRaises(ValueError):
            self.live_scan((self.old,), proc)
        (proc / "self/mountinfo").write_text("proc /proc rw")
        for entry in (process, proc / str(os.getpid())):
            (entry / "stat").write_text("1 (example) R 0 0 0 0 0 0")
        with self.assertRaises(ValueError):
            self.live_scan((self.old,), proc)
        for entry in (process, proc / str(os.getpid())):
            (entry / "exe").symlink_to(self.old / "bin/node")
        self.assertTrue(self.live_scan((self.old,), proc))
