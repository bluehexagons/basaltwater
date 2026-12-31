"""Scheduled and manual checks of a project's public services."""

from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from common import live_check_steps as steps
from common.service_tools import live_checks as tool
from lib import live_checks
from lib.arg_parser import add_setup_arguments
from lib.cache import merge_setup_configs
from lib.config import SetupConfig
from lib.live_checks import DETECTION, ScheduledChecks, repository_slug, scheduled_results, skipped_repositories
from lib.manifest_init import add_project_manifest_subparser, run_project_manifest_command

URL = "https://git.example.com/team/game.git"


class ScheduledChecksTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.base), "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com",
        }))
        self.enterContext(patch("lib.node_toolchain.select_node", side_effect=ValueError("Node 99 is not installed")))
        self.remote = self.base / "remote"
        self.remote.mkdir()
        self.git("init", "--quiet", "--initial-branch=main")
        self.result = self.base / "result"
        self.result.write_text("0")
        self.runs = self.base / "runs"
        self.clock, self.online, self.sent, self.delivers = 1_000_000.0, True, [], True
        self.sleeps: list[float] = []
        self.root = self.base / "checks"
        self.write({"site": {"argv": ["./check.sh"], "every": "1h"}, "by-hand": {"argv": ["false"]}})
        self.checks = ScheduledChecks(self.root, self.notify, sleep=self.sleeps.append, now=lambda: self.clock,
                                      runner=self.run_git, online=lambda _url: self.online)

    def git(self, *command: str) -> None:
        subprocess.run(["git", *command], cwd=self.remote, check=True, capture_output=True)

    def write(self, checks: dict | None) -> None:
        manifest = {"version": 1, "components": []}
        manifest.update({"live_checks": checks} if checks is not None else {"ci": {"test": [{"argv": ["true"]}]}})
        (self.remote / "basaltwater.json").write_text(json.dumps(manifest))
        script = self.remote / "check.sh"
        script.write_text(f"""#!/bin/sh
echo run >> {self.runs}
code=$(cat {self.result})
[ "$code" = 0 ] || {{ echo "token=hidden-value lobby refused"; touch "$BASALTWATER_EVIDENCE_DIR/shot"; }}
exit "$code"
""")
        script.chmod(0o755)
        self.commit()

    def commit(self) -> None:
        self.git("add", "-A")
        self.git("commit", "--quiet", "--allow-empty", "-m", "Change")

    def run_git(self, command, **kwargs):
        return subprocess.run([str(self.remote) if item == URL else item for item in command], **kwargs)

    def notify(self, **fields) -> bool:
        self.sent.append(fields)
        return self.delivers

    def tick(self, seconds: float = 0, urls: list[str] | None = None) -> list[str]:
        self.clock += seconds
        return self.checks.run([URL] if urls is None else urls)

    def count(self) -> int:
        return len(self.runs.read_text().splitlines()) if self.runs.exists() else 0

    def test_runs_only_due_checks_from_the_pushed_default_branch(self) -> None:
        self.assertEqual(self.tick(), ["game: site passed"])
        self.assertEqual(self.tick(15 * 60), [])
        self.assertEqual(self.tick(44 * 60), ["game: site passed"])  # One minute early because of timer jitter.
        self.assertEqual((self.count(), self.sent, self.sleeps), (2, [], []))
        self.write({"other": {"argv": ["true"], "every": "15m"}})
        self.assertEqual(self.tick(15 * 60), ["game: other passed"])
        self.assertEqual([item["check"] for item in scheduled_results(self.root)], ["other"])

    def test_confirms_reports_once_reminds_and_recovers(self) -> None:
        self.result.write_text("7")
        self.assertEqual(self.tick(), ["game: site failed: Exited with status 7: token=[redacted] lobby refused"])
        self.assertEqual((self.count(), self.sleeps), (2, [live_checks.CONFIRM_SECONDS]))
        self.tick(3600)
        self.assertEqual([(item["subject"], item["failing"]) for item in self.sent], [("game live check site failed", True)])
        self.tick(24 * 3600)
        self.assertEqual(len(self.sent), 2)
        result, = scheduled_results(self.root)
        self.assertEqual((result["status"], result["since"]), ("failed", 1_000_000.0))
        self.assertTrue((Path(result["evidence"]) / "shot").exists())
        self.assertNotIn("hidden-value", Path(result["log"]).read_text())
        self.result.write_text("0")
        self.tick(3600)
        self.tick(3600)
        self.assertEqual([item["failing"] for item in self.sent], [True, True, False])
        self.assertEqual({item["dedup_key"] for item in self.sent}, {"live-check:git.example.com-team-game:site"})
        self.assertFalse(Path(result["evidence"]).exists())

    def test_brief_interruption_is_not_reported(self) -> None:
        self.result.write_text("1")
        self.checks.sleep = lambda _seconds: self.result.write_text("0")
        self.assertEqual(self.tick(), ["game: site passed"])
        self.assertEqual(self.sent, [])

    def test_undelivered_report_is_sent_again(self) -> None:
        self.result.write_text("1")
        self.delivers = False
        self.tick()
        self.delivers = True
        self.tick(3600)
        self.tick(3600)
        self.assertEqual(len(self.sent), 2)

    def test_offline_machine_does_not_blame_the_service(self) -> None:
        self.tick()
        self.result.write_text("1")
        moved = self.remote.rename(self.base / "gone")
        self.online = False
        lines = self.tick(3600)
        self.assertIn("could not update its copy", lines[0])
        self.assertEqual(lines[1:], ["game: site unknown: This machine appears to be offline"])
        self.assertEqual(self.sent, [])
        # The unanswered check stays due, and a reachable host makes it a real failure.
        self.online = True
        self.tick(15 * 60)
        self.assertEqual([item["subject"] for item in self.sent], ["game live check site failed"])
        self.tick(24 * 3600)
        self.assertIn("game live checks failed", [item["subject"] for item in self.sent])
        moved.rename(self.remote)
        self.tick(15 * 60)
        self.assertEqual(self.sent[-1]["subject"], "game live checks recovered")

    def test_repository_that_cannot_be_cloned_is_reported_at_once(self) -> None:
        shutil.rmtree(self.remote)
        self.tick()
        self.assertEqual([item["subject"] for item in self.sent], ["game live checks failed"])

    def test_invalid_or_missing_checks_are_reported_and_keep_earlier_results(self) -> None:
        self.result.write_text("1")
        self.tick()
        (self.remote / "basaltwater.json").write_text("{")
        self.commit()
        self.tick(60)
        self.assertIn("not valid", self.sent[-1]["message"])
        self.assertEqual({item["check"] for item in scheduled_results(self.root)}, {None, "site"})
        self.write(None)
        self.tick(60)
        # A removed check resolves its own report.
        self.assertIn(("game live check site recovered", False), [(item["subject"], item["failing"]) for item in self.sent])

    def test_dropped_repository_resolves_its_report_and_removes_its_copy(self) -> None:
        self.result.write_text("1")
        self.tick()
        unrelated = self.root / "notes"
        unrelated.mkdir()
        self.assertEqual(self.tick(60, urls=[]), [f"{URL}: no longer checked"])
        self.assertFalse((self.root / repository_slug(URL)).exists())
        self.assertTrue(unrelated.exists())
        self.assertFalse(self.sent[-1]["failing"])

    def checkout(self, name: str, origin: str, *, declares: bool = True) -> Path:
        """Clone the remote, then point origin at the address a real clone would have."""
        path = self.base / "repos" / name
        subprocess.run(["git", "clone", "--quiet", str(self.remote), str(path)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(path), "remote", "set-url", "origin", origin], check=True)
        if not declares:
            subprocess.run(["git", "-C", str(path), "update-ref", "-d", "refs/remotes/origin/main"], check=True)
        return path

    def test_auto_follows_own_checkouts_and_skips_other_owners(self) -> None:
        own, login = "https://github.com/example/game.git", ["Example"]

        def runner(command, **kwargs):
            if command[0] == "gh":
                return subprocess.CompletedProcess(command, 0 if login else 1, "".join(login), "")
            return subprocess.run([str(self.remote) if item in (own, URL) else item for item in command], **kwargs)

        self.checks.runner = runner
        workspace = self.base / "repos"
        first = self.checkout("game", "https://hidden:secret@github.com/example/game")
        self.checkout("game-copy", "git@github.com:Example/game.git")
        self.checkout("library", "https://github.com/stranger/library.git")
        # Declared only in local files, so nothing was pushed yet.
        self.checkout("draft", "https://github.com/example/draft.git", declares=False)
        (workspace / "notes").mkdir()
        self.assertEqual(self.checks.run([], workspace), ["game: site passed"])
        self.assertEqual(skipped_repositories(self.root), ["https://github.com/stranger/library.git"])
        self.assertEqual([item["repository"] for item in scheduled_results(self.root)], [own])
        self.assertNotIn("secret", "".join(path.read_text() for path in self.root.glob("*/state.json")))

        # A lost login is reported once, and known projects stay watched.
        name = login.pop()
        self.clock += 3600
        lines = self.checks.run([], workspace)
        self.assertIn("No GitHub login", lines[0])
        self.assertEqual(lines[1:], ["game: site passed"])
        self.assertEqual([item["subject"] for item in self.sent], [f"{DETECTION} live checks failed"])
        login.append(name)
        self.checks.run([], workspace)
        self.assertEqual([item["failing"] for item in self.sent], [True, False])

        # A selected URL adds to the detected ones. Dropping auto keeps only it.
        self.clock += 3600
        self.assertEqual(sorted(self.checks.run([URL], workspace)), ["game: site passed"] * 2)
        self.assertIn(f"{own}: no longer checked", self.checks.run([URL]))
        self.assertEqual(skipped_repositories(self.root), [])

        # A project that stops declaring checks, or whose checkouts are gone, is dropped without a report.
        self.checks.run([], workspace)
        self.write(None)
        self.checks.run([], workspace)
        self.assertEqual(scheduled_results(self.root), [])
        shutil.rmtree(first)
        shutil.rmtree(workspace / "game-copy")
        self.assertEqual(self.checks.run([], workspace), [f"{own}: no longer checked"])
        self.assertEqual(len(self.sent), 2)

    def test_missing_tool_names_the_node_problem(self) -> None:
        self.write({"site": {"argv": ["no-such-program"], "every": "1h"}})
        self.assertIn("Node 99 is not installed", self.tick()[0])

    def test_time_limit_and_overlap(self) -> None:
        self.write({"site": {"argv": ["sleep", "30"], "every": "1h", "timeout": 1}})
        self.assertIn("No result within 1 seconds", self.tick()[0])
        with self.checks._ownership(), self.assertRaisesRegex(RuntimeError, "in progress"):
            ScheduledChecks(self.root, self.notify).run([URL])

    def test_tool_waits_after_boot_and_sends_resolved_and_firing_states(self) -> None:
        with patch("sys.argv", ["live_checks.py", URL]), patch.object(tool, "ScheduledChecks") as checks, \
                patch.object(Path, "read_text", return_value="12.0 1.0"):
            self.assertEqual(tool.main(), 0)
        checks.assert_not_called()
        with patch.object(tool, "load_notification_configs_from_state", return_value=[object()]), \
                patch.object(tool, "send_notification_safe", return_value=True) as send:
            for failing, state, status in ((True, "firing", "error"), (False, "resolved", "good")):
                self.assertTrue(tool.notify(subject="s", message="m", failing=failing, dedup_key="k"))
                self.assertEqual((send.call_args.kwargs["state"], send.call_args.kwargs["status"]), (state, status))
        with patch.object(tool, "load_notification_configs_from_state", return_value=[]):
            self.assertFalse(tool.notify(subject="s", message="m", failing=True, dedup_key="k"))


