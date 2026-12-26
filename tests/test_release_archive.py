"""Check publisher archives before their files reach a root-owned directory."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import hashlib
import io
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from lib import release_archive


# Reproduce unfiltered extraction on newer Python and use it directly on Debian 12.
FILTERS = ("data", "fully_trusted") if hasattr(tarfile, "data_filter") else (None,)


class ReleaseArchiveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.destination = self.root / "extracted"

    def archive(self, *extra: tuple[str, str | None]) -> tuple[Path, str]:
        """Write a small release. Extra members are links, or files when the target is None."""
        path = self.root / "tool.tar.xz"
        with tarfile.open(path, "w:xz") as archive:
            for name, mode in (("tool", None), ("tool/lib", None), ("tool/run", 0o6777), ("tool/lib/data", 0o666)):
                member = tarfile.TarInfo(name)
                member.uid, member.uname = 4242, "publisher"
                if mode is None:
                    member.type, member.mode = tarfile.DIRTYPE, 0o777
                    archive.addfile(member)
                else:
                    member.size, member.mode = 4, mode
                    archive.addfile(member, io.BytesIO(b"code"))
            for name, target in (("tool/link", "lib/data"), *extra):
                member = tarfile.TarInfo(name)
                if target is None:
                    member.size = 4
                    archive.addfile(member, io.BytesIO(b"evil"))
                else:
                    member.type, member.linkname = tarfile.SYMTYPE, target
                    archive.addfile(member)
        return path, hashlib.sha256(path.read_bytes()).hexdigest()

    def extract(self, path: Path, digest: str) -> Path:
        return release_archive.extract_release_archive(
            path, self.destination, digest=digest, member_root="tool", label="Tool")

    @contextmanager
    def python(self, extraction_filter: str | None) -> Iterator[None]:
        options = {} if extraction_filter is None else {"filter": extraction_filter}
        with self.subTest(filter=extraction_filter), tempfile.TemporaryDirectory(dir=self.root) as temporary, \
                patch.object(release_archive, "_EXTRACT_OPTIONS", options):
            self.destination = Path(temporary, "extracted")
            yield

    def test_checksum_failure_precedes_extraction(self) -> None:
        path, _ = self.archive()
        with self.assertRaisesRegex(RuntimeError, "checksum"):
            self.extract(path, "0" * 64)
        self.assertFalse(self.destination.exists())

    def test_modes_are_readable_and_unprivileged_under_a_private_umask(self) -> None:
        archive = self.archive()
        self.addCleanup(os.umask, os.umask(0o077))
        for extraction_filter in FILTERS:
            with self.python(extraction_filter), patch.object(tarfile.TarFile, "chown") as chown:
                root = self.extract(*archive)
                self.assertEqual({path.name: path.stat().st_mode & 0o7777 for path in (root, *root.rglob("*"))
                                  if not path.is_symlink()},
                                 {"tool": 0o755, "lib": 0o755, "run": 0o755, "data": 0o644})
                self.assertEqual((root / "link").read_bytes(), b"code")
                self.assertLessEqual({call.args[0].uid for call in chown.call_args_list}, {0, None})

    def test_unsafe_members_are_rejected_before_extraction(self) -> None:
        for members in (
            [("../escape", "tool/run")], [("tool/bad", "../../escape")], [("/tool/bad", "/etc/passwd")],
            [("other/file", None)], [("tool/through", "lib"), ("tool/through/file", None)],
        ):
            archive = self.archive(*members)
            for extraction_filter in FILTERS:
                with self.python(extraction_filter):
                    with self.assertRaisesRegex(RuntimeError, "Unsafe|Escaping"):
                        self.extract(*archive)
                    self.assertFalse(self.destination.exists())

    def test_a_chain_of_internal_looking_links_cannot_escape(self) -> None:
        # Each target stays inside by name, but together they lead above the release.
        archive = self.archive(("tool/lib/up", ".."), ("tool/out", "lib/up/../outside"))
        for extraction_filter in FILTERS:
            with self.python(extraction_filter):
                if extraction_filter != "data":
                    with self.assertRaisesRegex(RuntimeError, "Escaping"):
                        self.extract(*archive)
                    continue
                # Current filters can rewrite such a link to an internal target instead.
                try:
                    root = self.extract(*archive)
                except (RuntimeError, tarfile.TarError):
                    continue
                self.assertTrue((root / "out").resolve().is_relative_to(root.resolve()))

    def test_a_missing_or_ambiguous_checksum_is_rejected(self) -> None:
        manifest = self.root / "checksums"
        digest = "a" * 64
        manifest.write_text(f"{digest}  tool.tar.xz\n{'b' * 64}  other.zip\n")
        self.assertEqual(release_archive.release_checksum(manifest, "tool.tar.xz", label="Tool"), digest)
        for content in ("", f"{digest}  other.zip\n", f"{digest}  tool.tar.xz\n{'b' * 64}  tool.tar.xz\n",
                        "short  tool.tar.xz\n"):
            manifest.write_text(content)
            with self.subTest(content=content), self.assertRaisesRegex(RuntimeError, "no unique SHA-256"):
                release_archive.release_checksum(manifest, "tool.tar.xz", label="Tool")


if __name__ == "__main__":
    unittest.main()
