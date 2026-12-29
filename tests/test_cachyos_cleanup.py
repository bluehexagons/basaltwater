"""CachyOS cleanup uses temporary caches and mocked package commands."""

from __future__ import annotations

import ast
from contextlib import ExitStack
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from common import cachyos_cleanup as cleanup
from common import cachyos_steps
from lib.agent.storage import cleanup_t3_rotated_logs
from lib.streamed_process import CommandOutputLimitError
from lib.validation import validate_arch_package_name


class PackageCleanupTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.cache = self.home / "pkg"
        self.cache.mkdir()
        self.lock = self.home / "db.lck"
        self.sorted_names = None
        self.installed = "pacman 1.0-1\n"
        self.error = ""
        stack.enter_context(patch.object(cleanup, "PACKAGE_CACHE", self.cache))
        stack.enter_context(patch.object(cleanup, "PACMAN_LOCK", self.lock))
        self.available = stack.enter_context(patch.object(cleanup, "_cache_available", return_value=True))
        stack.enter_context(patch.object(cleanup.os, "geteuid", return_value=0))
        stack.enter_context(patch.object(cleanup, "is_dry_run", return_value=False))
        self.run = stack.enter_context(patch.object(cleanup, "run", return_value=SimpleNamespace(returncode=0)))
        self.capture = stack.enter_context(patch.object(cleanup, "run_captured", side_effect=self.command))
        # Tests cannot set ctime, so it follows mtime unless a download time is given.
        self.downloaded: dict[Path, float] = {}
        actual_lstat = Path.lstat

        def root_owned(path):
            info = actual_lstat(path)
            changed = self.downloaded.get(path, info.st_mtime)
            # Simulate pacman's root-owned archives without chown or sudo.
            return SimpleNamespace(st_ctime=changed, st_ctime_ns=int(changed * 10**9),
                                   **{key: 0 if key == "st_uid" else getattr(info, key)
                                      for key in ("st_uid", "st_mode", "st_nlink", "st_dev", "st_ino", "st_size",
                                                  "st_atime", "st_mtime", "st_atime_ns", "st_mtime_ns")})

        stack.enter_context(patch.object(Path, "lstat", root_owned))

    def archive(self, name, *, age=40, surplus=True):
        path = self.cache / name
        path.write_text("archive fixture")
        timestamp = time.time() - age * 86400
        os.utime(path, (timestamp, timestamp))
        if surplus and (match := cleanup._ARCHIVE.fullmatch(name)):
            package, _, _, architecture = match[1].rsplit("-", 3)
            for newer in ("9900", "9901"):
                (self.cache / f"{package}-{newer}-1-{architecture}.pkg.tar.zst").touch()
        return path

    def command(self, argv, **kwargs):
        if argv[0] == "/usr/bin/pacman":
            return subprocess.CompletedProcess(argv, 0, self.installed, "")
        names = kwargs["input_data"].decode("ascii").rstrip("\0").split("\0")
        ordered = sorted(names, reverse=True) if self.sorted_names is None else self.sorted_names
        return subprocess.CompletedProcess(argv, 0, "\0".join(ordered) + "\0", self.error)

    def test_removes_only_old_completed_surplus_archives_and_their_signatures(self):
        old = self.archive("example-1.0-1-x86_64.pkg.tar.zst", age=15)
        signature = self.archive(old.name + ".sig", age=15)
        recent = self.archive("recent-1.0-1-x86_64.pkg.tar.zst", age=13)
        partial = self.archive("partial-1.0-1-x86_64.pkg.tar.zst.part")
        installed = self.archive("installed-1.0-1-x86_64.pkg.tar.zst")
        self.installed = "installed 2:1.0-1\n"
        active = self.archive("accessed-1.0-1-x86_64.pkg.tar.zst")
        os.utime(active, (time.time(), active.stat().st_mtime))
        unrelated = self.cache / "personal.txt"
        unrelated.write_text("keep")
        self.assertEqual(cleanup.prune_package_cache(dry_run=False), 2)
        self.assertFalse(old.exists())
        self.assertFalse(signature.exists())
        for path in (recent, partial, installed, active, unrelated):
            self.assertTrue(path.exists())
        sorter = self.capture.call_args_list[0]
        self.assertEqual(sorter.args[0], [cleanup.PACSORT, "--files", "--reverse", "--null"])
        self.assertNotIn(partial.name.encode(), sorter.kwargs["input_data"])

    def test_age_counts_from_the_local_download_not_the_mirror_timestamp(self):
        # Pacman copies the server's Last-Modified time to both atime and mtime.
        recent = self.archive("example-1.0-1-x86_64.pkg.tar.zst", age=200)
        old = self.archive("older-1.0-1-x86_64.pkg.tar.zst", age=200)
        signature = self.archive(old.name + ".sig", age=200)
        self.downloaded = {recent: time.time() - 2 * 86400, old: time.time() - 20 * 86400,
                           signature: time.time() - 2 * 86400}
        self.assertEqual(cleanup.prune_package_cache(dry_run=False), 1)
        self.assertTrue(recent.exists())
        self.assertFalse(old.exists())
        self.assertTrue(signature.exists())

    def interrupted(self, name="download-a1B2c3", *, age=40):
        directory = self.cache / name
        directory.mkdir()
        (directory / "example-1.0-1-x86_64.pkg.tar.zst.part").write_text("partial")
        timestamp = time.time() - age * 86400
        for path in (*directory.iterdir(), directory):
            os.utime(path, (timestamp, timestamp))
        return directory

    @patch.object(cleanup, "_last_used", lambda info: info.st_mtime)
    def test_removes_only_idle_flat_interrupted_download_directories(self):
        old = self.interrupted()
        recent = self.interrupted("download-Recent", age=2)
        unrelated = self.interrupted("download-notes-personal")
        active = self.interrupted("download-Active")
        nested = self.interrupted("download-Nested")
        (nested / "directory").mkdir()
        linked = self.interrupted("download-Linked")
        (linked / "link").symlink_to(unrelated)
        timestamp = time.time() - 40 * 86400
        os.utime(active / "example-1.0-1-x86_64.pkg.tar.zst.part")
        for directory in (nested, linked, active):
            os.utime(directory, (timestamp, timestamp))
        alias = self.cache / "download-Alias1"
        alias.symlink_to(unrelated)
        kept = (recent, unrelated, active, nested, linked)
        before = {path: sorted(entry.name for entry in path.iterdir()) for path in kept}
        self.assertEqual(cleanup.prune_package_cache(dry_run=True), 4)
        self.assertTrue(old.exists())
        summary = {}
        self.assertEqual(cleanup.prune_package_cache(dry_run=False, summary=summary), 1)
        self.assertFalse(old.exists())
        self.assertEqual({path: sorted(entry.name for entry in path.iterdir()) for path in kept}, before)
        self.assertTrue(alias.is_symlink())
        self.assertEqual((summary["archive_count"], summary["reclaimed_bytes"]), (0, len("partial")))

    @patch.object(cleanup, "_last_used", lambda info: info.st_mtime)
    def test_interrupted_downloads_wait_for_a_new_transaction_and_keep_foreign_directories(self):
        directory = self.interrupted()
        with patch.object(cleanup, "_package_transaction_active", side_effect=[False, True]):
            self.assertEqual(cleanup.prune_package_cache(dry_run=False), 0)
        self.assertTrue(directory.exists())
        with patch.object(cleanup, "_download_owners", return_value={12345}):
            self.assertEqual(cleanup.prune_package_cache(dry_run=False), 0)
        self.assertTrue(directory.exists())

    def test_summary_counts_archives_bytes_remaining_space_and_pressure(self):
        old = self.archive("example-1.0-1-x86_64.pkg.tar.zst", age=15)
        (self.cache / (old.name + ".sig")).write_text("signature")
        summary = {}
        with patch.object(cleanup.os, "statvfs", return_value=SimpleNamespace(
                f_bavail=3072, f_frsize=1024**2, f_files=20000, f_favail=19000)):
            cleanup.prune_package_cache(dry_run=False, summary=summary)
        self.assertEqual(summary["archive_count"], 1)
        self.assertGreater(summary["reclaimed_bytes"], 0)
        self.assertEqual(summary["free_bytes"], 3072 * 1024**2)
        self.assertFalse(summary["disk_pressure"])

    def test_retains_two_distinct_complete_versions_per_architecture(self):
        old = self.archive("example-1.0-1-x86_64.pkg.tar.zst", surplus=False)
        retained = [self.archive(name, surplus=False) for name in (
            "example-2.0-1-x86_64.pkg.tar.zst", "example-3.0-1-x86_64.pkg.tar.zst",
            "example-3.0-1-x86_64.pkg.tar.xz", "example-4.0-1-x86_64.pkg.tar.zst.part",
            "example-5.0-1-x86_64.pkg.tar.zst.part", "example-1.0-1-aarch64.pkg.tar.zst",
        )]
        self.assertEqual(cleanup.prune_package_cache(dry_run=False), 1)
        self.assertFalse(old.exists())
        self.assertTrue(all(path.exists() for path in retained))

    def test_preview_never_deletes_or_requests_sudo(self):
        old = self.archive("example-1.0-1-x86_64.pkg.tar.zst")
        self.assertEqual(cleanup.prune_package_cache(dry_run=True), 1)
        self.assertTrue(old.exists())
        self.assertTrue(all(call.args[0][0] != "sudo" for call in self.capture.call_args_list))
        self.run.assert_not_called()

    def test_compact_retains_installed_recent_and_platform_rollback_downloads(self):
        self.installed = "example 1.0-1\n"
        kept = [self.archive("example-1.0-1-any.pkg.tar.zst", surplus=False)]
        for package in ("example", "linux-cachyos-lts", "grub", "lib32-vulkan-intel", "nvidia-utils", "systemd"):
            kept.append(self.archive(f"{package}-3.0-1-any.pkg.tar.zst", surplus=False))
            if package != "example":
                kept.append(self.archive(f"{package}-2.0-1-any.pkg.tar.zst", surplus=False))
        old = self.archive("example-2.0-1-any.pkg.tar.zst", surplus=False)
        kept.append(self.archive("example-2.0-1-aarch64.pkg.tar.zst", surplus=False))
        kept.append(self.archive("example-0.9-1-any.pkg.tar.zst", age=13, surplus=False))
        self.assertEqual(cleanup.prune_package_cache(dry_run=True), 0)
        self.assertEqual(cleanup.prune_package_cache(dry_run=True, compact=True), 1)
        self.assertTrue(old.exists())
        self.assertEqual(cleanup.prune_package_cache(dry_run=False, compact=True), 1)
        self.assertFalse(old.exists())
        self.assertTrue(all(path.exists() for path in kept))

    def test_empty_or_conflicting_inventory_and_hardlinks_protect_archives(self):
        old = self.archive("example-1.0-1-any.pkg.tar.zst")
        for self.installed in ("", "example 1.0-1\nexample 2.0-1\n"):
            with self.assertRaisesRegex(RuntimeError, "no archives were removed"):
                cleanup.prune_package_cache(dry_run=False, compact=True)
        self.installed = "pacman 1.0-1\n"
        (self.cache / "another-name").hardlink_to(old)
        self.assertEqual(cleanup.prune_package_cache(dry_run=False, compact=True), 0)
        self.assertTrue(old.exists())

    def test_pressure_retains_recent_and_installed_versions_and_stops_at_target(self):
        old = self.archive("example-1.0-1-x86_64.pkg.tar.zst", age=10, surplus=False)
        retained = self.archive("example-2.0-1-x86_64.pkg.tar.zst", age=10, surplus=False)
        signature = self.archive(old.name + ".sig", age=10)
        later = self.archive("second-1.0-1-x86_64.pkg.tar.zst", age=10)
        recent = self.archive("recent-1.0-1-x86_64.pkg.tar.zst", age=2)
        installed = self.archive("installed-1.0-1-x86_64.pkg.tar.zst", age=10)
        self.installed = "installed 1.0-1\n"
        with patch.object(cleanup, "_under_pressure", side_effect=[True, True, False]):
            self.assertEqual(cleanup.prune_package_cache(dry_run=False, pressure=True), 2)
        self.assertFalse(old.exists())
        self.assertFalse(signature.exists())
        self.assertTrue(all(path.exists() for path in (later, recent, installed, retained)))

    def test_pressure_threshold_uses_available_bytes_and_inodes(self):
        for free, inodes, supported, expected in ((2 * 1024**3, 10000, True, False),
                (2 * 1024**3 - 1, 10000, True, True), (4 * 1024**3, 9999, True, True),
                (4 * 1024**3, 0, False, False)):
            with self.subTest(free=free, inodes=inodes, supported=supported), patch.object(
                    cleanup.os, "statvfs", return_value=SimpleNamespace(
                        f_bavail=free, f_frsize=1, f_files=int(supported), f_favail=inodes)):
                self.assertEqual(cleanup._under_pressure(), expected)
        with patch.object(cleanup, "_under_pressure", return_value=False):
            self.assertEqual(cleanup.prune_package_cache(dry_run=False, pressure=True), 0)
        self.capture.assert_not_called()

    def test_pressure_setup_previews_and_rechecks_as_root_before_install(self):
        with patch.object(Path, "is_file", return_value=True), patch.object(
                cleanup, "prune_package_cache", return_value=1) as prune:
            cleanup.recover_cachyos_package_space(SimpleNamespace(dry_run=False))
        prune.assert_called_once_with(dry_run=True, pressure=True)
        self.assertEqual(self.run.call_args.args[0][-2:], ["--apply", "--pressure"])
        self.run.reset_mock()
        cleanup.recover_cachyos_package_space(SimpleNamespace(dry_run=True))
        self.run.assert_not_called()

    def test_installed_arch_names_and_epochs_are_retained_after_downgrades(self):
        self.installed = "lm_sensors 1:1.0-1\nexample@stable 1.0-1\n"
        protected = [self.archive(f"{name}-1.0-1-x86_64.pkg.tar.zst")
                     for name in ("lm_sensors", "example@stable")]
        obsolete = self.archive("lm_sensors-0.9-1-x86_64.pkg.tar.zst")
        self.assertEqual(cleanup.prune_package_cache(dry_run=False), 1)
        self.assertFalse(obsolete.exists())
        self.assertTrue(all(path.exists() for path in protected))

    def test_epoch_archives_are_sorted_and_protect_the_exact_installed_version(self):
        names = [
            "example-3:2.0-1-x86_64.pkg.tar.zst",
            "example-2:4.0-1-x86_64.pkg.tar.zst",
            "example-1:3.0-1-x86_64.pkg.tar.zst",
            "example-1:2.0-1-x86_64.pkg.tar.zst",
        ]
        newest, newer, installed, obsolete = [self.archive(name, surplus=False) for name in names]
        malformed = self.archive("example-invalid:1.0-1-x86_64.pkg.tar.zst", surplus=False)
        self.installed = "example 1:3.0-1\n"
        self.assertEqual(cleanup.prune_package_cache(dry_run=False), 1)
        self.assertFalse(obsolete.exists())
        self.assertTrue(all(path.exists() for path in (newest, newer, installed, malformed)))
        self.assertNotIn(malformed.name.encode(), self.capture.call_args_list[0].kwargs["input_data"])

    def test_arch_package_validation_rejects_options_paths_and_expressions(self):
        for value in ("--clean", ".hidden", "repo/pkg", "pkg>=1", "pkg\n", " pkg", "", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_arch_package_name(value)
        for value in ("lm_sensors", "example@stable", "libstdc++", "_example"):
            self.assertEqual(validate_arch_package_name(value), value)

    def test_lock_and_inventory_errors_preserve_everything(self):
        old = self.archive("example-1.0-1-x86_64.pkg.tar.zst")
        self.lock.touch()
        self.assertEqual(cleanup.prune_package_cache(dry_run=False), 0)
        self.run.assert_not_called()
        self.lock.unlink()
        self.error = "find: permission denied"
        with self.assertRaisesRegex(RuntimeError, "inventory failed"):
            cleanup.prune_package_cache(dry_run=False)
        self.assertTrue(old.exists())

    def test_pacman_sync_db_signature_stderr_does_not_block_cache_pruning(self):
        old = self.archive("example-1.0-1-x86_64.pkg.tar.zst", age=15)
        sync_stderr = 'error: cachyos-extra-v3: signature from "CachyOS <admin@cachyos.org>" is invalid\n'

        def command_with_sync_stderr(argv, **kwargs):
            if argv[0] == "/usr/bin/pacman":
                return subprocess.CompletedProcess(argv, 0, self.installed, sync_stderr)
            return self.command(argv, **kwargs)

        self.capture.side_effect = command_with_sync_stderr
        self.assertEqual(cleanup.prune_package_cache(dry_run=False), 1)
        self.assertFalse(old.exists())

    def test_rechecks_files_and_retains_signature_if_archive_changed(self):
        old = self.archive("example-1.0-1-x86_64.pkg.tar.zst")
        signature = self.archive(old.name + ".sig")

        checks = 0

        def touch_before_removal():
            nonlocal checks
            checks += 1
            if checks == 2:
                os.utime(old, None)
            return True

        self.available.side_effect = touch_before_removal
        self.assertEqual(cleanup.prune_package_cache(dry_run=False), 0)
        self.assertTrue(old.exists())
        self.assertTrue(signature.exists())

    def test_sorter_cannot_add_an_uninventoried_path(self):
        old = self.archive("example-1.0-1-x86_64.pkg.tar.zst")
        self.sorted_names = [path.name for path in self.cache.iterdir()]
        self.sorted_names[-1] = "download-private/example-0.1-1-x86_64.pkg.tar.zst"
        with self.assertRaisesRegex(RuntimeError, "Unrecognized pacsort inventory"):
            cleanup.prune_package_cache(dry_run=False)
        self.assertTrue(old.exists())

    def test_symlink_archive_and_unfamiliar_output_are_not_deleted(self):
        target = self.home / "personal"
        target.write_text("keep")
        link = self.cache / "example-1.0-1-x86_64.pkg.tar.zst"
        link.symlink_to(target)
        self.assertEqual(cleanup.prune_package_cache(dry_run=False), 0)
        self.archive("example-0.9-1-x86_64.pkg.tar.zst")
        self.capture.side_effect = None
        self.capture.return_value = subprocess.CompletedProcess([], 0, "unknown format", "")
        with self.assertRaisesRegex(RuntimeError, "Unrecognized"):
            cleanup.prune_package_cache(dry_run=False)
        self.assertEqual(target.read_text(), "keep")

    def test_setup_dry_run_does_not_inventory_or_elevate(self):
        cleanup.cleanup_cachyos_packages(SimpleNamespace(dry_run=True))
        self.run.assert_not_called()
        self.capture.assert_not_called()
        self.available.assert_not_called()

    def test_bounded_inventory_failure_preserves_archives_and_never_elevates(self):
        old = self.archive("example-1.0-1-x86_64.pkg.tar.zst")
        for error in (CommandOutputLimitError("limit"), subprocess.TimeoutExpired("inventory", 30)):
            with self.subTest(error=type(error).__name__):
                self.capture.side_effect = error
                with self.assertRaisesRegex(RuntimeError, "no archives were removed"):
                    cleanup.prune_package_cache(dry_run=False)
                self.assertTrue(old.exists())
        self.run.assert_not_called()

    def test_apply_wrapper_uses_sudo_only_when_preview_finds_candidates(self):
        with patch.object(cleanup, "prune_package_cache", return_value=0):
            cleanup.cleanup_cachyos_packages(SimpleNamespace(dry_run=False))
        self.run.assert_not_called()
        with patch.object(cleanup, "prune_package_cache", return_value=1), \
                patch.object(cleanup.os, "geteuid", return_value=1000):
            cleanup.cleanup_cachyos_packages(SimpleNamespace(dry_run=False))
        argv = self.run.call_args.args[0]
        self.assertEqual(argv[:4], ["sudo", "/usr/bin/python3", "-I", "-B"])
        self.assertEqual(argv[-1], "--apply")
        self.assertTrue(self.run.call_args.kwargs["interactive"])

    def test_cache_directory_redirects_and_unsafe_permissions_are_refused(self):
        with patch.object(Path, "is_symlink", return_value=False), \
                patch.object(Path, "stat", return_value=SimpleNamespace(st_mode=stat.S_IFDIR | 0o777, st_uid=0)), \
                self.assertRaisesRegex(RuntimeError, "root-owned"):
            _real_cache_available()
        with patch.object(Path, "is_symlink", return_value=True), \
                self.assertRaisesRegex(RuntimeError, "symlinked"):
            _real_cache_available()


class PendingPackageConfigTests(unittest.TestCase):
    @patch.object(cleanup, "is_dry_run", return_value=False)
    @patch.object(cleanup, "run_captured")
    @patch("builtins.print")
    def test_package_config_review_is_read_only_and_advisory(self, output, capture, dry_run):
        paths = "/etc/example.conf.pacnew\n/etc/previous.conf.pacsave\n"
        capture.side_effect = [subprocess.CompletedProcess([], 0, paths, ""),
                               subprocess.CompletedProcess([], 0, "", ""),
                               subprocess.TimeoutExpired("pacdiff", 30), FileNotFoundError()]
        config = SimpleNamespace(dry_run=False)
        cleanup.report_pending_package_configs(config)
        self.assertEqual(capture.call_args.args[0],
                         ["/usr/bin/pacdiff", "--output", "--pacmandb", "--nocolor"])
        self.assertIn("2 package configuration files need review", output.call_args_list[0].args[0])
        self.assertIn("/etc/example.conf.pacnew", output.call_args_list[1].args[0])
        output.reset_mock()
        cleanup.report_pending_package_configs(config)
        output.assert_not_called()
        cleanup.report_pending_package_configs(config)
        self.assertIn("Could not check pending package configuration", output.call_args.args[0])
        cleanup.report_pending_package_configs(config)
        self.assertIn("Install pacman-contrib", output.call_args.args[0])
        cleanup.report_pending_package_configs(SimpleNamespace(dry_run=True))
        self.assertEqual(capture.call_count, 4)

    @patch.object(cleanup, "is_dry_run", return_value=False)
    @patch.object(cleanup, "run_captured")
    @patch("builtins.print")
    def test_regenerated_mirror_lists_are_separate_from_files_needing_review(self, output, capture, dry_run):
        mirrors = "/etc/pacman.d/mirrorlist.pacnew\n/etc/pacman.d/cachyos-v4-mirrorlist.pacnew\n"
        capture.side_effect = [subprocess.CompletedProcess([], 0, mirrors, ""),
                               subprocess.CompletedProcess([], 0, mirrors + "/etc/pacman.conf.pacnew\n"
                                                           "/etc/pacman.d/mirrorlist.pacsave\n", "")]
        cleanup.report_pending_package_configs(SimpleNamespace(dry_run=False))
        self.assertEqual(output.call_count, 1)
        self.assertIn("2 packaged copies", output.call_args.args[0])
        self.assertNotIn("WARNING", output.call_args.args[0])
        output.reset_mock()
        cleanup.report_pending_package_configs(SimpleNamespace(dry_run=False))
        text = "\n".join(call.args[0] for call in output.call_args_list)
        self.assertIn("2 package configuration files need review", text)
        self.assertIn("/etc/pacman.d/mirrorlist.pacsave", text)
        self.assertIn("do not overwrite yours", text)


class WeeklyCleanupInstallerTests(unittest.TestCase):
    """The root-owned copy must contain everything that its entry points import."""

    def setUp(self):
        source = Path(cleanup.__file__).resolve().parent.parent
        self.stage = Path(self.enterContext(tempfile.TemporaryDirectory()))
        installer = (source / "scripts/cachyos-cleanup/install.sh").read_text()
        copies = [line for line in installer.splitlines() if line.startswith("install -Dm644 ")]
        self.assertTrue(copies)
        subprocess.run(["bash", "-euo", "pipefail", "-c", 'stage=$1\n' + "\n".join(copies), "installer", self.stage],
                       cwd=source, check=True, timeout=60)
        self.entries = [self.stage / "common/cachyos_cleanup.py",
                        *sorted((self.stage / "common/service_tools").glob("*.py"))]
        self.assertEqual(len(self.entries), 4)

    def test_entry_points_start_from_the_installed_copy(self):
        for entry in self.entries:
            with self.subTest(entry=entry.name):
                result = subprocess.run([sys.executable, "-I", "-B", entry, "--help"], cwd="/",
                                        capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_on_demand_imports_are_installed_too(self):
        def installed(module):
            base = self.stage / module.replace(".", "/")
            return next((path for path in (base.with_suffix(".py"), base / "__init__.py") if path.is_file()), None)

        pending, loaded, missing = list(self.entries), set(), []
        while pending:
            path = pending.pop()
            if path in loaded:
                continue
            loaded.add(path)
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.ImportFrom) or not node.module:
                    continue
                if node.module.split(".")[0] not in {"common", "lib", "plugins"}:
                    continue
                target = installed(node.module)
                if target is None:
                    missing.append(f"{path.relative_to(self.stage)}:{node.lineno} {node.module}")
                elif node in tree.body:
                    pending.append(target)
        self.assertEqual(missing, [])


class T3CacheTests(unittest.TestCase):
    def test_managed_web_logs_preserve_current_logs_database_and_links(self):
        with tempfile.TemporaryDirectory() as home:
            base = Path(home) / ".local/share/basaltwater/cachyos-t3/data"
            logs = base / "userdata/logs"
            logs.mkdir(parents=True)
            old = logs / "provider.log.1"
            old.write_text("old")
            os.utime(old, (1, 1))
            current = logs / "provider.log"
            current.write_text("current")
            database = base / "userdata/state.sqlite"
            database.write_text("history")
            link = logs / "provider.log.2"
            link.symlink_to(database)
            result = cleanup_t3_rotated_logs(home, os.getuid(), dry_run=False,
                                            max_bytes=1024, max_age_days=14, base_dir=str(base))
            self.assertFalse(result.errors)
            self.assertEqual(result.removed, (str(old),))
            self.assertEqual(current.read_text(), "current")
            self.assertEqual(database.read_text(), "history")
            self.assertTrue(link.is_symlink())

    def test_user_cache_step_targets_isolated_web_log_directory(self):
        with tempfile.TemporaryDirectory() as home, \
                patch.object(cachyos_steps, "_home", return_value=Path(home)), \
                patch("common.setup_maintenance.run_user_cache_maintenance", return_value=True), \
                patch("lib.agent.storage.cleanup_t3_rotated_logs", return_value=SimpleNamespace(errors=(), removed=())) as cleanup_logs:
            cachyos_steps.reconcile_cachyos_user_cache(SimpleNamespace(dry_run=False))
        self.assertEqual(cleanup_logs.call_args.kwargs["base_dir"], str(Path(home) / ".local/share/basaltwater/cachyos-t3/data"))


_real_cache_available = cleanup._cache_available


if __name__ == "__main__":
    unittest.main()