class LiveChecksCommandTests(unittest.TestCase):
    def run_command(self, *arguments: str) -> tuple[int, dict]:
        parser = argparse.ArgumentParser()
        add_project_manifest_subparser(parser.add_subparsers())
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(io.StringIO()):
            code = run_project_manifest_command(parser.parse_args(["manifest", "live-checks", *arguments, "--json"]))
        return code, json.loads(output.getvalue())

    def test_runs_selected_checks_in_the_checkout_and_previews(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            Path(root, "basaltwater.json").write_text(json.dumps({"version": 1, "components": [], "live_checks": {
                "good": {"argv": ["true"], "every": "1d"}, "bad": {"argv": ["false"]}}}))
            code, result = self.run_command(root, "--dry-run")
            self.assertEqual((code, [item["status"] for item in result["live_checks"]]), (0, ["every 1d", "on request"]))
            self.assertEqual(self.run_command(root, "--check", "good")[0], 0)
            code, result = self.run_command(root)
            self.assertEqual((code, result["error"]), (1, "Live checks failed: bad."))
            self.assertEqual(self.run_command(root, "--check", "other")[0], 2)

    def test_scheduled_results_need_no_project(self) -> None:
        with tempfile.TemporaryDirectory() as root, patch("lib.live_checks.default_root", return_value=Path(root, "none")):
            code, result = self.run_command("/does-not-exist", "--scheduled")
            self.assertEqual((code, result["live_checks"]), (0, []))
            self.assertIn("--live-checks", result["guidance"][0])


class LiveChecksSetupTests(unittest.TestCase):
    def config(self, *flags: str, system_type: str = "server_dev") -> SetupConfig:
        parser = argparse.ArgumentParser()
        add_setup_arguments(parser, for_remote=False, include_system_type=True)
        return SetupConfig.from_args(parser.parse_args([system_type, "192.0.2.10", "operator", *flags]), system_type)

    def test_option_reaches_the_target_and_survives_patches(self) -> None:
        other = "https://git.example.com/team/server"
        config = self.config("--live-checks", URL, "--live-checks", other)
        self.assertEqual(config.live_checks, [URL, other])
        for command in (config.to_remote_args(), config.to_setup_command()):
            self.assertEqual(shlex.split(" ".join(command)).count("--live-checks"), 2)
        self.assertEqual(merge_setup_configs(config, self.config()).live_checks, [URL, other])
        cleared = merge_setup_configs(config, self.config("--no-live-checks"))
        self.assertEqual(cleared.live_checks, [])
        for command in (cleared.to_remote_args(), cleared.to_setup_command()):
            self.assertIn("--no-live-checks", command)
        self.assertNotIn("live-checks", " ".join(self.config().to_remote_args()))

    def test_option_without_a_value_detects_projects_and_combines_with_urls(self) -> None:
        self.assertEqual(self.config("--live-checks").live_checks, ["auto"])
        config = self.config("--live-checks", "--live-checks", URL)
        self.assertEqual(config.live_checks, ["auto", URL])
        self.assertIn("--live-checks auto --live-checks", " ".join(config.to_remote_args()))
        with patch("sys.argv", ["live_checks.py", "auto", URL, "--workspace", "/srv/work"]), \
                patch.object(tool, "ScheduledChecks") as checks, \
                patch.object(Path, "read_text", return_value="9000.0 1.0"):
            checks.return_value.run.return_value = []
            self.assertEqual(tool.main(), 0)
            checks.return_value.run.assert_called_once_with([URL], Path("/srv/work"))

    def test_unsafe_or_unsupported_selections_are_refused(self) -> None:
        for flags in (("--live-checks", "git@example.com:team/game"), ("--live-checks", "https://a:b@example.com/x"),
                      ("--live-checks", URL, "--live-checks", "https://other.example.com/fork/game")):
            with self.subTest(flags=flags), self.assertRaisesRegex(ValueError, "--live-checks"):
                self.config(*flags)
        with self.assertRaisesRegex(ValueError, "managed Debian"):
            self.config("--live-checks", URL, system_type="server_proxmox")

    def test_step_installs_updates_and_removes_only_its_timer(self) -> None:
        with patch.object(steps, "configure_maintenance_timer", return_value=True) as timer, \
                patch("common.agent_steps.install_git_for_agent_repositories"), \
                patch.object(steps, "remove_units") as remove, \
                patch.object(steps, "snapshot_unit_file", return_value=object()):
            steps.configure_live_checks(self.config())
            timer.assert_not_called()
            steps.configure_live_checks(self.config("--live-checks", URL))
            self.assertEqual((timer.call_args.kwargs["user"], timer.call_args.kwargs["script_args"]), ("operator", (URL,)))
            remove.assert_not_called()
            steps.configure_live_checks(self.config("--no-live-checks"))
            remove.assert_called_once_with(("basaltwater-live-checks.timer", "basaltwater-live-checks.service"))
            timer.return_value = False
            with self.assertRaisesRegex(RuntimeError, "not installed"):
                steps.configure_live_checks(self.config("--live-checks", URL))


if __name__ == "__main__":
    unittest.main()
