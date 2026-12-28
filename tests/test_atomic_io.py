"""Tests for crash-safe text and JSON persistence helpers."""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from lib.atomic_io import (
    create_file_durable, exchange_paths, fsync_tree, read_json_file, remove_file_durable, rename_noreplace,
    rename_path_durable, storage_exhausted, write_bytes_atomic, write_json_atomic, write_text_atomic,
)


class TestCreateFileDurable(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = temporary.name
        self.descriptor = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.descriptor)
        self.path = os.path.join(self.directory, "record")

    def modes(self):
        """Run with and without filesystem support for unnamed files."""
        yield "unnamed"
        real_open = os.open

        def unsupported(path, flags, *args, **kwargs):
            if flags & os.O_TMPFILE == os.O_TMPFILE:
                raise OSError(errno.EOPNOTSUPP, "Operation not supported")
            return real_open(path, flags, *args, **kwargs)

        with patch("lib.atomic_io.os.open", side_effect=unsupported):
            yield "named"

    def test_publishes_complete_private_content_and_never_replaces(self):
        for mode in self.modes():
            with self.subTest(mode=mode):
                create_file_durable("record", b"complete", dir_fd=self.descriptor)
                info = os.stat(self.path)
                self.assertEqual((info.st_mode & 0o7777, info.st_nlink), (0o600, 1))
                with self.assertRaises(FileExistsError):
                    create_file_durable("record", b"other", dir_fd=self.descriptor)
                with open(self.path, "rb") as stream:
                    self.assertEqual(stream.read(), b"complete")
                self.assertEqual(os.listdir(self.directory), ["record"])
                os.unlink(self.path)

    def test_failed_write_or_sync_leaves_no_name_behind(self):
        for mode in self.modes():
            for call in ("write", "fsync"):
                with self.subTest(mode=mode, call=call), patch(
                    f"lib.atomic_io.os.{call}", side_effect=OSError(errno.ENOSPC, "No space left on device"),
                ), self.assertRaises(OSError):
                    create_file_durable("record", b"complete", dir_fd=self.descriptor)
                self.assertEqual(os.listdir(self.directory), [])

    def test_storage_exhaustion_is_found_through_wrapped_errors(self):
        try:
            try:
                raise OSError(errno.EDQUOT, "Disk quota exceeded")
            except OSError as error:
                raise RuntimeError("activation failed") from error
        except RuntimeError as error:
            self.assertTrue(storage_exhausted(None, error))
        self.assertFalse(storage_exhausted(None, OSError(errno.EIO, "Input/output error"), ValueError()))


