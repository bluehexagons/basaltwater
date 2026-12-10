"""Verify service interpreter provenance before executing downloaded code."""

from __future__ import annotations

import hashlib
import io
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

    def archive(self, extra: tuple[str, str] | None = None, *, member_root: str = "node") -> tuple[Path, str]:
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
            if extra:
                member = tarfile.TarInfo(extra[0])
                member.type = tarfile.SYMTYPE
                member.linkname = extra[1]
                archive.addfile(member)
        return path, hashlib.sha256(path.read_bytes()).hexdigest()

    def extract(self, path: Path, digest: str) -> Path:
        return service_node._extract_node_archive(path, self.root / "extracted", digest=digest, member_root="node")

    def test_checksum_failure_precedes_extraction(self) -> None:
        path, _ = self.archive()
        with self.assertRaisesRegex(RuntimeError, "checksum"):
            self.extract(path, "0" * 64)
        self.assertFalse((self.root / "extracted").exists())

    def test_archive_keeps_internal_npm_link_and_removes_write_permissions(self) -> None:
        root = self.extract(*self.archive())
        self.assertEqual((root / "bin/npm").read_bytes(), b"code")
        self.assertEqual((root / "bin/node").stat().st_mode & 0o777, 0o755)

    def test_archive_rejects_escaping_paths_and_links_before_extraction(self) -> None:
        for member in (("../escape", "node/bin/node"), ("node/bin/bad", "../../../escape"),
                       ("/node/bad", "/etc/passwd")):
            with self.subTest(member=member):
                with self.assertRaisesRegex(RuntimeError, "Unsafe|Escaping"):
                    self.extract(*self.archive(member))
                self.assertFalse((self.root / "extracted").exists())

    def test_untrusted_ownership_mode_or_symlink_prevents_execution(self) -> None:
        for mode, uid in ((stat.S_IFREG | 0o755, 1000), (stat.S_IFREG | 0o775, 0),
                          (stat.S_IFLNK | 0o777, 0)):
            with self.subTest(mode=mode, uid=uid), \
                    patch.object(service_node, "validate_filesystem_path"), \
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
        archive, digest = self.archive(member_root=member_root)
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
            fetch.assert_not_called()
            resolve.assert_called_with("lts/*")
        self.assertFalse(list(self.root.glob('.node-stage-*')))
