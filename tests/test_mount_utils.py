"""Tests for mount validation and SMB boundary utilities."""

from __future__ import annotations

import io
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, call, patch

from lib import mount_utils


def completed(returncode: int = 0, stdout: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(["mountpoint"], returncode, stdout, "")


class TestMountPathHelpers(unittest.TestCase):
    def test_is_path_under_mnt_uses_path_boundary(self) -> None:
        cases = {
            "/mnt": True,
            "/mnt/data": True,
            "/mnt-data": False,
            "/var/mnt/data": False,
            "/home/user": False,
            "/mntextra": False,
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                self.assertEqual(mount_utils.is_path_under_mnt(path), expected)

    def test_get_mount_ancestor_returns_closest_mounted_parent(self) -> None:
        checked = []

        def run(command: list[str], capture_output: bool, **kwargs):
            del capture_output
            del kwargs
            checked.append(command[-1])
            return completed(0 if command[-1] == "/mnt/data" else 1)

        with patch.object(mount_utils.subprocess, "run", side_effect=run):
            result = mount_utils.get_mount_ancestor("/mnt/data/logs/app.log")

        self.assertEqual(result, "/mnt/data")
        self.assertEqual(checked, ["/mnt/data/logs/app.log", "/mnt/data/logs", "/mnt/data"])

    def test_get_mount_ancestor_returns_none_without_mount(self) -> None:
        with patch.object(mount_utils.subprocess, "run", return_value=completed(1)) as run:
            result = mount_utils.get_mount_ancestor("/tmp/data")
        self.assertIsNone(result)
        self.assertEqual(run.call_count, 2)

    def test_get_mount_ancestor_fails_closed_when_probe_times_out(self) -> None:
        with patch.object(
            mount_utils.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired("mountpoint", 15),
        ):
            self.assertIsNone(mount_utils.get_mount_ancestor("/mnt/data"))


class TestSmbConnectivity(unittest.TestCase):
    def test_readonly_source_uses_containing_mount_and_never_writes(self):
        child = '/srv/share/child'
        with patch.object(mount_utils, 'is_path_mounted', return_value=True), \
             patch.object(mount_utils.subprocess, 'run', return_value=completed(stdout='cifs')) as run, \
             patch.object(mount_utils, '_run_smb_filesystem_probe', return_value=True) as probe:
            self.assertTrue(mount_utils.validate_smb_connectivity(child, writable=False))
            self.assertEqual(run.call_args.args[0][-2:], ['--target', child])
            self.assertEqual(probe.call_args.kwargs, {'writable': False})
            self.assertTrue(mount_utils.validate_smb_connectivity(child))
        self.assertEqual(probe.call_args.kwargs, {'writable': True})

    def test_smb_file_operations_run_in_a_separate_child(self):
        process = Mock()
        process.wait.return_value = 0
        with patch.object(mount_utils.subprocess, 'Popen', return_value=process) as popen:
            self.assertTrue(mount_utils._run_smb_filesystem_probe('/mnt/share', writable=False))
        args, kwargs = popen.call_args
        self.assertEqual(args[0][-3:], ['--smb-probe-worker', '/mnt/share', '0'])
        self.assertEqual(kwargs['stdin'], subprocess.DEVNULL)
        self.assertEqual(kwargs['stdout'], subprocess.DEVNULL)
        self.assertEqual(kwargs['stderr'], subprocess.DEVNULL)
        self.assertFalse(kwargs.get('start_new_session', False))
        process.wait.assert_called_once_with(timeout=mount_utils._SMB_PROBE_IO_TIMEOUT_SECONDS)

    def test_timed_out_probe_is_terminated_and_supervised_until_exit(self):
        process = Mock()
        process.wait.side_effect = [
            subprocess.TimeoutExpired('probe', 15),
            subprocess.TimeoutExpired('probe', 1),
            -9,
        ]
        stdout = io.StringIO()
        with patch.object(mount_utils.subprocess, 'Popen', return_value=process), \
             redirect_stdout(stdout):
            self.assertFalse(mount_utils._run_smb_filesystem_probe('/mnt/share', writable=True))
        process.terminate.assert_called_once_with()
        process.kill.assert_called_once_with()
        self.assertEqual(process.wait.call_args_list, [
            call(timeout=15), call(timeout=1), call(),
        ])
        self.assertIn('temporary file may remain', stdout.getvalue())

    def test_interrupted_probe_wait_still_reaps_its_child(self):
        process = Mock()
        process.wait.side_effect = [KeyboardInterrupt(), -15]
        with patch.object(mount_utils.subprocess, 'Popen', return_value=process), \
             self.assertRaises(KeyboardInterrupt):
            mount_utils._run_smb_filesystem_probe('/mnt/share', writable=False)
        process.terminate.assert_called_once_with()
        process.wait.assert_has_calls([
            call(timeout=mount_utils._SMB_PROBE_IO_TIMEOUT_SECONDS),
            call(timeout=mount_utils._SMB_PROBE_TERMINATION_GRACE_SECONDS),
        ])

    def test_probe_preserves_existing_diagnostic_names(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            paths = [os.path.join(directory, name) for name in
                     ('.smb_connectivity_test', '.accessibility_test')]
            for path in paths:
                with open(path, 'w') as stream:
                    stream.write('user data')
            mount_utils._probe_writable_directory(directory)
            self.assertEqual(len(os.listdir(directory)), 2)
            for path in paths:
                with open(path) as stream:
                    self.assertEqual(stream.read(), 'user data')

    def test_validate_smb_connectivity_checks_type_and_file_operations(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            stdout = io.StringIO()
            with patch.object(mount_utils, "is_path_mounted", return_value=True), patch.object(mount_utils.subprocess, "run", return_value=completed(stdout="cifs")), patch.object(mount_utils, '_run_smb_filesystem_probe', return_value=True):
                with redirect_stdout(stdout):
                    result = mount_utils.validate_smb_connectivity(directory)
            self.assertFalse(os.path.exists(os.path.join(directory, ".smb_connectivity_test")))

        self.assertTrue(result)
        self.assertIn("SMB connectivity test passed", stdout.getvalue())

    def test_validate_smb_connectivity_rejects_non_smb_and_unmounted_paths(self) -> None:
        with patch.object(mount_utils, "is_path_mounted", return_value=True), patch.object(mount_utils.subprocess, "run", return_value=completed(stdout="ext4")):
            self.assertFalse(mount_utils.validate_smb_connectivity("/srv/data"))

        stdout = io.StringIO()
        with patch.object(mount_utils, "is_path_mounted", return_value=False), redirect_stdout(stdout):
            self.assertFalse(mount_utils.validate_smb_connectivity("/mnt/missing"))
        self.assertIn("Path is not mounted", stdout.getvalue())

    def test_validate_smb_connectivity_handles_findmnt_failure(self) -> None:
        with patch.object(mount_utils, "is_path_mounted", return_value=True), patch.object(mount_utils.subprocess, "run", side_effect=subprocess.CalledProcessError(1, ["findmnt"])):
            self.assertFalse(mount_utils.validate_smb_connectivity("/mnt/share"))


if __name__ == "__main__":
    unittest.main()