class TestRenameFlags(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.paths = []
        for name in ("first", "second"):
            path = os.path.join(temporary.name, name)
            os.mkdir(path)
            write_text_atomic(os.path.join(path, "name"), name)
            self.paths.append(path)

    def names(self):
        contents = []
        for path in self.paths:
            with open(os.path.join(path, "name"), encoding="utf-8") as handle:
                contents.append(handle.read())
        return contents

    def test_exchange_swaps_two_directories(self):
        self.assertTrue(exchange_paths(*self.paths))
        self.assertEqual(self.names(), ["second", "first"])

    def test_exchange_reports_missing_support_without_a_change(self):
        for error in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
            with self.subTest(error=error), patch("lib.atomic_io._renameat2", side_effect=OSError(error, "no swap")):
                self.assertFalse(exchange_paths(*self.paths))
        with patch("lib.atomic_io.ctypes.CDLL", return_value=object()):
            self.assertFalse(exchange_paths(*self.paths))
        self.assertEqual(self.names(), ["first", "second"])

    def test_exchange_does_not_hide_other_errors(self):
        with self.assertRaises(FileNotFoundError):
            exchange_paths(self.paths[0], self.paths[1] + "-missing")
        with patch("lib.atomic_io._renameat2", side_effect=OSError(errno.EIO, "failed")):
            with self.assertRaisesRegex(OSError, "failed"):
                exchange_paths(*self.paths)
        self.assertEqual(self.names(), ["first", "second"])

    def test_noreplace_publishes_only_a_free_name(self):
        descriptor = os.open(os.path.dirname(self.paths[0]), os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, descriptor)
        with self.assertRaises(FileExistsError):
            rename_noreplace(descriptor, "first", "second")
        self.assertEqual(self.names(), ["first", "second"])
        rename_noreplace(descriptor, "first", "third")
        self.assertEqual(sorted(os.listdir(descriptor)), ["second", "third"])


class TestAtomicIO(unittest.TestCase):
    def test_new_parent_entries_are_synced_before_publishing_state(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = os.path.join(directory, "state", "app")
            target = os.path.join(parent, "operation.json")
            synced = []

            def sync(path):
                if path != parent:
                    self.assertFalse(os.path.exists(target))
                synced.append(path)

            with patch("lib.atomic_io._fsync_directory", side_effect=sync):
                write_json_atomic(target, {"phase": "applying"})
            self.assertEqual(synced, [directory, os.path.dirname(parent), parent])

    def test_binary_snapshot_contents_and_permissions_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "snapshot")
            write_bytes_atomic(path, b"\xff\x00private", mode=0o640, uid=os.getuid(), gid=os.getgid())
            with open(path, "rb") as stream:
                self.assertEqual(stream.read(), b"\xff\x00private")
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o640)

    def test_invalid_json_constants_and_duplicate_keys_are_rejected_without_values(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "state.json")
            for content in ('{"password": "private", "password": "changed"}',
                            '{"value": NaN}', '{"value": Infinity}', '{"value": 1e10000}'):
                with self.subTest(content=content):
                    write_text_atomic(path, content)
                    with self.assertRaises(ValueError) as caught:
                        read_json_file(path)
                    self.assertNotIn("private", str(caught.exception))
                    with open(path) as stream:
                        self.assertEqual(stream.read(), content)

    def test_nonfinite_write_preserves_existing_state(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "state.json")
            write_json_atomic(path, {"valid": True})
            with self.assertRaises(ValueError):
                write_json_atomic(path, {"value": float("nan")})
            self.assertEqual(read_json_file(path), {"valid": True})

    def test_bounded_json_write_counts_escaping_and_final_newline(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "state.json")
            write_json_atomic(path, "é", max_bytes=9)
            self.assertEqual(read_json_file(path, max_bytes=9), "é")
            for limit in (8, 0, True):
                with self.subTest(limit=limit), self.assertRaises(ValueError):
                    write_json_atomic(path, "ü", max_bytes=limit)
                self.assertEqual(read_json_file(path), "é")

    def test_rename_syncs_both_parents_after_move(self):
        with tempfile.TemporaryDirectory() as directory:
            source = os.path.join(directory, "source")
            target_parent = os.path.join(directory, "nested")
            os.mkdir(source)
            os.mkdir(target_parent)
            target = os.path.join(target_parent, "destination")
            parents = []

            def sync(parent):
                self.assertFalse(os.path.exists(source))
                self.assertTrue(os.path.isdir(target))
                parents.append(parent)

            with patch("lib.atomic_io._fsync_directory", side_effect=sync):
                rename_path_durable(source, target)
            self.assertEqual(parents, [directory, target_parent])

    def test_release_flushes_files_before_directories_without_following_links(self):
        with tempfile.TemporaryDirectory() as directory:
            root = os.path.join(directory, "release")
            child = os.path.join(root, "nested")
            os.makedirs(child)
            paths = [root, child, os.path.join(root, "file"), os.path.join(child, "file"),
                     os.path.join(directory, "outside")]
            for path in paths[2:]:
                with open(path, "w") as stream:
                    stream.write("contents")
            os.symlink(paths[-1], os.path.join(root, "external-file"))
            os.symlink(directory, os.path.join(child, "external-directory"))
            names = {os.stat(path).st_ino: path for path in paths}
            flushed = []
            with patch("lib.atomic_io.os.fsync", side_effect=lambda fd: flushed.append(names[os.fstat(fd).st_ino])):
                fsync_tree(root)
            self.assertEqual(set(flushed), set(paths[:-1]))
            self.assertLess(flushed.index(paths[3]), flushed.index(child))
            self.assertLess(flushed.index(child), flushed.index(root))
            self.assertLess(flushed.index(paths[2]), flushed.index(root))

    def test_release_flush_rejects_symlink_root_and_special_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = os.path.join(directory, "release")
            os.mkdir(root)
            link = os.path.join(directory, "link")
            os.symlink(root, link)
            with self.assertRaisesRegex(ValueError, "not a link"):
                fsync_tree(link)
            os.mkfifo(os.path.join(root, "pipe"))
            script = (
                'from lib.atomic_io import fsync_tree\nimport sys\n'
                'try:\n    fsync_tree(sys.argv[1])\n'
                'except ValueError:\n    sys.exit(7)\n'
            )
            result = subprocess.run([sys.executable, '-c', script, root], capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 7, result.stderr)

    def test_json_reader_rejects_unsafe_paths_and_bounds_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'data.json')
            write_text_atomic(path, '"é"')
            self.assertEqual(read_json_file(path, max_bytes=4), 'é')
            with self.assertRaisesRegex(ValueError, 'exceeds'):
                read_json_file(path, max_bytes=3)
            link = os.path.join(directory, 'link')
            os.symlink(path, link)
            with self.assertRaises(OSError):
                read_json_file(link)
            with self.assertRaisesRegex(ValueError, 'regular file'):
                read_json_file(directory)
            fifo = os.path.join(directory, 'fifo')
            os.mkfifo(fifo)
            script = (
                'from lib.atomic_io import read_json_file\nimport sys\n'
                'try:\n    read_json_file(sys.argv[1])\n'
                'except ValueError:\n    sys.exit(7)\n'
            )
            result = subprocess.run([sys.executable, '-c', script, fifo], capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 7, result.stderr)

    def test_ownership_failure_preserves_old_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'config')
            write_text_atomic(path, 'old')
            with patch('lib.atomic_io.os.fchown', side_effect=PermissionError('ownership failed')):
                with self.assertRaises(PermissionError):
                    write_text_atomic(path, 'new', uid=0, gid=100, mode=0o640)
            with open(path) as stream:
                self.assertEqual(stream.read(), 'old')
            self.assertEqual(os.listdir(directory), ['config'])

    def test_json_write_is_complete_and_restrictive(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "state.json")
            write_json_atomic(path, {"answer": 42})

            with open(path, encoding="utf-8") as file_obj:
                self.assertEqual(json.load(file_obj), {"answer": 42})
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            self.assertEqual(
                [name for name in os.listdir(tmpdir) if name != "state.json"],
                [],
            )

    def test_replace_failure_preserves_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "state.json")
            write_text_atomic(path, "old\n")

            with patch("lib.atomic_io.os.replace", side_effect=OSError("replace failed")):
                with self.assertRaisesRegex(OSError, "replace failed"):
                    write_text_atomic(path, "new\n")

            with open(path, encoding="utf-8") as file_obj:
                self.assertEqual(file_obj.read(), "old\n")
            self.assertEqual(os.listdir(tmpdir), ["state.json"])

    def test_parent_directory_is_created(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "nested", "state.json")
            write_text_atomic(path, "content\n", mode=0o640)

            with open(path, encoding="utf-8") as file_obj:
                self.assertEqual(file_obj.read(), "content\n")
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o640)

    def test_durable_remove_reports_presence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "state.json")
            write_text_atomic(path, "content\n")

            self.assertTrue(remove_file_durable(path))
            self.assertFalse(remove_file_durable(path))
            self.assertFalse(os.path.exists(path))


if __name__ == "__main__":
    unittest.main()
