"""Directory lifespans: saved rules, decisions and guarded removal."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from common.service_tools import user_cache_maintenance as maintenance
from lib import agent_lifespans as lifespans
from lib.agent_storage_inventory import add_storage_parser, run_storage_command


DAY = 86400


class LifespanTests(unittest.TestCase):
    def setUp(self):
        self.home = os.path.realpath(self.enterContext(tempfile.TemporaryDirectory()))
        self.mounts = {"/": "ext4"}
        self.enterContext(patch.object(lifespans, "_mounts", return_value=self.mounts))

    def directory(self, relative: str = "repos/trial") -> str:
        path = Path(self.home, relative)
        path.mkdir(parents=True)
        (path / "output").write_text("saved")
        return str(path)

    def command(self, *argv, status=0):
        parser = argparse.ArgumentParser()
        add_storage_parser(parser.add_subparsers(required=True))
        args = parser.parse_args(["storage", "lifespan", *argv])
        with patch("pwd.getpwuid", return_value=Mock(pw_dir=self.home)), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(run_storage_command(args), status, output.getvalue())
        return json.loads(output.getvalue())

    def clean(self, *, later: float = 0, apply: bool = True, busy=lambda path: False):
        with patch.object(lifespans.time, "time", return_value=time.time() + later * DAY):
            return lifespans.clean_lifespans(self.home, apply=apply, busy=busy)["items"]

    def only(self, **options) -> dict:
        item, = self.clean(**options)
        return item

    def git(self, folder: str, *arguments: str) -> None:
        subprocess.run(["git", "-c", "user.name=Tester", "-c", "user.email=tester@example.test",
                        "-c", "init.defaultBranch=main", "-c", "commit.gpgSign=false", "-C", folder, *arguments],
                       check=True, capture_output=True)

    def repository(self) -> str:
        """Clone with one commit that its remote already has."""
        upstream = self.directory("upstream")
        self.git(upstream, "init")
        self.git(upstream, "add", ".")
        self.git(upstream, "commit", "-m", "First")
        clone = os.path.join(self.home, "repos", "clone")
        os.makedirs(os.path.dirname(clone), exist_ok=True)
        self.git(self.home, "clone", upstream, clone)
        return clone

    def test_days_wait_for_the_last_change_and_removal_forgets_the_rule(self):
        path = self.directory()
        kept = self.directory("repos/other")
        item = self.command("set", path, "--days", "5", "--note", "Upgrade trial")
        self.assertEqual((item["status"], item["note"]), ("waiting", "Upgrade trial"))
        self.assertEqual(self.clean(later=4), [])
        os.utime(os.path.join(path, "output"), (time.time() + 3 * DAY,) * 2)
        blocked = self.only(later=6)
        self.assertEqual((blocked["status"], blocked["reason"]), ("blocked", "Files changed within the last 5 days"))
        self.assertEqual(self.only(later=9, apply=False)["status"], "preview")
        self.assertTrue(os.path.exists(path))
        self.assertEqual(self.only(later=9)["status"], "removed")
        self.assertFalse(os.path.exists(path))
        self.assertTrue(os.path.exists(kept))
        self.assertEqual(self.command("list")["items"], [])

    def test_until_keeps_through_the_named_day(self):
        path = self.directory()
        today = lifespans.datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
        until = (today + lifespans.timedelta(days=3)).date().isoformat()
        eligible = self.command("set", path, "--until", until)["eligible_after"]
        self.assertEqual(lifespans.datetime.fromtimestamp(eligible).isoformat(),
                         (today + lifespans.timedelta(days=4)).date().isoformat() + "T00:00:00")

    def test_written_condition_needs_a_decision_and_a_day_to_reconsider(self):
        path = self.directory()
        self.command("set", path, "--when", "Search has finished its beta phase")
        self.assertEqual(self.command("list")["items"][0]["status"], "review")
        self.assertEqual(self.clean(later=3000), [])
        decided = self.command("met", path, "--evidence", "Release 2.1 notes")
        self.assertEqual((decided["status"], decided["evidence"]), ("waiting", "Release 2.1 notes"))
        self.assertEqual(self.clean(), [])
        self.assertTrue(self.command("clear", path)["cleared"])
        self.assertEqual(self.clean(later=3), [])
        self.assertTrue(os.path.exists(path))
        self.command("set", path, "--when", "Search has finished its beta phase")
        self.command("met", path, "--evidence", "Release 2.1 notes")
        self.assertEqual(self.only(later=2)["status"], "removed")

    def test_a_dated_rule_has_no_condition_to_meet(self):
        path = self.directory()
        self.command("set", path, "--days", "5")
        self.assertEqual(self.command("met", path, "--evidence", "Done", status=2)["effect"], "none")

    def test_setting_again_replaces_the_rule(self):
        path = self.directory()
        self.command("set", path, "--days", "1")
        self.command("set", path, "--when", "Review is over")
        item, = self.command("list")["items"]
        self.assertEqual((item["when"], item["status"]), ("Review is over", "review"))
        self.assertEqual(self.clean(later=9), [])

    def test_unsafe_targets_and_rules_are_refused_without_saving(self):
        for relative in (".ssh/keys", ".config/example", ".codex/sessions/2030", ".t3/userdata/logs", ".t3/worktrees/example",
                         ".claude/projects", ".local/state/basaltwater/project-memory/example", "repos/example/.git",
                         ".cache/basaltwater-artifacts/" + "a" * 32, ".hidden"):
            self.directory(relative)
            with self.subTest(relative):
                self.command("set", os.path.join(self.home, relative), "--days", "5", status=2)
        for path in (self.home, os.path.dirname(self.home), "repos/example", self.home + "/repos", self.home + "/.local/share",
                     self.home + "/repos/../repos/example"):
            with self.subTest(path):
                self.command("set", path, "--days", "5", status=2)
        path = self.directory()
        os.symlink(path, self.home + "/repos/link")
        for arguments in ((self.home + "/repos/link", "--days", "5"), (path, "--days", "0"), (path, "--until", "2001-01-01"),
                          (path, "--until", "soon"), (path, "--when", " "), (path + "/output", "--days", "5")):
            with self.subTest(arguments):
                self.command("set", *arguments, status=2)
        self.assertEqual(self.command("list")["items"], [])

    def test_t3_projects_and_worktrees_are_ordinary_directories(self):
        for relative in (".t3/projects/example", ".t3/worktrees/example/t3-1", ".local/state/basaltwater/example-review"):
            self.command("set", self.directory(relative), "--days", "5")
        self.assertEqual(len(self.command("list")["items"]), 3)

    def test_overlapping_directories_are_refused(self):
        inner = self.directory("repos/trial/build")
        self.command("set", inner, "--when", "Release is out")
        self.assertIn("overlaps", self.command("set", os.path.dirname(inner), "--days", "1", status=2)["error"])

    def test_recreated_or_copied_directory_does_not_inherit_the_rule(self):
        path = self.directory()
        self.command("set", path, "--days", "1")
        os.rename(path, path + "-moved")
        self.assertEqual(self.command("list")["items"][0]["status"], "missing")
        self.directory()
        os.setxattr(path, lifespans._MARKER, os.getxattr(path + "-moved", lifespans._MARKER))
        self.assertEqual(self.command("list")["items"][0]["status"], "replaced")
        self.assertEqual(self.clean(later=9), [])
        self.assertTrue(os.path.exists(path))

    def test_activity_mounts_and_read_only_folders_block_removal(self):
        path = self.directory()
        nested = os.path.join(path, "nested")
        os.mkdir(nested)
        self.command("set", path, "--days", "1")
        self.assertEqual(self.only(later=3, busy=lambda path: True)["reason"], "In use by a running process")
        self.mounts[nested] = "ext4"
        self.assertEqual(self.only(later=3)["reason"], "Contains a mounted filesystem")
        del self.mounts[nested]
        os.chmod(nested, 0o500)
        self.assertEqual(self.only(later=3)["reason"], "Contains read-only directories")
        os.chmod(nested, 0o700)
        self.assertEqual(self.only(later=3)["status"], "removed")

    def test_change_during_removal_is_kept_for_recovery(self):
        path = self.directory()
        self.command("set", path, "--days", "1")

        def busy(candidate):
            changed = os.path.join(candidate, "output")
            os.utime(changed, (time.time() + 3 * DAY,) * 2)
            return False

        item = self.only(later=3, busy=busy)
        self.assertEqual(item["status"], "failed")
        self.assertEqual(Path(item["recovery_path"], "output").read_text(), "saved")

    def test_git_work_that_exists_nowhere_else_blocks_removal(self):
        clone = self.repository()
        self.command("set", clone, "--days", "1")
        output = Path(clone, "output")
        output.write_text("changed")
        self.assertEqual(self.only(later=3)["reason"], "Uncommitted changes")
        self.git(clone, "stash")
        self.assertEqual(self.only(later=3)["reason"], "Stashed changes")
        self.git(clone, "stash", "drop")
        self.git(clone, "commit", "--allow-empty", "-m", "Local")
        self.assertEqual(self.only(later=3)["reason"], "Commits that are on no remote")
        self.git(clone, "reset", "--hard", "origin/HEAD")
        self.git(clone, "worktree", "add", "-b", "side", os.path.join(self.home, "side"))
        self.assertEqual(self.only(later=3)["reason"], "Another worktree uses the Git repository")
        self.git(clone, "worktree", "remove", os.path.join(self.home, "side"))
        self.assertEqual(self.only(later=3)["status"], "removed")

    def test_repository_deeper_inside_is_checked_too(self):
        path = self.directory()
        self.git(self.repository(), "worktree", "list")
        os.rename(os.path.join(self.home, "repos/clone"), os.path.join(path, "copy"))
        Path(path, "copy", "new").touch()
        self.command("set", path, "--days", "1")
        self.assertEqual(self.only(later=3)["reason"], "Uncommitted changes in copy")

    def test_worktree_goes_through_git_and_its_branch_stays(self):
        clone = self.repository()
        worktree = os.path.join(self.home, ".t3/worktrees/clone/t3-1")
        self.git(clone, "worktree", "add", "-b", "feature", worktree)
        self.git(worktree, "commit", "--allow-empty", "-m", "Feature")
        self.command("set", worktree, "--days", "1")
        self.git(worktree, "checkout", "--detach")
        self.git(worktree, "commit", "--allow-empty", "-m", "Loose")
        self.assertEqual(self.only(later=3)["reason"], "Commits that are on no branch")
        self.git(worktree, "checkout", "feature")
        self.git(clone, "worktree", "lock", worktree)
        self.assertEqual(self.only(later=3)["reason"], "Locked Git worktree")
        self.git(clone, "worktree", "unlock", worktree)
        self.assertEqual(self.only(later=3)["status"], "removed")
        listed = subprocess.run(["git", "-C", clone, "worktree", "list"], check=True, capture_output=True, text=True).stdout
        self.assertEqual(len(listed.splitlines()), 1)
        self.git(clone, "rev-parse", "--verify", "feature")

    def test_unreadable_rules_and_concurrent_changes_stop_everything(self):
        path = self.directory()
        self.command("set", path, "--days", "1")
        with lifespans._registry(self.home, write=True):
            self.assertIn("Try again", self.command("clear", path, status=1)["error"])
        saved = Path(self.home, lifespans.STATE, "lifespans.json")
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        saved.write_text('{"version": 1, "entries": [{"path": "/"}]}')
        self.command("clean", "--apply", status=2)
        self.assertTrue(os.path.exists(path))

    def test_listing_and_cleaning_without_rules_create_nothing(self):
        self.assertEqual(self.command("list")["items"], [])
        self.assertEqual(self.command("clean", "--apply")["items"], [])
        self.assertEqual(os.listdir(self.home), [])

    def test_daily_cleanup_removes_and_reports_failures(self):
        path = self.directory()
        self.command("set", path, "--days", "1")
        context = Mock(home=self.home)
        with patch.object(maintenance, "_cache_activity", return_value="incomplete"), \
                patch.object(lifespans.time, "time", return_value=time.time() + 3 * DAY):
            self.assertEqual(maintenance.cleanup_lifespans(context, dry_run=True), [])
            self.assertTrue(os.path.exists(path))
            with patch.object(lifespans, "_remove", side_effect=OSError("Disk error")):
                self.assertEqual(maintenance.cleanup_lifespans(context, dry_run=False), [f"{path}: Disk error"])
            self.assertEqual(maintenance.cleanup_lifespans(context, dry_run=False), [])
        self.assertFalse(os.path.exists(path))


if __name__ == "__main__":
    unittest.main()
