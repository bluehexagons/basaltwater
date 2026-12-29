"""Tests for dated backup restore points."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import errno
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from sync.service_tools import restore_points as points
from sync.service_tools import sync_rsync


def _name(day: int) -> str:
    return (datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(days=day)).strftime("%Y-%m-%dT%H%M%SZ")


class RestorePointFixture(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.source = Path(temporary.name) / "source tree"
        self.destination = Path(temporary.name) / "backups/project"
        (self.source / "docs").mkdir(parents=True)
        (self.source / "docs/guide").write_text("guide")
        (self.source / "notes").write_text("first")

    def copy(self, target: str, links: list[str]) -> int:
        """Stand in for rsync: link unchanged files and copy the others."""
        for path in sorted(self.source.rglob("*")):
            relative, copied = path.relative_to(self.source), Path(target) / path.relative_to(self.source)
            if path.is_dir():
                copied.mkdir(parents=True, exist_ok=True)
                continue
            copied.parent.mkdir(parents=True, exist_ok=True)
            for link in links:
                candidate = Path(link) / relative
                if candidate.is_file() and candidate.read_bytes() == path.read_bytes():
                    os.link(candidate, copied)
                    break
            else:
                shutil.copy2(path, copied)
        return 0

    def add(self, day: int, keep: int = 3, copy=None, **options) -> str:
        now = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(days=day)
        return points.create_restore_point(str(self.destination), keep, copy or self.copy, now=now, **options)

    def point(self, day: int) -> Path:
        return self.destination / _name(day)

    def names(self) -> list[str]:
        return points.restore_points(str(self.destination))


class RestorePointTests(RestorePointFixture):
    def test_unchanged_files_share_storage_and_earlier_versions_remain(self) -> None:
        self.assertEqual(self.add(0), "")
        (self.source / "notes").write_text("second")
        self.add(1)

        self.assertTrue((self.point(0) / "docs/guide").samefile(self.point(1) / "docs/guide"))
        self.assertEqual((self.point(0) / "notes").read_text(), "first")
        self.assertEqual((self.point(1) / "notes").read_text(), "second")

    def test_only_root_can_open_the_destination(self) -> None:
        self.add(0)
        self.assertEqual(self.destination.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.destination.parent.stat().st_mode & 0o005, 0o005)
        # Earlier versions let the source's group in, which could then delete the copies.
        self.destination.chmod(0o750)
        with patch.object(points.os, "chown", side_effect=PermissionError) as chown:
            self.add(1)
        chown.assert_called_once_with(str(self.destination), os.geteuid(), os.getegid())
        self.assertEqual(self.destination.stat().st_mode & 0o777, 0o700)

        self.destination = self.destination.with_name("prepared")
        self.destination.mkdir(mode=0o755)
        self.add(0)
        self.assertEqual(self.destination.stat().st_mode & 0o777, 0o700)

    def test_keeps_only_the_newest_restore_points(self) -> None:
        for day in range(5):
            self.add(day, keep=2)
        self.assertEqual(self.names(), [_name(3), _name(4)])
        self.assertEqual({entry.name for entry in self.destination.iterdir()},
                         {points.MARKER, _name(3), _name(4)})

    def test_a_lower_count_frees_space_before_copying(self) -> None:
        for day in range(4):
            self.add(day, keep=4)
        seen = []
        def copy(target: str, links: list[str]) -> int:
            seen.append(self.names())
            return self.copy(target, links)
        self.add(4, keep=2, copy=copy)
        self.assertEqual(seen, [[_name(2), _name(3)]])
        self.assertEqual(self.names(), [_name(3), _name(4)])

    def test_failed_copy_keeps_every_restore_point_and_its_own_files(self) -> None:
        self.add(0, keep=1)
        (self.source / "large").write_text("large")
        def interrupted(target: str, links: list[str]) -> int:
            self.copy(target, links)
            return 23
        with self.assertRaisesRegex(points.CopyFailed, "exit code 23"):
            self.add(1, keep=1, copy=interrupted)
        self.assertEqual(self.names(), [_name(0)])
        attempt = self.destination / (points.INCOMPLETE + _name(1))
        copied = (attempt / "large").stat().st_ino

        self.add(2, keep=1)
        self.assertEqual((self.point(2) / "large").stat().st_ino, copied)
        self.assertFalse(attempt.exists())
        self.assertEqual(self.names(), [_name(2)])

    def test_only_recent_failed_attempts_are_retained(self) -> None:
        for day in range(5):
            with self.assertRaises(points.CopyFailed):
                self.add(day, copy=lambda target, links: os.mkdir(target) or 11)
        left = [entry.name for entry in self.destination.iterdir() if entry.name.startswith(points.INCOMPLETE)]
        self.assertEqual(sorted(left), [points.INCOMPLETE + _name(day) for day in (2, 3, 4)])

    def test_files_that_disappear_during_the_copy_do_not_fail_it(self) -> None:
        self.add(0, copy=lambda target, links: self.copy(target, links) or 24)
        self.assertEqual(self.names(), [_name(0)])

    def test_skipped_paths_keep_their_previous_copy(self) -> None:
        self.add(0)
        shutil.rmtree(self.source / "docs")
        self.add(1, skipped=("docs/guide", "never/backed-up"))
        self.assertTrue((self.point(1) / "docs/guide").samefile(self.point(0) / "docs/guide"))
        self.assertFalse((self.point(1) / "never").exists())

    def test_nothing_expires_while_the_source_is_in_doubt(self) -> None:
        for day in range(4):
            self.add(day, keep=1, expire=False)
        self.assertEqual(len(self.names()), 4)

    def test_a_restore_point_dated_in_the_future_does_not_displace_the_new_one(self) -> None:
        self.add(400)
        links = []
        self.add(1, keep=1, copy=lambda target, given: links.extend(given) or self.copy(target, given))
        self.assertEqual(self.names(), [_name(1)])
        self.assertEqual(links, [str(self.point(400))])

    def test_interrupted_deletion_never_leaves_a_partial_restore_point(self) -> None:
        self.add(0)
        self.add(1)
        execute = subprocess.run
        def stop(command, **kwargs):
            if command[0].endswith("/rm") and points.EXPIRED in command[-1]:
                raise KeyboardInterrupt
            return execute(command, **kwargs)
        with patch.object(points.subprocess, "run", side_effect=stop), self.assertRaises(KeyboardInterrupt):
            self.add(2, keep=1)
        self.assertEqual(self.names(), [_name(1)])
        self.add(3, keep=1)
        self.assertEqual({entry.name for entry in self.destination.iterdir()}, {points.MARKER, _name(3)})

    def test_reports_directories_that_cannot_be_deleted(self) -> None:
        self.add(0)
        execute = subprocess.run
        def refuse(command, **kwargs):
            if command[0].endswith("/rm"):
                return subprocess.CompletedProcess(command, 1)
            return execute(command, **kwargs)
        with patch.object(points.subprocess, "run", side_effect=refuse):
            warning = self.add(1, keep=1)
        self.assertIn("Could not delete 1 old backup directory", warning)
        self.assertEqual(self.names(), [_name(1)])

    def test_refuses_directories_with_other_files_but_accepts_an_empty_disk(self) -> None:
        self.destination.mkdir(parents=True)
        (self.destination / "lost+found").mkdir()
        (self.destination / ".basaltwater-storage.json").write_text("{}")
        self.add(0)
        other = self.destination.parent / "mirror"
        other.mkdir()
        (other / "file").write_text("data")
        with self.assertRaisesRegex(ValueError, "already holds other files"):
            points.create_restore_point(str(other), 1, self.copy)
        self.assertEqual([entry.name for entry in other.iterdir()], ["file"])
        self.assertEqual(other.stat().st_mode & 0o005, 0o005)

    def test_requires_hard_links_before_claiming_the_directory(self) -> None:
        with patch.object(points.os, "link", side_effect=OSError(errno.EPERM, "Operation not permitted")), \
                self.assertRaisesRegex(ValueError, "need hard links"):
            self.add(0)
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_look_alike_names_and_links_are_not_restore_points(self) -> None:
        self.add(0)
        (self.destination / "2026-01-02T000000Z-old").mkdir()
        (self.destination / _name(5)).symlink_to(self.source)
        self.add(1, keep=1)
        self.assertEqual(self.names(), [_name(1)])
        self.assertTrue((self.destination / _name(5)).is_symlink())
        self.assertTrue((self.source / "notes").exists())

    def test_a_mirror_refuses_restore_points_unless_it_copies_them(self) -> None:
        self.add(0)
        with self.assertRaisesRegex(ValueError, "a mirror would delete"):
            points.refuse_mirror_over_restore_points(str(self.source), str(self.destination))
        points.refuse_mirror_over_restore_points(str(self.destination), str(self.destination))
        points.refuse_mirror_over_restore_points(str(self.destination), str(self.source))


@unittest.skipUnless(shutil.which("rsync"), "rsync is not installed")
class RsyncRestorePointTests(RestorePointFixture):
    def copy_with(self, *, excluded: tuple[str, ...] = (), include_git: bool = False):
        def copy(target: str, links: list[str]) -> int:
            with sync_rsync._rsync_command(str(self.source), target, excluded, False,
                                           include_git=include_git, links=links) as (command, filters):
                return subprocess.run(["rsync", *command[1:]], stdin=filters or subprocess.DEVNULL,
                                      stdout=subprocess.DEVNULL, cwd=self.source, check=False).returncode
        return copy

    def test_changed_attributes_do_not_reach_earlier_restore_points(self) -> None:
        os.chmod(self.source / "notes", 0o644)
        self.add(0, copy=self.copy_with())
        os.chmod(self.source / "notes", 0o600)
        self.add(1, copy=self.copy_with())
        self.assertEqual((self.point(0) / "notes").stat().st_mode & 0o777, 0o644)
        self.assertEqual((self.point(1) / "notes").stat().st_mode & 0o777, 0o600)
        self.assertTrue((self.point(0) / "docs/guide").samefile(self.point(1) / "docs/guide"))

    def test_git_directories_and_excluded_paths(self) -> None:
        (self.source / ".git").mkdir()
        (self.source / ".git/HEAD").write_text("ref: refs/heads/main")
        self.add(0, copy=self.copy_with())
        self.assertFalse((self.point(0) / ".git").exists())
        (self.source / "notes").write_text("damaged")
        self.add(1, copy=self.copy_with(excluded=("notes",), include_git=True), skipped=("notes",))
        self.assertTrue((self.point(1) / ".git/HEAD").exists())
        self.assertEqual((self.point(1) / "notes").read_text(), "first")


if __name__ == "__main__":
    unittest.main()
