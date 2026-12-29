"""Tests for common.service_tools.cleanup_maintenance."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '../..'))

from common.service_tools import cleanup_maintenance


def setUpModule() -> None:
    for target, kwargs in (
        ("maintenance_lock", {"side_effect": lambda: nullcontext(True)}),
        ("is_proxmox_host", {"return_value": False}),
        ("process_uses_path", {"return_value": False}),
    ):
        mocker = patch.object(cleanup_maintenance, target, **kwargs)
        mocker.start()
        unittest.addModuleCleanup(mocker.stop)


class TestCleanupMaintenance(unittest.TestCase):
    @patch("common.service_tools.cleanup_maintenance.notify_if_storage_still_low")
    @patch("common.service_tools.cleanup_maintenance.cleanup_stale_crash_reports", return_value=[])
    @patch("common.service_tools.cleanup_maintenance.cleanup_stale_basaltwater_tmp_artifacts", return_value=[])
    @patch("common.service_tools.cleanup_maintenance.run_optional_cleanup", return_value=None)
    @patch("common.service_tools.cleanup_maintenance.cleanup_filesystem_free_space", return_value=None)
    @patch("common.service_tools.cleanup_maintenance.audit_package_database", return_value=None)
    @patch("common.service_tools.cleanup_maintenance.cleanup_unused_packages", return_value=[])
    @patch("common.service_tools.cleanup_maintenance.cleanup_apt_cache", return_value=[])
    @patch("common.service_tools.cleanup_maintenance.load_notification_configs_from_state", return_value=[])
    def test_successful_cleanup_returns_zero(
        self,
        _configs,
        mock_apt,
        mock_unused_packages,
        mock_package_audit,
        mock_trim,
        mock_optional,
        mock_tmp_cleanup,
        mock_crash_cleanup,
        mock_low_space,
    ):
        call_order = Mock()
        call_order.attach_mock(mock_crash_cleanup, "crash_cleanup")
        call_order.attach_mock(mock_trim, "trim")
        call_order.attach_mock(mock_low_space, "storage_check")
        with self.assertLogs(cleanup_maintenance.logger, level="INFO") as logs:
            result = cleanup_maintenance.main()
        self.assertEqual(result, 0)
        mock_apt.assert_called_once()
        mock_unused_packages.assert_called_once()
        mock_package_audit.assert_called_once()
        mock_trim.assert_called_once()
        self.assertEqual(mock_optional.call_count, 3)
        # Stale Basaltwater tmp cleanup runs once per known temp directory (/tmp, /var/tmp).
        self.assertEqual(mock_tmp_cleanup.call_count, len(cleanup_maintenance.BASALTWATER_TMP_DIRS))
        self.assertEqual(
            mock_crash_cleanup.call_count,
            len(cleanup_maintenance.CRASH_REPORT_DIRS),
        )
        mock_low_space.assert_called_once()
        ordered_names = [call[0] for call in call_order.mock_calls]
        self.assertLess(
            max(index for index, name in enumerate(ordered_names) if name == "crash_cleanup"),
            ordered_names.index("trim"),
        )
        self.assertLess(ordered_names.index("trim"), ordered_names.index("storage_check"))
        joined = "\n".join(logs.output)
        self.assertIn("Starting cleanup maintenance", joined)
        self.assertIn("Cleanup maintenance completed successfully", joined)

    @patch("common.service_tools.cleanup_maintenance.notify_if_storage_still_low")
    @patch("common.service_tools.cleanup_maintenance.cleanup_stale_crash_reports", return_value=[])
    @patch("common.service_tools.cleanup_maintenance.cleanup_stale_basaltwater_tmp_artifacts", return_value=[])
    @patch("common.service_tools.cleanup_maintenance.send_notification_safe")
    @patch(
        "common.service_tools.cleanup_maintenance.run_optional_cleanup",
        side_effect=[None, "journal vacuum: failed", None],
    )
    @patch("common.service_tools.cleanup_maintenance.cleanup_filesystem_free_space", return_value=None)
    @patch("common.service_tools.cleanup_maintenance.audit_package_database", return_value=None)
    @patch("common.service_tools.cleanup_maintenance.cleanup_unused_packages", return_value=[])
    @patch("common.service_tools.cleanup_maintenance.cleanup_apt_cache", return_value=[])
    @patch("common.service_tools.cleanup_maintenance.load_notification_configs_from_state", return_value=["cfg"])
    def test_failure_notifies(
        self,
        _configs,
        _apt,
        _unused_packages,
        _package_audit,
        _trim,
        _optional,
        mock_notify,
        _tmp_cleanup,
        _crash_cleanup,
        mock_low_space,
    ):
        result = cleanup_maintenance.main()
        self.assertEqual(result, 1)
        mock_notify.assert_called_once()
        self.assertIn("cleanup maintenance failed", mock_notify.call_args.kwargs["subject"])
        self.assertIn("journal vacuum: failed", mock_notify.call_args.kwargs["details"])
        mock_low_space.assert_called_once()


class TestCleanupHelpers(unittest.TestCase):
    def test_proxmox_uses_kernel_only_cleanup_without_autoremove_or_mark_changes(self):
        with (
            patch.object(cleanup_maintenance, "is_proxmox_host", return_value=True),
            patch.object(cleanup_maintenance, "cleanup_proxmox_kernels", return_value=[]) as kernel_cleanup,
            patch.object(cleanup_maintenance, "obsolete_manual_kernels") as kernels,
            patch.object(cleanup_maintenance, "run_cleanup_command") as command,
        ):
            self.assertEqual(cleanup_maintenance.cleanup_unused_packages(), [])
        kernels.assert_not_called()
        command.assert_not_called()
        kernel_cleanup.assert_called_once()

    def test_freed_space_is_measured_only_for_a_saved_result(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "nested", "archive.deb")
            os.mkdir(os.path.dirname(path))

            def clean():
                with open(path, "wb") as stream:
                    stream.write(b"x" * 65536)
                with cleanup_maintenance._measured(lambda: cleanup_maintenance._files_size(root, "/missing-fixture")):
                    os.unlink(path)

            for reporting in (True, False):
                with patch.object(cleanup_maintenance, "reporting", return_value=reporting), \
                        patch.object(cleanup_maintenance, "note_reclaimed") as reclaimed:
                    clean()
                self.assertEqual([call.args[0] >= 65536 for call in reclaimed.call_args_list], [True] if reporting else [])

    def test_package_size_that_cannot_be_read_twice_is_not_reported(self):
        listing = subprocess.CompletedProcess([], 0, "installed 100\nconfig-files 50\ninstalled 20\ninstalled\n", "")
        smaller = subprocess.CompletedProcess([], 0, "installed 100\n", "")
        for after, expected in ((smaller, [20 * 1024]), (subprocess.CompletedProcess([], 1, "", ""), []), (OSError(), [])):
            with self.subTest(after=after), patch.object(cleanup_maintenance, "reporting", return_value=True), \
                    patch.object(cleanup_maintenance, "run_command", side_effect=[listing, after]), \
                    patch.object(cleanup_maintenance, "note_reclaimed") as reclaimed:
                with cleanup_maintenance._measured(cleanup_maintenance._installed_packages_size):
                    pass
            self.assertEqual([call.args[0] for call in reclaimed.call_args_list], expected)

    def test_busy_setup_defers_apt_and_dpkg_checks(self):
        with (
            patch.object(cleanup_maintenance, "note_deferred") as deferred,
            patch.object(cleanup_maintenance, "maintenance_lock", side_effect=lambda: nullcontext(False)),
            patch.object(cleanup_maintenance, "cleanup_apt_cache") as cache,
            patch.object(cleanup_maintenance, "cleanup_unused_packages") as packages,
            patch.object(cleanup_maintenance, "audit_package_database") as audit,
        ):
            self.assertEqual(cleanup_maintenance.cleanup_package_tasks(), [])
        deferred.assert_called_once_with("packages", "maintenance_running")
        cache.assert_not_called()
        packages.assert_not_called()
        audit.assert_not_called()

    def test_incomplete_package_state_prevents_apt_cleanup(self):
        with (
            patch.object(cleanup_maintenance, "audit_package_database", return_value="dpkg is incomplete"),
            patch.object(cleanup_maintenance, "managed_maintenance_activity") as activity,
            patch.object(cleanup_maintenance, "cleanup_apt_cache") as cache,
            patch.object(cleanup_maintenance, "cleanup_unused_packages") as packages,
        ):
            self.assertEqual(cleanup_maintenance.cleanup_package_tasks(), ["dpkg is incomplete"])
        activity.assert_not_called()
        cache.assert_not_called()
        packages.assert_not_called()

    def test_package_cleanup_records_apt_cleanup_maintenance_window(self):
        events: list[str] = []

        class _Guard:
            def __enter__(self):
                events.append("enter")

            def __exit__(self, *_exc):
                events.append("exit")

        with (
            patch.object(cleanup_maintenance, "audit_package_database", return_value=None),
            patch.object(cleanup_maintenance, "managed_maintenance_activity", return_value=_Guard()) as activity,
            patch.object(cleanup_maintenance, "cleanup_apt_cache", side_effect=lambda: events.append("cache") or []),
            patch.object(cleanup_maintenance, "cleanup_unused_packages", side_effect=lambda: events.append("unused") or []),
        ):
            self.assertEqual(cleanup_maintenance.cleanup_package_tasks(), [])
        activity.assert_called_once_with("apt_cleanup")
        self.assertEqual(events, ["enter", "cache", "unused", "exit"])

    def test_unsafe_lock_reports_failure_without_touching_packages(self):
        with (
            patch.object(cleanup_maintenance, "maintenance_lock", side_effect=ValueError("Unsafe lock")),
            patch.object(cleanup_maintenance, "cleanup_apt_cache") as cache,
            patch.object(cleanup_maintenance, "cleanup_unused_packages") as packages,
        ):
            self.assertEqual(cleanup_maintenance.cleanup_package_tasks(), ["package cleanup lock: Unsafe lock"])
        cache.assert_not_called()
        packages.assert_not_called()

    @patch("common.service_tools.cleanup_maintenance.run_command")
    def test_run_cleanup_command_logs_structured_failure(self, mock_run_command):
        mock_run_command.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout="",
            stderr="permission denied",
        )

        with self.assertLogs(cleanup_maintenance.logger, level="WARNING") as logs:
            failure = cleanup_maintenance.run_cleanup_command(["apt-get", "clean"], "APT clean")

        self.assertEqual(failure, "APT clean: permission denied")
        self.assertIn("APT clean failed | stderr='permission denied'", "\n".join(logs.output))

    @patch("common.service_tools.cleanup_maintenance.run_command")
    def test_run_cleanup_command_reports_timeout(self, mock_run_command):
        mock_run_command.side_effect = subprocess.TimeoutExpired(["journalctl"], timeout=600)

        with self.assertLogs(cleanup_maintenance.logger, level="WARNING") as logs:
            failure = cleanup_maintenance.run_cleanup_command(["journalctl"], "journal vacuum")

        self.assertEqual(failure, "journal vacuum: timed out after 600s")
        self.assertIn("journal vacuum timed out", "\n".join(logs.output))

    @patch("common.service_tools.cleanup_maintenance.run_command", side_effect=OSError("missing"))
    def test_run_cleanup_command_reports_os_error(self, _run_command):
        failure = cleanup_maintenance.run_cleanup_command(["missing"], "optional cleanup")

        self.assertEqual(failure, "optional cleanup: missing")

    @patch("common.service_tools.cleanup_maintenance.run_command")
    @patch(
        "common.service_tools.cleanup_maintenance.shutil.which",
        return_value="/usr/bin/apt-get",
    )
    def test_cleanup_apt_cache_uses_noninteractive_env(self, _which, mock_run_command):
        mock_run_command.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        cleanup_maintenance.cleanup_apt_cache()

        mock_run_command.assert_called_once()
        first_call = mock_run_command.call_args_list[0]
        self.assertEqual(
            first_call.args[0],
            ["/usr/bin/apt-get", "clean", "-o", "DPkg::Lock::Timeout=300"],
        )
        self.assertEqual(first_call.kwargs["env"]["DEBIAN_FRONTEND"], "noninteractive")

    @patch("common.service_tools.cleanup_maintenance.run_cleanup_command", return_value=None)
    @patch("common.service_tools.cleanup_maintenance.shutil.which", return_value="/usr/bin/apt-get")
    def test_cleanup_unused_packages_autoremoves_with_purge(
        self,
        _which,
        mock_cleanup,
    ):
        with patch("common.service_tools.cleanup_maintenance.obsolete_manual_kernels", return_value=[]):
            result = cleanup_maintenance.cleanup_unused_packages()

        self.assertEqual(result, [])
        mock_cleanup.assert_called_once_with(
            [
                "/usr/bin/apt-get",
                "autoremove",
                "--purge",
                "-y",
                "-qq",
                "-o",
                "DPkg::Lock::Timeout=300",
            ],
            "APT unused package cleanup",
            env=mock_cleanup.call_args.kwargs["env"],
        )
        self.assertEqual(
            mock_cleanup.call_args.kwargs["env"]["DEBIAN_FRONTEND"],
            "noninteractive",
        )

    @patch("common.service_tools.cleanup_maintenance.run_cleanup_command", return_value=None)
    @patch("common.service_tools.cleanup_maintenance.shutil.which", return_value="/usr/bin/apt-get")
    def test_cleanup_unused_packages_retains_residual_configuration(
        self,
        _which,
        mock_cleanup,
    ):
        with patch("common.service_tools.cleanup_maintenance.obsolete_manual_kernels", return_value=[]):
            cleanup_maintenance.cleanup_unused_packages()

        command = mock_cleanup.call_args.args[0]
        self.assertNotIn("~c", command)
        self.assertNotEqual(command[1], "purge")

    @patch("common.service_tools.cleanup_maintenance.run_command")
    @patch(
        "common.service_tools.cleanup_maintenance.shutil.which",
        return_value="/usr/bin/dpkg",
    )
    def test_audit_package_database_accepts_clean_state(self, _which, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="",
            stderr="",
        )

        failure = cleanup_maintenance.audit_package_database()

        self.assertIsNone(failure)
        mock_run.assert_called_once_with(["/usr/bin/dpkg", "--audit"], timeout=60)

    @patch("common.service_tools.cleanup_maintenance.run_command")
    @patch(
        "common.service_tools.cleanup_maintenance.shutil.which",
        return_value="/usr/bin/dpkg",
    )
    def test_audit_package_database_reports_dpkg_findings(self, _which, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="package is only half configured",
            stderr="",
        )

        failure = cleanup_maintenance.audit_package_database()

        self.assertEqual(
            failure,
            "package database audit: package is only half configured",
        )

    @patch("common.service_tools.cleanup_maintenance.run_cleanup_command", return_value=None)
    @patch(
        "common.service_tools.cleanup_maintenance.shutil.which",
        return_value="/usr/bin/journalctl",
    )
    def test_journal_cleanup_rotates_and_enforces_age_and_size(self, _which, mock_cleanup):
        cleanup_maintenance.run_optional_cleanup(
            ["journalctl"],
            [
                "--rotate",
                f"--vacuum-size={cleanup_maintenance.JOURNAL_MAX_USE}",
                f"--vacuum-time={cleanup_maintenance.JOURNAL_MAX_AGE}",
            ],
            "journal rotation and vacuum",
        )

        mock_cleanup.assert_called_once_with(
            [
                "/usr/bin/journalctl",
                "--rotate",
                f"--vacuum-size={cleanup_maintenance.JOURNAL_MAX_USE}",
                f"--vacuum-time={cleanup_maintenance.JOURNAL_MAX_AGE}",
            ],
            "journal rotation and vacuum",
        )

    @patch("common.service_tools.cleanup_maintenance.run_cleanup_command", return_value=None)
    @patch(
        "common.service_tools.cleanup_maintenance.shutil.which",
        side_effect=[None, "/usr/bin/pip"],
    )
    def test_run_optional_cleanup_uses_first_available_executable(self, _which, mock_cleanup):
        result = cleanup_maintenance.run_optional_cleanup(
            ["pip3", "pip"],
            ["cache", "purge"],
            "pip cache cleanup",
        )

        self.assertIsNone(result)
        mock_cleanup.assert_called_once_with(
            ["/usr/bin/pip", "cache", "purge"],
            "pip cache cleanup",
        )

    @patch("common.service_tools.cleanup_maintenance.run_optional_cleanup", return_value=None)
    @patch("common.service_tools.cleanup_maintenance.shutil.which", return_value=None)
    @patch("common.service_tools.cleanup_maintenance.is_container", return_value=False)
    def test_cleanup_filesystem_free_space_trims_host(
        self,
        _is_container,
        _which,
        mock_optional,
    ):
        result = cleanup_maintenance.cleanup_filesystem_free_space()

        self.assertIsNone(result)
        mock_optional.assert_called_once_with(
            ["fstrim"],
            ["--all", "--verbose", "--quiet-unsupported"],
            "filesystem trim",
        )

    @patch("common.service_tools.cleanup_maintenance.run_optional_cleanup")
    @patch("common.service_tools.cleanup_maintenance.run_command")
    @patch(
        "common.service_tools.cleanup_maintenance.shutil.which",
        return_value="/usr/bin/systemctl",
    )
    @patch("common.service_tools.cleanup_maintenance.is_container", return_value=False)
    def test_cleanup_filesystem_free_space_defers_to_native_timer(
        self,
        _is_container,
        _which,
        mock_run,
        mock_optional,
    ):
        mock_run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="",
            stderr="",
        )

        result = cleanup_maintenance.cleanup_filesystem_free_space()

        self.assertIsNone(result)
        mock_run.assert_called_once_with(
            ["/usr/bin/systemctl", "is-active", "--quiet", "fstrim.timer"],
            timeout=10,
        )
        mock_optional.assert_not_called()

    @patch("common.service_tools.cleanup_maintenance.run_optional_cleanup")
    @patch("common.service_tools.cleanup_maintenance.is_container", return_value=True)
    def test_cleanup_filesystem_free_space_skips_container(
        self,
        _is_container,
        mock_optional,
    ):
        result = cleanup_maintenance.cleanup_filesystem_free_space()

        self.assertIsNone(result)
        mock_optional.assert_not_called()

    def test_cleanup_stale_crash_reports_removes_only_old_recognized_files(self):
        with tempfile.TemporaryDirectory() as crash_dir:
            old_core = os.path.join(crash_dir, "core.python.1000.boot.123.zst")
            old_apport = os.path.join(crash_dir, "_usr_bin_python3.1000.crash")
            fresh_core = os.path.join(crash_dir, "core.fresh.1000.boot.456.zst")
            unrelated = os.path.join(crash_dir, "operator-note.txt")
            old_directory = os.path.join(crash_dir, "core.directory")
            old_symlink = os.path.join(crash_dir, "core.symlink")
            for path in (old_core, old_apport, fresh_core, unrelated):
                with open(path, "w", encoding="utf-8") as file_obj:
                    file_obj.write("x")
            os.mkdir(old_directory)
            os.symlink(old_core, old_symlink)

            old_time = time.time() - (31 * 24 * 60 * 60)
            for path in (old_core, old_apport, unrelated, old_directory):
                os.utime(path, (old_time, old_time))

            failures = cleanup_maintenance.cleanup_stale_crash_reports(
                crash_dir=crash_dir,
                max_age_days=30,
            )

            self.assertEqual(failures, [])
            self.assertFalse(os.path.exists(old_core))
            self.assertFalse(os.path.exists(old_apport))
            self.assertTrue(os.path.exists(fresh_core))
            self.assertTrue(os.path.exists(unrelated))
            self.assertTrue(os.path.isdir(old_directory))
            self.assertTrue(os.path.islink(old_symlink))

    def test_cleanup_stale_crash_reports_reports_remove_failure(self):
        with tempfile.TemporaryDirectory() as crash_dir:
            old_core = os.path.join(crash_dir, "core.python.1000.boot.123.zst")
            with open(old_core, "w", encoding="utf-8") as file_obj:
                file_obj.write("x")
            old_time = time.time() - (31 * 24 * 60 * 60)
            os.utime(old_core, (old_time, old_time))

            with patch(
                "common.service_tools.cleanup_maintenance.os.unlink",
                side_effect=OSError("busy"),
            ):
                failures = cleanup_maintenance.cleanup_stale_crash_reports(
                    crash_dir=crash_dir,
                    max_age_days=30,
                )

            self.assertEqual(failures, [f"{old_core}: busy"])

    @patch("lib.temporary_storage.process_uses_path", return_value=False)
    def test_cleanup_stale_basaltwater_tmp_artifacts_removes_only_old_owned_paths(self, _active):
        with tempfile.TemporaryDirectory() as tmp_dir:
            old_dir = os.path.join(tmp_dir, "basaltwater_setup_build_abcd")
            old_file = os.path.join(tmp_dir, "antistatic-server-linux-amd64.v1")
            fresh_file = os.path.join(tmp_dir, "basaltwater_deploy_fresh")
            unrelated_file = os.path.join(tmp_dir, "unrelated")
            os.mkdir(old_dir)
            for path in (old_file, fresh_file, unrelated_file):
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("x")

            old_time = time.time() - (8 * 24 * 60 * 60)
            os.utime(old_dir, (old_time, old_time))
            os.utime(old_file, (old_time, old_time))

            failures = cleanup_maintenance.cleanup_stale_basaltwater_tmp_artifacts(
                tmp_dir=tmp_dir,
                max_age_days=7,
            )

            self.assertEqual(failures, [])
            self.assertFalse(os.path.exists(old_dir))
            self.assertFalse(os.path.exists(old_file))
            self.assertTrue(os.path.exists(fresh_file))
            self.assertTrue(os.path.exists(unrelated_file))

    def test_cleanup_abandoned_panel_dev_directories(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            old = tempfile.mkdtemp(prefix="basaltwater-panel-dev-", dir=tmp_dir)
            active = tempfile.mkdtemp(prefix="basaltwater-panel-dev-", dir=tmp_dir)
            fresh = tempfile.mkdtemp(prefix="basaltwater-panel-dev-", dir=tmp_dir)
            unrelated = os.path.join(tmp_dir, "basaltwater-panel-dev-workspace")
            os.mkdir(unrelated)
            old_time = time.time() - 8 * 86400
            for path in (old, active, unrelated):
                os.utime(path, (old_time, old_time))

            with patch("lib.temporary_storage.process_uses_path", side_effect=lambda path, **_: path == active):
                failures = cleanup_maintenance.cleanup_stale_basaltwater_tmp_artifacts(tmp_dir=tmp_dir)

            self.assertEqual(failures, [])
            self.assertFalse(os.path.exists(old))
            for path in (active, fresh, unrelated):
                self.assertTrue(os.path.isdir(path), path)

    @patch("lib.temporary_storage.process_uses_path", return_value=False)
    def test_cleanup_stale_basaltwater_tmp_artifacts_reports_remove_failure(self, _active):
        with tempfile.TemporaryDirectory() as tmp_dir:
            old_dir = os.path.join(tmp_dir, "basaltwater_recall_abcd")
            os.mkdir(old_dir)
            old_time = time.time() - (8 * 24 * 60 * 60)
            os.utime(old_dir, (old_time, old_time))

            with patch(
                "common.service_tools.cleanup_maintenance.shutil.rmtree",
                side_effect=OSError("busy"),
            ):
                failures = cleanup_maintenance.cleanup_stale_basaltwater_tmp_artifacts(
                    tmp_dir=tmp_dir,
                    max_age_days=7,
                )

            failure, = failures
            self.assertTrue(failure.startswith(f"{old_dir}: busy (retained at "))

    @patch("common.service_tools.cleanup_maintenance.validate_filesystem_path")
    @patch("common.service_tools.cleanup_maintenance.run_command")
    @patch(
        "common.service_tools.cleanup_maintenance.shutil.which",
        return_value="/usr/bin/findmnt",
    )
    def test_discover_local_mount_points_flattens_tree_and_skips_remote(
        self,
        _which,
        mock_run,
        _validate_path,
    ):
        mock_run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=(
                '{"filesystems": [{"target": "/", "fstype": "ext4", '
                '"children": [{"target": "/srv/data", "fstype": "xfs"}, '
                '{"target": "/home/agent/.npm", "fstype": "xfs", '
                '"fsroot": "/.basaltwater/home/agent/.npm"}, '
                '{"target": "/mnt/nfs", "fstype": "nfs4"}, '
                '{"target": "/mnt/ssh", "fstype": "fuse.sshfs"}]}]}'
            ),
            stderr="",
        )

        with patch.object(cleanup_maintenance, "_mounts", return_value={
            "/": "ext4", "/tmp": "tmpfs", "/run": "tmpfs",
        }):
            mounts, complete = cleanup_maintenance.discover_local_mount_points()

        self.assertEqual(mounts, ["/", "/tmp", "/srv/data"])
        self.assertTrue(complete)
        mock_run.assert_called_once_with(
            [
                "/usr/bin/findmnt",
                "--json",
                "--real",
                "--output",
                "TARGET,FSTYPE,FSROOT",
            ],
            timeout=30,
        )

    @patch("common.service_tools.cleanup_maintenance.run_command")
    @patch(
        "common.service_tools.cleanup_maintenance.shutil.which",
        return_value="/usr/bin/findmnt",
    )
    def test_discover_local_mount_points_falls_back_on_invalid_json(
        self,
        _which,
        mock_run,
    ):
        mock_run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="not json",
            stderr="",
        )

        with patch.object(cleanup_maintenance, "_mounts", return_value={"/": "ext4", "/tmp": "tmpfs"}):
            mounts, complete = cleanup_maintenance.discover_local_mount_points()

        self.assertEqual(mounts, ["/", "/tmp"])
        self.assertFalse(complete)

    @patch.object(cleanup_maintenance, "os", spec=os)
    @patch(
        "common.service_tools.cleanup_maintenance.discover_local_mount_points",
        return_value=(["/", "/bind", "/srv/data"], True),
    )
    def test_collect_local_storage_usage_deduplicates_bind_mounts_and_counts_inodes(
        self,
        _discover,
        mock_os,
    ):
        root_usage = SimpleNamespace(
            f_frsize=4096, f_blocks=256000, f_bfree=128000, f_bavail=102400, f_files=100, f_ffree=5,
        )
        data_usage = SimpleNamespace(
            f_frsize=4096, f_blocks=200, f_bfree=50, f_bavail=50, f_files=200, f_ffree=41,
        )
        mock_os.stat.side_effect = [
            SimpleNamespace(st_dev=1),
            SimpleNamespace(st_dev=1),
            SimpleNamespace(st_dev=2),
        ]
        mock_os.statvfs.side_effect = [root_usage, root_usage, data_usage]

        usage, complete = cleanup_maintenance.collect_local_storage_usage()

        self.assertTrue(complete)
        self.assertEqual(set(usage), {"/", "/srv/data"})
        self.assertEqual(usage["/"]["free_mb"], 400)
        self.assertEqual(usage["/"]["usage_percent"], 56)
        self.assertEqual(usage["/"]["inode_usage_percent"], 95)
        self.assertEqual(usage["/srv/data"]["usage_percent"], 75)
        self.assertEqual(usage["/srv/data"]["inode_usage_percent"], 80)

    @patch("common.service_tools.cleanup_maintenance.send_notification_safe")
    @patch("common.service_tools.cleanup_maintenance.collect_local_storage_usage")
    def test_low_space_notification_reports_space_and_inode_pressure(
        self,
        mock_usage,
        mock_notify,
    ):
        mock_usage.return_value = ({
            "/": {
                "total_mb": 1000,
                "used_mb": 920,
                "free_mb": 80,
                "usage_percent": 92,
                "inode_usage_percent": 40,
            },
            "/var/lib/vz": {
                "total_mb": 2000,
                "used_mb": 1400,
                "free_mb": 600,
                "usage_percent": 70,
                "inode_usage_percent": 85,
            },
        }, False)

        with tempfile.TemporaryDirectory() as state_dir:
            with patch.object(
                cleanup_maintenance,
                "STATE_FILE",
                os.path.join(state_dir, "cleanup-state.json"),
            ):
                cleanup_maintenance.notify_if_storage_still_low(["cfg"])

        mock_notify.assert_called_once()
        self.assertIn("storage still low after cleanup", mock_notify.call_args.kwargs["subject"].lower())
        self.assertEqual(mock_notify.call_args.kwargs["status"], "error")
        self.assertIn("/var/lib/vz", mock_notify.call_args.kwargs["details"])
        self.assertIn("inodes=85%", mock_notify.call_args.kwargs["details"])

    @patch("common.service_tools.cleanup_maintenance.send_notification_safe", return_value=True)
    @patch(
        "common.service_tools.cleanup_maintenance.collect_local_storage_usage",
        return_value=({
            "/": {
                "total_mb": 1000,
                "used_mb": 920,
                "free_mb": 80,
                "usage_percent": 92,
                "inode_usage_percent": 40,
            },
        }, True),
    )
    def test_repeated_storage_pressure_is_suppressed(self, _usage, mock_notify):
        with tempfile.TemporaryDirectory() as state_dir:
            with patch.object(
                cleanup_maintenance,
                "STATE_FILE",
                os.path.join(state_dir, "cleanup-state.json"),
            ):
                cleanup_maintenance.notify_if_storage_still_low(["cfg"])
                cleanup_maintenance.notify_if_storage_still_low(["cfg"])

        mock_notify.assert_called_once()

    @patch("common.service_tools.cleanup_maintenance.send_notification_safe", return_value=True)
    def test_storage_pressure_recovery_requires_a_complete_scan(self, mock_notify):
        with tempfile.TemporaryDirectory() as state_dir:
            data = os.path.join(state_dir, "data")
            os.mkdir(data)
            inventory = subprocess.CompletedProcess([], 0, json.dumps({
                "filesystems": [{"target": "/", "fstype": "ext4"}, {"target": data, "fstype": "xfs"}],
            }), "")
            root_healthy = SimpleNamespace(
                f_frsize=4096, f_blocks=4000, f_bfree=2000, f_bavail=2000, f_files=100, f_ffree=50,
            )
            data_healthy = SimpleNamespace(
                f_frsize=4096, f_blocks=8000, f_bfree=4000, f_bavail=4000, f_files=100, f_ffree=50,
            )
            data_full = SimpleNamespace(
                f_frsize=4096, f_blocks=8000, f_bfree=1200, f_bavail=800, f_files=100, f_ffree=50,
            )
            with (
                patch.object(cleanup_maintenance, "STATE_FILE", os.path.join(state_dir, "cleanup-state.json")),
                patch.object(cleanup_maintenance, "_mounts", return_value={}),
                patch.object(cleanup_maintenance.shutil, "which", return_value="/usr/bin/findmnt"),
                patch.object(cleanup_maintenance, "run_command", side_effect=[
                    inventory, inventory, subprocess.TimeoutExpired("findmnt", 30), inventory, inventory,
                ]),
                patch.object(cleanup_maintenance.os, "statvfs", side_effect=[
                    root_healthy, data_full, root_healthy, OSError("probe failed"),
                    root_healthy, root_healthy, SimpleNamespace(
                        f_frsize=4096, f_blocks=0, f_bfree=0, f_bavail=0, f_files=0, f_ffree=0,
                    ), root_healthy, data_healthy,
                ]),
            ):
                cleanup_maintenance.notify_if_storage_still_low(["cfg"])
                firing_state = cleanup_maintenance._load_state()
                self.assertIn("storage_pressure_fingerprint", firing_state)
                self.assertEqual(mock_notify.call_args.kwargs["status"], "error")
                for failure in ("usage probe", "mount discovery", "unknown capacity"):
                    with self.subTest(failure=failure):
                        cleanup_maintenance.notify_if_storage_still_low(["cfg"])
                        self.assertEqual(cleanup_maintenance._load_state(), firing_state)
                        mock_notify.assert_called_once()
                cleanup_maintenance.notify_if_storage_still_low(["cfg"])
                self.assertEqual(cleanup_maintenance._load_state(), {})

        self.assertEqual(mock_notify.call_count, 2)
        self.assertEqual(mock_notify.call_args_list[0].kwargs["state"], "firing")
        self.assertEqual(mock_notify.call_args_list[1].kwargs["state"], "resolved")

    @patch("common.service_tools.cleanup_maintenance.send_notification_safe")
    @patch(
        "common.service_tools.cleanup_maintenance.collect_local_storage_usage",
        return_value=({
            "/": {
                "total_mb": 1000,
                "used_mb": 700,
                "free_mb": 300,
                "usage_percent": 70,
                "inode_usage_percent": 20,
            },
        }, True),
    )
    def test_low_space_notification_skips_when_usage_is_ok(self, _usage, mock_notify):
        cleanup_maintenance.notify_if_storage_still_low([])

        mock_notify.assert_not_called()

    @patch("common.service_tools.cleanup_maintenance.shutil.disk_usage")
    def test_log_tmp_usage_logs_stats(self, mock_usage):
        from collections import namedtuple
        DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
        mock_usage.return_value = DiskUsage(
            total=10 * 1024 * 1024 * 1024,
            used=2 * 1024 * 1024 * 1024,
            free=7 * 1024 * 1024 * 1024,
        )
        with self.assertLogs(cleanup_maintenance.logger, level="DEBUG") as logs:
            cleanup_maintenance.log_tmp_usage("/tmp")
        joined = "\n".join(logs.output)
        self.assertIn("Temp directory usage", joined)
        self.assertIn("tmp_dir='/tmp'", joined)
        self.assertIn("used_mb=2048", joined)
        self.assertIn("usage_percent=23", joined)

    @patch("common.service_tools.cleanup_maintenance.shutil.disk_usage", side_effect=OSError("no such directory"))
    def test_log_tmp_usage_handles_oserror(self, _mock_usage):
        with self.assertLogs(cleanup_maintenance.logger, level="WARNING") as logs:
            cleanup_maintenance.log_tmp_usage("/nonexistent")
        self.assertIn("Could not read temp directory usage", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
