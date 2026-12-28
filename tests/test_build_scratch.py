"""Mocked lifecycle tests for the root-worker ext4 scratch adapter."""

from __future__ import annotations

from itertools import count
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lib.builds import scratch
from tests.interruption import Interruption, Killed


REQUEST_ID = "a" * 32
SIZE = 256 * scratch.MIB
CAPACITY = SIZE - 4096


def _completed(command: list[str], returncode: int = 0, stdout: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(command, returncode, stdout, "")


class MockNative:
    def __init__(self, root: Path):
        self.root = root
        self.calls: list[list[str]] = []
        self.mounted = False
        self.mount_record: dict[str, str | int] | None = None
        self.target: str | None = None
        self.image_path: str | None = None
        self.fail_mkfs = False
        self.fail_mount = False
        self.fail_umount = False
        self.keep_mounted_after_umount = False
        self.fail_findmnt_call: int | None = None
        self.findmnt_calls = 0
        self.native_before_final_identity = False
        self.replace_mountpoint = False
        self.replace_root_on_native: tuple[Path, Path] | None = None
        self.root_replaced = False

    def __call__(self, command: list[str], **kwargs) -> subprocess.CompletedProcess:
        self.calls.append(command)
        executable = command[0]
        if self.replace_root_on_native is not None and not self.root_replaced:
            root, planted = self.replace_root_on_native
            root.rename(root.with_name(root.name + "-held"))
            root.symlink_to(planted, target_is_directory=True)
            self.root_replaced = True

        if executable == "/usr/bin/findmnt":
            target = Path(command[command.index("--mountpoint") + 1])
            marker_path = target.parent / "identity.json"
        elif executable == "/usr/sbin/mkfs.ext4":
            marker_path = Path(command[-1]).parent / "identity.json"
        elif executable == "/usr/bin/mount":
            source = command[command.index("--source") + 1]
            marker_path = Path(source).parent / "identity.json"
        else:
            marker_path = Path(command[-1]).parent / "identity.json"
        try:
            marker = json.loads(marker_path.read_text())
        except (OSError, json.JSONDecodeError):
            marker = None
        if not isinstance(marker, dict) or marker.get("phase") != "prepared":
            self.native_before_final_identity = True

        if executable == "/usr/bin/findmnt":
            self.findmnt_calls += 1
            if self.fail_findmnt_call == self.findmnt_calls:
                return _completed(command, 2, "")
            records = []
            if self.mounted:
                records = [self.mount_record or {
                    "id": 42,
                    "source": "/dev/loop7",
                    "fstype": "ext4",
                    "target": self.target,
                    "options": "rw,relatime,nodev,nosuid",
                    "maj:min": "7:7",
                }]
            return _completed(command, 0 if records else 1,
                              json.dumps({"filesystems": records}) if records else "")
        if executable == "/usr/sbin/mkfs.ext4":
            if self.replace_mountpoint:
                mountpoint = marker_path.parent / "fs"
                mountpoint.rmdir()
                mountpoint.symlink_to(self.root.parent, target_is_directory=True)
            return _completed(command, 1 if self.fail_mkfs else 0)
        if executable == "/usr/bin/mount":
            self.image_path = command[command.index("--source") + 1]
            self.target = command[command.index("--target") + 1]
            if self.fail_mount:
                self.mounted = True  # Model an ambiguous command result.
                return _completed(command, 1)
            self.mounted = True
            return _completed(command)
        if executable == "/usr/bin/umount":
            if self.fail_umount:
                return _completed(command, 1)
            if not self.keep_mounted_after_umount:
                self.mounted = False
            return _completed(command)
        raise AssertionError(f"Unexpected native command: {command}")


class BuildScratchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "scratch-root"
        self.root.mkdir(mode=0o700)
        self.root.chmod(0o700)
        self.native = MockNative(self.root)
        self.require_root = scratch._require_root
        self._patches = [
            patch.object(scratch, "_require_root"),
            patch.object(scratch.subprocess, "run", side_effect=self.native),
            patch.object(scratch, "_device_numbers", return_value=(7, 7)),
            patch.object(scratch, "_loop_backing_file", side_effect=lambda _major, _minor: self.native.image_path),
            patch.object(scratch.os, "statvfs", return_value=SimpleNamespace(
                f_blocks=CAPACITY // 4096, f_frsize=4096,
            )),
        ]
        for mocked in self._patches:
            mocked.start()
            self.addCleanup(mocked.stop)

    def create(self, *, request_id: str = REQUEST_ID, size_bytes: int = SIZE) -> scratch.ScratchHandle:
        return scratch.create_scratch(str(self.root), request_id, size_bytes=size_bytes)

    def _paths(self, request_id: str = REQUEST_ID) -> tuple[Path, Path, Path]:
        request_dir = self.root / request_id
        return request_dir, request_dir / "scratch.ext4", request_dir / "identity.json"

    def _assert_evidence(self) -> None:
        request_dir, image, marker = self._paths()
        self.assertTrue(request_dir.is_dir())
        self.assertTrue(marker.is_file())
        self.assertTrue(image.is_file())
        self.assertEqual(stat.S_IMODE(request_dir.stat().st_mode), 0o700)

    def test_create_uses_exclusive_sparse_image_fixed_commands_and_observed_identity(self) -> None:
        handle = self.create()
        request_dir, image, marker_path = self._paths()
        marker = json.loads(marker_path.read_text())
        self.assertEqual(handle.mount_path, str(request_dir / "fs"))
        self.assertEqual(handle.size_bytes, SIZE)
        self.assertEqual(handle.capacity_bytes, CAPACITY)
        self.assertEqual(image.stat().st_size, SIZE)
        self.assertLess(image.stat().st_blocks * 512, SIZE)
        self.assertEqual(stat.S_IMODE(image.stat().st_mode), 0o600)
        self.assertEqual(image.stat().st_uid, os.geteuid())
        self.assertEqual(stat.S_IMODE(marker_path.stat().st_mode), 0o600)
        self.assertEqual(marker["request_id"], REQUEST_ID)
        self.assertEqual(marker["phase"], "prepared")
        self.assertEqual(marker["image_path"], str(image))
        self.assertEqual(marker["mount_path"], handle.mount_path)
        self.assertEqual(marker["mountpoint_dev"], (request_dir / "fs").stat().st_dev)
        self.assertEqual(marker["mountpoint_ino"], (request_dir / "fs").stat().st_ino)
        self.assertFalse(self.native.native_before_final_identity)

        mkfs = next(command for command in self.native.calls if command[0] == "/usr/sbin/mkfs.ext4")
        self.assertEqual(mkfs, [
            "/usr/sbin/mkfs.ext4", "-F", "-q", "-m", "0", "-E",
            "root_owner=0:0,root_perms=0700", str(image),
        ])
        self.assertFalse(mkfs[-1].startswith("/dev/"))
        mount = next(command for command in self.native.calls if command[0] == "/usr/bin/mount")
        self.assertEqual(mount, [
            "/usr/bin/mount", "--types", "ext4", "--options", "loop,nodev,nosuid",
            "--source", str(image), "--target", handle.mount_path,
        ])
        findmnt = next(command for command in self.native.calls if command[0] == "/usr/bin/findmnt")
        self.assertIn("--mountpoint", findmnt)
        self.assertIn("ID,SOURCE,FSTYPE,TARGET,OPTIONS,MAJ:MIN", findmnt)
        self.assertEqual(oct(stat.S_IMODE(request_dir.stat().st_mode)), "0o700")

        with self.assertRaises(FileExistsError):
            self.create()
        self.assertEqual(sum(command[0] == "/usr/sbin/mkfs.ext4" for command in self.native.calls), 1)

    def test_invalid_size_and_request_id_are_rejected_before_native_work(self) -> None:
        invalid_sizes = (True, 0, scratch.MIN_SIZE_BYTES - 1,
                         scratch.MIN_SIZE_BYTES + 1, scratch.MAX_SIZE_BYTES + 1, 1.5)
        for size in invalid_sizes:
            with self.subTest(size=size), self.assertRaises(ValueError):
                self.create(size_bytes=size)
        for request_id in ("../" + REQUEST_ID, "A" * 32, "a" * 31, None):
            with self.subTest(request_id=request_id), self.assertRaises(ValueError):
                self.create(request_id=request_id)  # type: ignore[arg-type]
        self.assertEqual(self.native.calls, [])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_root_worker_gate_rejects_non_root(self) -> None:
        with patch.object(scratch.os, "geteuid", return_value=1000):
            with self.assertRaises(PermissionError):
                self.require_root()
        self.assertEqual(self.native.calls, [])

    def test_mount_absence_requires_findmnt_missing_status_and_no_diagnostics(self) -> None:
        for status, output, error, absent in ((1, "", "", True), (0, "", "", False),
                                             (1, "", "lookup failed", False),
                                             (1, "not JSON", "", False)):
            with self.subTest(status=status, output=output, error=error), \
                    patch.object(scratch.subprocess, "run", return_value=subprocess.CompletedProcess(
                        [], status, output, error)):
                if absent:
                    self.assertIsNone(scratch._find_mount("/managed/scratch/fs"))
                else:
                    with self.assertRaises(RuntimeError):
                        scratch._find_mount("/managed/scratch/fs")

    def test_symlink_mode_owner_and_existing_state_rejections_do_not_run_commands(self) -> None:
        alias = Path(self.temporary.name) / "root-alias"
        alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises((ValueError, OSError)):
            scratch.create_scratch(str(alias), REQUEST_ID, size_bytes=SIZE)

        self.root.chmod(0o755)
        with self.assertRaises(ValueError):
            self.create()
        self.root.chmod(0o700)

        with patch.object(scratch.os, "geteuid", return_value=os.geteuid() + 1):
            with self.assertRaises(ValueError):
                self.create()

        (self.root / REQUEST_ID).mkdir(mode=0o700)
        with self.assertRaises(FileExistsError):
            self.create()
        self.assertEqual(self.native.calls, [])

    def test_untrusted_writable_ancestor_is_rejected_before_native_path_resolution(self) -> None:
        writable_parent = Path(self.temporary.name) / "untrusted-parent"
        writable_parent.mkdir(mode=0o777)
        writable_parent.chmod(0o777)
        root = writable_parent / "scratch-root"
        root.mkdir(mode=0o700)
        root.chmod(0o700)
        planted = Path(self.temporary.name) / "planted-target"
        planted.mkdir(mode=0o700)
        (planted / "sentinel").write_text("untouched")

        self.root = root
        self.native.root = root
        self.native.replace_root_on_native = (root, planted)
        with self.assertRaisesRegex(ValueError, "ancestor|rename"):
            self.create()

        # If any native path resolution were reached, the mock attacker would
        # replace the root pathname with a symlink to the planted target.
        self.assertEqual(self.native.calls, [])
        self.assertFalse(self.native.root_replaced)
        self.assertTrue(root.is_dir())
        self.assertFalse(root.is_symlink())
        self.assertEqual((planted / "sentinel").read_text(), "untouched")
        self.assertFalse((planted / REQUEST_ID).exists())

    def test_staging_failures_retain_preparation_identity_without_native_commands(self) -> None:
        for request_id, failure in (
                ("b" * 32, OSError("injected truncate failure")),
                ("c" * 32, KeyboardInterrupt()),
        ):
            with self.subTest(request_id=request_id):
                with patch.object(scratch.os, "ftruncate", side_effect=failure):
                    with self.assertRaises(type(failure)):
                        self.create(request_id=request_id)
                request_dir, image, marker_path = self._paths(request_id)
                marker = json.loads(marker_path.read_text())
                self.assertEqual(set(marker), scratch._PREPARATION_MARKER_FIELDS)
                self.assertEqual(marker["schema"], 2)
                self.assertEqual(marker["phase"], "preparing")
                self.assertEqual(marker["request_id"], request_id)
                self.assertEqual(marker["root_path"], str(self.root))
                self.assertEqual(marker["request_dev"], request_dir.stat().st_dev)
                self.assertEqual(marker["request_ino"], request_dir.stat().st_ino)
                self.assertTrue((request_dir / "fs").is_dir())
                self.assertTrue(image.is_file())
                self.assertEqual(image.stat().st_size, 0)
                self.assertEqual(self.native.calls, [])
                with self.assertRaises(FileExistsError):
                    self.create(request_id=request_id)

        request_id = "d" * 32
        image_descriptor: int | None = None
        real_ftruncate = os.ftruncate
        real_fsync = os.fsync

        def record_image_descriptor(descriptor: int, length: int) -> None:
            nonlocal image_descriptor
            image_descriptor = descriptor
            real_ftruncate(descriptor, length)

        def fail_image_fsync(descriptor: int) -> None:
            if descriptor == image_descriptor:
                raise OSError("injected image fsync failure")
            real_fsync(descriptor)

        with patch.object(scratch.os, "ftruncate", side_effect=record_image_descriptor), \
                patch.object(scratch.os, "fsync", side_effect=fail_image_fsync):
            with self.assertRaisesRegex(OSError, "image fsync"):
                self.create(request_id=request_id)
        request_dir, image, marker_path = self._paths(request_id)
        marker = json.loads(marker_path.read_text())
        self.assertEqual(set(marker), scratch._PREPARATION_MARKER_FIELDS)
        self.assertEqual(marker["schema"], 2)
        self.assertEqual(marker["phase"], "preparing")
        self.assertEqual(image.stat().st_size, SIZE)
        self.assertTrue((request_dir / "fs").is_dir())
        self.assertEqual(self.native.calls, [])
        with self.assertRaises(FileExistsError):
            self.create(request_id=request_id)

    def test_format_and_ambiguous_mount_failures_leave_identity_and_image(self) -> None:
        self.native.fail_mkfs = True
        with self.assertRaisesRegex(RuntimeError, "formatting failed"):
            self.create()
        self._assert_evidence()
        self.assertFalse(any(command[0] == "/usr/bin/mount" for command in self.native.calls))

        self.root.joinpath(REQUEST_ID).rename(self.root / (REQUEST_ID + "-held"))
        self.native.calls.clear()
        self.native.findmnt_calls = 0
        self.native.fail_mkfs = False
        self.native.fail_mount = True
        with self.assertRaisesRegex(RuntimeError, "mount is unconfirmed"):
            self.create()
        self._assert_evidence()
        self.assertTrue(self.native.mounted)
        self.assertFalse(any(command[0] == "/usr/bin/umount" for command in self.native.calls))

    def test_mount_lookup_failure_and_wrong_source_preserve_evidence(self) -> None:
        self.native.fail_findmnt_call = 1
        with self.assertRaisesRegex(RuntimeError, "findmnt failed"):
            self.create()
        self._assert_evidence()
        self.assertFalse(any(command[0] == "/usr/sbin/mkfs.ext4" for command in self.native.calls))

        self.root.joinpath(REQUEST_ID).rename(self.root / (REQUEST_ID + "-held"))
        self.native.calls.clear()
        self.native.findmnt_calls = 0
        self.native.fail_findmnt_call = None
        self.native.mount_record = {
            "id": 42,
            "source": "/dev/loop8",
            "fstype": "ext4",
            "target": str(self.root / REQUEST_ID / "fs"),
            "options": "rw,nodev,nosuid",
            "maj:min": "7:8",
        }
        with self.assertRaisesRegex(RuntimeError, "identity"):
            self.create()
        self._assert_evidence()
        self.assertTrue(self.native.mounted)

    def test_capacity_over_image_bound_keeps_mounted_evidence(self) -> None:
        with patch.object(scratch.os, "statvfs", return_value=SimpleNamespace(
                f_blocks=SIZE // 4096 + 1, f_frsize=4096)):
            with self.assertRaisesRegex(RuntimeError, "exceeds the image bound"):
                self.create()
        self._assert_evidence()
        self.assertTrue(self.native.mounted)
        self.assertFalse(any(command[0] == "/usr/bin/umount" for command in self.native.calls))

    def test_replaced_mountpoint_symlink_is_rejected_before_mount(self) -> None:
        self.native.replace_mountpoint = True
        with self.assertRaises((ValueError, OSError)):
            self.create()
        self._assert_evidence()
        self.assertTrue((self.root / REQUEST_ID / "fs").is_symlink())
        self.assertFalse(any(command[0] == "/usr/bin/mount" for command in self.native.calls))

    def test_release_requires_stopped_work_and_unmounts_once_before_cleanup(self) -> None:
        handle = self.create()
        request_dir, image, marker = self._paths()
        with self.assertRaisesRegex(ValueError, "stopped work"):
            handle.release(work_stopped=False)
        self.assertTrue(image.exists())
        self.assertTrue(marker.exists())
        self.assertTrue(self.native.mounted)
        self.assertFalse(any(command[0] == "/usr/bin/umount" for command in self.native.calls))

        handle.release(work_stopped=True)
        self.assertFalse(request_dir.exists())
        umounts = [command for command in self.native.calls if command[0] == "/usr/bin/umount"]
        self.assertEqual(umounts, [["/usr/bin/umount", "--", handle.mount_path]])
        self.assertFalse(self.native.mounted)

    def test_unmount_failure_retains_mount_image_marker_and_directory(self) -> None:
        handle = self.create()
        self.native.fail_umount = True
        with self.assertRaisesRegex(RuntimeError, "unmount is busy or unconfirmed"):
            handle.release(work_stopped=True)
        self._assert_evidence()
        self.assertTrue(self.native.mounted)
        self.assertEqual(sum(command[0] == "/usr/bin/umount" for command in self.native.calls), 1)

    def test_successful_umount_command_with_mount_still_observed_retains_state(self) -> None:
        handle = self.create()
        self.native.keep_mounted_after_umount = True
        with self.assertRaisesRegex(RuntimeError, "remains after unmount"):
            handle.release(work_stopped=True)
        self._assert_evidence()
        self.assertTrue(self.native.mounted)
        self.assertEqual(sum(command[0] == "/usr/bin/umount" for command in self.native.calls), 1)

    def test_image_replacement_or_findmnt_error_blocks_release(self) -> None:
        handle = self.create()
        request_dir, image, marker = self._paths()
        with image.open("rb") as previous:
            image.unlink()
            with image.open("wb") as replacement:
                replacement.truncate(SIZE)
            image.chmod(0o600)
            self.assertNotEqual(image.stat().st_ino, os.fstat(previous.fileno()).st_ino)
        with self.assertRaisesRegex(ValueError, "image identity changed"):
            handle.release(work_stopped=True)
        self.assertTrue(request_dir.exists())
        self.assertTrue(marker.exists())
        self.assertTrue(self.native.mounted)
        self.assertFalse(any(command[0] == "/usr/bin/umount" for command in self.native.calls))

        # Restore the original inode is not possible; a lookup failure is also
        # fail-closed and independently retains a valid live image.
        self.root.joinpath(REQUEST_ID).rename(self.root / (REQUEST_ID + "-held"))
        self.native.calls.clear()
        self.native.findmnt_calls = 0
        self.native.mounted = False
        self.native.mount_record = None
        handle = self.create(request_id="b" * 32)
        self.native.fail_findmnt_call = self.native.findmnt_calls + 1
        with self.assertRaisesRegex(RuntimeError, "observation failed|findmnt failed"):
            handle.release(work_stopped=True)
        self.assertTrue(Path(handle.mount_path).parent.exists())
        self.assertTrue(self.native.mounted)
        self.assertFalse(any(command[0] == "/usr/bin/umount" for command in self.native.calls))

    def reclaim(self, *, work_stopped: bool = True) -> bool:
        return scratch.reclaim_scratch(str(self.root), REQUEST_ID, size_bytes=SIZE, work_stopped=work_stopped)

    def interrupted(self, allowed: int, call) -> bool:
        """Stop before one change, native command or write. Report whether it was reached."""
        interruption = Interruption(allowed)
        with interruption.active((os, "open"), (os, "write"), (os, "ftruncate"), (scratch.subprocess, "run")):
            try:
                call()
            except Killed:
                pass
        return interruption.reached

    def test_reclaim_finishes_after_an_interruption_at_any_step(self) -> None:
        phases = set()
        for allowed in count():
            if not self.interrupted(allowed, lambda: self.create().release(work_stopped=True)):
                break
            request_dir, image, marker = self._paths()
            with self.subTest(allowed=allowed):
                if marker.exists() and marker.read_text():
                    phases.add((json.loads(marker.read_text())["phase"], image.exists(), self.native.mounted))
                # Recovery can be interrupted as well, and a repeated call continues.
                for step in count():
                    if not self.interrupted(step, self.reclaim):
                        break
                self.assertFalse(request_dir.exists())
                self.assertFalse(self.native.mounted)
                self.assertFalse(self.reclaim())
        self.assertEqual(phases, {
            ("preparing", False, False), ("preparing", True, False),
            ("prepared", True, False), ("prepared", True, True), ("prepared", False, False),
        })

    def test_reclaim_accepts_device_numbers_changed_by_a_reboot(self) -> None:
        self.create()
        _request_dir, _image, marker = self._paths()
        self.native.mounted = False
        saved = json.loads(marker.read_text())
        devices = [name for name in saved if name.endswith("_dev")]
        self.assertEqual(len(devices), 4)
        marker.write_text(json.dumps({**saved, "image_dev": saved["image_dev"] + 1}))
        with self.assertRaisesRegex(ValueError, "spans filesystems"):
            self.reclaim()
        self._assert_evidence()
        marker.write_text(json.dumps({**saved, **{name: saved[name] + 1 for name in devices}}))
        self.assertTrue(self.reclaim())

    def test_reclaim_retains_everything_it_cannot_identify(self) -> None:
        self.create()
        request_dir, image, marker = self._paths()
        saved, live = marker.read_text(), dict(json.loads(marker.read_text()))
        mount = {"id": 9, "source": "/dev/loop7", "fstype": "ext4", "target": live["mount_path"],
                 "options": "rw,nodev,nosuid", "maj:min": "7:7"}

        def refuse(message: str, **options) -> None:
            before = sorted(path.name for path in request_dir.iterdir())
            self.native.calls.clear()
            with self.subTest(message), self.assertRaisesRegex((RuntimeError, ValueError), message):
                self.reclaim(**options)
            self.assertEqual(sorted(path.name for path in request_dir.iterdir()), before)
            self.assertFalse(any(call[0] == "/usr/bin/umount" for call in self.native.calls))

        refuse("stopped work", work_stopped=False)
        self.native.mount_record = {**mount, "options": "rw"}
        refuse("identity or safety options")
        self.native.mount_record = {**mount, "target": "/elsewhere"}
        refuse("identity or safety options")
        self.native.mount_record = mount
        self.native.fail_findmnt_call = self.native.findmnt_calls + 1
        refuse("findmnt failed")
        self.native.fail_findmnt_call = None
        (request_dir / "notes").write_text("evidence")
        refuse("unexpected entries")
        (request_dir / "notes").unlink()
        for change in ({"request_id": "b" * 32}, {"image_ino": 1}, {"phase": "unknown"}, {"schema": 1}):
            marker.write_text(json.dumps({**live, **change}))
            refuse("marker|image identity")
        marker.write_text("{")
        refuse("malformed")
        marker.write_text(saved)
        image.chmod(0o644)
        refuse("regular 0600")
        image.chmod(0o600)
        self.native.fail_umount = True
        with self.assertRaisesRegex(RuntimeError, "busy or unconfirmed"):
            self.reclaim()
        self._assert_evidence()
        self.native.fail_umount = False
        self.native.mounted = False
        (request_dir / "fs" / "file").touch()
        refuse("not empty")
        (request_dir / "fs" / "file").unlink()
        self.assertTrue(self.reclaim())


if __name__ == "__main__":
    unittest.main()
