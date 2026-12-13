"""Prompt scheduling, execution boundaries, and agent screen regressions."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.parse
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from common.service_tools import web_panel_agent_diagnostics as readiness
from common.service_tools import web_panel_agents as agents
from common.service_tools import web_panel_maintenance as maintenance
from common.service_tools import web_panel_service as panel
from common.service_tools.web_panel_features import PanelFeatures
from lib import agent_tasks as tasks
from lib import agent_task_policy as policy
from lib.agent_inbox import AgentInbox
from lib.maintenance_agent_config import DEFAULTS as MAINTENANCE_DEFAULTS


class AgentTaskTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = os.path.realpath(self.temporary.name)
        self.project = Path(self.home) / "project"
        self.project.mkdir()
        self.manager = tasks.AgentTasks(self.home)
        self.addCleanup(self.manager.close)
        self.available = patch.object(tasks.AgentTasks, "available", return_value=True)
        self.available.start()
        self.addCleanup(self.available.stop)
        self.tool = patch.object(tasks, "_tool_path", return_value="/test/codex")
        self.tool.start()
        self.addCleanup(self.tool.stop)
        self.values = {"title": "Dependencies", "prompt": "Update dependencies; preserve unrelated work.",
                       "directory": str(self.project), "mode": "workspace", "interval": "weekly", "network": True, "model": ""}

    def test_schedule_survives_restart_without_replaying_all_missed_intervals(self) -> None:
        identifier = self.manager.create(self.values, run_now=False, now=100)
        restored = tasks.AgentTasks(self.home)
        due = 100 + 604800 * 5 + 20
        with patch.object(tasks, "execute_prompt", return_value={"status": "completed", "output": "Checks passed", "message": "Done"}) as execute:
            self.assertFalse(restored.tick(now=101))
            self.assertTrue(restored.tick(now=due))
            self.assertFalse(restored.tick(now=due))
        execute.assert_called_once()
        snapshot = tasks.AgentTasks(self.home).snapshot()
        self.assertEqual(snapshot["tasks"][0]["id"], identifier)
        self.assertEqual(snapshot["tasks"][0]["next_run"], 100 + 604800 * 6)
        self.assertEqual(snapshot["runs"][0]["status"], "completed")
        self.assertEqual(os.stat(self.manager.path).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.manager.parent).st_mode & 0o777, 0o700)

    def test_manual_run_pause_resume_and_edit_keep_history_and_deadline(self) -> None:
        identifier = self.manager.create(self.values, run_now=True, now=100)
        with patch.object(tasks, "execute_prompt", return_value={"status": "completed", "output": "Done", "message": "Done"}):
            self.assertTrue(self.manager.tick(now=101))
            self.assertFalse(self.manager.tick(now=102))
            self.manager.action(identifier, "pause")
            self.assertFalse(self.manager.tick(now=9999999))
            self.manager.update(identifier, {**self.values, "prompt": "Updated prompt"})
            self.assertFalse(self.manager.snapshot()["tasks"][0]["enabled"])
            self.manager.action(identifier, "resume", now=200)
        snapshot = self.manager.snapshot()
        self.assertEqual(snapshot["tasks"][0]["next_run"], 200 + 604800)
        self.assertEqual(snapshot["runs"][0]["task"]["prompt"], self.values["prompt"])
        self.manager.action(identifier, "delete")
        self.assertEqual(self.manager.snapshot()["tasks"], [])
        self.assertEqual(len(self.manager.snapshot()["runs"]), 1)


    def test_custom_cadence_survives_restart_edits_and_pause_resume(self) -> None:
        values = {**self.values, "interval": "custom", "repeat_minutes": "360"}
        identifier = self.manager.create(values, run_now=False, now=100)
        restored = tasks.AgentTasks(self.home)
        self.assertEqual(restored.snapshot()["tasks"][0]["next_run"], 21700)
        with patch.object(tasks, "execute_prompt", return_value={"status": "completed", "output": "", "message": "Done"}) as execute:
            self.assertFalse(restored.tick(now=21699))
            self.assertTrue(restored.tick(now=86501))
            self.assertFalse(restored.tick(now=86501))
        execute.assert_called_once()
        self.assertEqual(restored.snapshot()["tasks"][0]["next_run"], 108100)
        restored.update(identifier, {**values, "prompt": "Updated"}, now=86502)
        self.assertEqual(restored.snapshot()["tasks"][0]["next_run"], 108100)
        restored.update(identifier, {**values, "repeat_minutes": "120"}, now=86502)
        self.assertEqual(restored.snapshot()["tasks"][0]["next_run"], 93702)
        restored.action(identifier, "pause")
        with patch.object(tasks, "execute_prompt") as execute:
            self.assertFalse(restored.tick(now=100000))
        execute.assert_not_called()
        restored.action(identifier, "resume", now=100000)
        self.assertEqual(tasks.AgentTasks(self.home).snapshot()["tasks"][0]["next_run"], 107200)

    def test_long_runs_skip_crossed_deadlines_and_preserve_cadence(self) -> None:
        for status in ("completed", "failed", "cancelled"):
            with self.subTest(status=status):
                identifier = self.manager.create({**self.values, "interval": "custom", "repeat_minutes": 60}, run_now=True, now=0)
                with patch.object(tasks.time, "time", side_effect=(100, 10900)), patch.object(tasks.time, "monotonic", side_effect=(10, 10810)), patch.object(tasks, "execute_prompt", return_value={
                    "status": status, "output": "", "message": status,
                }) as execute:
                    self.assertTrue(self.manager.tick())
                self.assertEqual(self.manager.snapshot()["tasks"][-1]["next_run"], 14400)
                with patch.object(tasks, "execute_prompt") as unexpected:
                    self.assertFalse(self.manager.tick(now=10900))
                execute.assert_called_once()
                unexpected.assert_not_called()
                self.manager.action(identifier, "delete")

    def test_manual_long_run_keeps_future_deadlines_and_other_queued_work(self) -> None:
        scheduled = self.manager.create({**self.values, "interval": "hourly"}, run_now=True, now=0)
        queued = self.manager.create({**self.values, "interval": "once"}, run_now=True, now=0)
        with patch.object(tasks.time, "monotonic", side_effect=(10, 135)), patch.object(tasks, "execute_prompt", return_value={
            "status": "completed", "output": "", "message": "Done",
        }):
            self.manager.tick(now=100)
        state = self.manager.snapshot()
        self.assertEqual(state["tasks"][0]["next_run"], 3600)
        self.assertTrue(state["tasks"][1]["queued"])
        with patch.object(tasks, "execute_prompt", return_value={"status": "completed", "output": "", "message": "Done"}) as execute:
            self.manager.tick(now=225)
        self.assertEqual(execute.call_args.args[0]["id"], queued)
        self.manager.action(scheduled, "pause")

    def test_pause_during_long_run_is_not_reactivated_by_deadline_skip(self) -> None:
        identifier = self.manager.create({**self.values, "interval": "hourly"}, run_now=True, now=0)
        def pause(*_args: object) -> dict[str, str]:
            self.manager.action(identifier, "pause")
            return {"status": "completed", "output": "", "message": "Done"}
        with patch.object(tasks.time, "monotonic", side_effect=(10, 10810)), patch.object(tasks, "execute_prompt", side_effect=pause):
            self.manager.tick(now=100)
        task = self.manager.snapshot()["tasks"][0]
        self.assertFalse(task["enabled"])
        self.assertFalse(task["queued"])

    def test_custom_interval_validation_rejects_invalid_saved_and_form_values(self) -> None:
        for value in (None, False, 0, -1, 43201, 1.5, "", "1.5", "-1", "infinite", "9" * 100):
            with self.subTest(value=value), self.assertRaises(ValueError):
                tasks.validate_task({**self.values, "interval": "custom", "repeat_minutes": value}, self.home)
        for minutes in (1, 43200):
            task = tasks.validate_task({**self.values, "interval": "custom", "repeat_minutes": str(minutes)}, self.home)
            self.assertEqual(tasks.repeat_seconds(task), minutes * 60)
        self.manager.create({**self.values, "interval": "custom", "repeat_minutes": 60}, run_now=False)
        state = self.manager.snapshot()
        state["tasks"][0]["repeat_minutes"] = 0
        self.manager.path.write_text(json.dumps(state))
        with self.assertRaises(RuntimeError):
            tasks.AgentTasks(self.home).snapshot()

    def test_one_time_prompt_runs_once_and_cannot_become_a_schedule_by_resume(self) -> None:
        identifier = self.manager.create({**self.values, "interval": "once"}, run_now=True)
        with patch.object(tasks, "execute_prompt", return_value={"status": "failed", "output": "Blocked", "message": "Denied"}):
            self.assertTrue(self.manager.tick())
            self.assertFalse(self.manager.tick(now=9999999999))
        with self.assertRaises(ValueError):
            self.manager.action(identifier, "resume")
        with self.assertRaises(ValueError):
            self.manager.create({**self.values, "interval": "once"}, run_now=False)

    def test_drafts_stay_inactive_across_restart_until_explicitly_started(self) -> None:
        once = self.manager.create({**self.values, "interval": "once"}, run_now=False, draft=True, now=100)
        repeating = self.manager.create(self.values, run_now=False, draft=True, now=100)
        restored = tasks.AgentTasks(self.home)
        for task in restored.snapshot()["tasks"]:
            self.assertTrue(task["draft"])
            self.assertFalse(task["enabled"])
            self.assertFalse(task["queued"])
            self.assertIsNone(task["next_run"])
        with patch.object(tasks, "execute_prompt", return_value={"status": "completed", "output": "", "message": "Done"}) as execute:
            self.assertFalse(restored.tick(now=99999999))
            restored.action(once, "run")
            self.assertTrue(restored.tick(now=200))
        execute.assert_called_once()
        restored.action(repeating, "resume", now=200)
        task = restored.snapshot()["tasks"][1]
        self.assertTrue(task["enabled"])
        self.assertFalse(task["draft"])
        self.assertEqual(task["next_run"], 200 + 604800)

    def test_draft_can_be_saved_before_codex_installation_but_never_queued_on_save(self) -> None:
        with patch.object(tasks, "_tool_path", return_value=None), patch.object(tasks, "execute_prompt") as execute:
            self.manager.create(self.values, run_now=False, draft=True)
            self.assertFalse(self.manager.tick(now=9999999999))
            with self.assertRaises(ValueError):
                self.manager.create(self.values, run_now=True, draft=True)
        execute.assert_not_called()

    def test_failure_limit_pauses_schedule_and_persists_beyond_history_retention(self) -> None:
        identifier = self.manager.create({**self.values, "failure_limit": 3}, run_now=True, now=0)
        manager = self.manager
        with patch.object(tasks, "MAX_RUNS", 1), patch.object(tasks, "execute_prompt", return_value={"status": "failed", "output": "", "message": "Denied"}):
            for count, now in enumerate((1, 604800, 1209600), start=1):
                self.assertTrue(manager.tick(now=now))
                manager = tasks.AgentTasks(self.home)
                task = manager.snapshot()["tasks"][0]
                self.assertEqual(task["consecutive_failures"], count)
                self.assertEqual(task["enabled"], count < 3)
            self.assertTrue(task["auto_paused"])
            self.assertFalse(manager.tick(now=9999999))
        self.assertEqual(len(manager.snapshot()["runs"]), 1)
        manager.action(identifier, "resume", now=2000000)
        task = manager.snapshot()["tasks"][0]
        self.assertFalse(task["auto_paused"])
        self.assertEqual(task["consecutive_failures"], 0)
        self.assertEqual(task["next_run"], 2000000 + 604800)

    def test_cancellation_preserves_failure_streak_and_completion_resets_it(self) -> None:
        identifier = self.manager.create(self.values, run_now=True, now=0)
        for status, count in (("failed", 1), ("cancelled", 1), ("completed", 0), ("failed", 1)):
            with self.subTest(status=status), patch.object(tasks, "execute_prompt", return_value={"status": status, "output": "", "message": status}):
                self.assertTrue(self.manager.tick(now=1))
                task = self.manager.snapshot()["tasks"][0]
                self.assertEqual(task["consecutive_failures"], count)
                self.assertTrue(task["enabled"])
                self.manager.action(identifier, "run")

    def test_manual_recovery_run_does_not_reenable_an_automatically_paused_schedule(self) -> None:
        identifier = self.manager.create({**self.values, "failure_limit": 1}, run_now=True, now=0)
        with patch.object(tasks, "execute_prompt", return_value={"status": "failed", "output": "", "message": "Blocked"}):
            self.manager.tick(now=1)
        self.manager.action(identifier, "run")
        with patch.object(tasks, "execute_prompt", return_value={"status": "completed", "output": "", "message": "Recovered"}):
            self.manager.tick(now=2)
        task = self.manager.snapshot()["tasks"][0]
        self.assertFalse(task["enabled"])
        self.assertFalse(task["auto_paused"])
        self.assertEqual(task["consecutive_failures"], 0)

    def test_disabled_failure_limit_keeps_repeating_and_manual_pause_is_preserved(self) -> None:
        identifier = self.manager.create({**self.values, "failure_limit": 0}, run_now=True, now=0)
        with patch.object(tasks, "execute_prompt", return_value={"status": "failed", "output": "", "message": "Blocked"}):
            for now in (1, 604800, 1209600, 1814400):
                self.assertTrue(self.manager.tick(now=now))
        self.assertTrue(self.manager.snapshot()["tasks"][0]["enabled"])
        self.manager.update(identifier, {**self.values, "failure_limit": 1})
        self.manager.action(identifier, "run")
        def pause_during_run(*_args: object) -> dict[str, str]:
            self.manager.action(identifier, "pause")
            return {"status": "failed", "output": "", "message": "Blocked"}
        with patch.object(tasks, "execute_prompt", side_effect=pause_during_run):
            self.manager.tick(now=1814401)
        task = self.manager.snapshot()["tasks"][0]
        self.assertFalse(task["enabled"])
        self.assertFalse(task["auto_paused"])

    def test_restart_interruption_counts_once_and_can_pause_a_schedule(self) -> None:
        self.manager.create({**self.values, "failure_limit": 1}, run_now=True, now=0)
        with patch.object(tasks, "execute_prompt", return_value={"status": "running", "output": "", "message": "Running"}):
            self.manager.tick(now=1)
        restored = tasks.AgentTasks(self.home)
        self.addCleanup(restored.close)
        with patch.object(tasks.threading, "Thread"):
            restored.start()
        task = restored.snapshot()["tasks"][0]
        self.assertTrue(task["auto_paused"])
        self.assertFalse(task["enabled"])
        self.assertEqual(task["consecutive_failures"], 1)
        restored.close()
        another = tasks.AgentTasks(self.home)
        self.addCleanup(another.close)
        with patch.object(tasks.threading, "Thread"):
            another.start()
        self.assertEqual(another.snapshot()["tasks"][0]["consecutive_failures"], 1)

    def test_run_duration_uses_monotonic_time_and_survives_reload(self) -> None:
        self.manager.create(self.values, run_now=True, now=100)
        with patch.object(tasks.time, "monotonic", side_effect=(10, 135)), patch.object(tasks.time, "time", return_value=50), patch.object(
            tasks, "execute_prompt", return_value={"status": "completed", "output": "", "message": "Done", "exit_code": 0},
        ):
            self.manager.tick(now=100)
        run = tasks.AgentTasks(self.home).snapshot()["runs"][0]
        self.assertEqual(run["duration_seconds"], 125)
        self.assertEqual(run["exit_code"], 0)
        self.assertLess(run["finished_at"], run["started_at"])

    def test_older_state_receives_policy_defaults_without_reclassifying_past_runs(self) -> None:
        self.manager.create(self.values, run_now=True)
        with patch.object(tasks, "execute_prompt", return_value={"status": "failed", "output": "", "message": "Blocked"}):
            self.manager.tick()
        value = self.manager.snapshot()
        for key in ("failure_limit", "consecutive_failures", "auto_paused", "draft", "repeat_minutes"):
            value["tasks"][0].pop(key)
        value["runs"][0]["task"].pop("failure_limit")
        value["runs"][0]["task"].pop("repeat_minutes")
        value["runs"][0].pop("duration_seconds")
        self.manager.path.write_text(json.dumps(value))
        restored = tasks.AgentTasks(self.home).snapshot()
        self.assertEqual(restored["tasks"][0]["failure_limit"], 3)
        self.assertEqual(restored["tasks"][0]["consecutive_failures"], 0)
        self.assertTrue(restored["tasks"][0]["enabled"])
        self.assertEqual(tasks.repeat_seconds(restored["tasks"][0]), 604800)
        self.assertEqual(restored["runs"][0]["task"]["repeat_minutes"], 0)
        self.assertNotIn("duration_seconds", restored["runs"][0])

    def test_invalid_persisted_failure_and_draft_state_is_rejected(self) -> None:
        self.manager.create(self.values, run_now=False)
        original = self.manager.snapshot()
        for changes in ({"consecutive_failures": -1}, {"consecutive_failures": True},
                        {"auto_paused": True}, {"draft": True}, {"draft": "yes"}):
            with self.subTest(changes=changes):
                value = json.loads(json.dumps(original))
                value["tasks"][0].update(changes)
                self.manager.path.write_text(json.dumps(value))
                with self.assertRaises(RuntimeError):
                    tasks.AgentTasks(self.home).snapshot()

    def test_run_now_requests_do_not_duplicate_and_take_priority(self) -> None:
        repeating = self.manager.create(self.values, run_now=False, now=0)
        manual = self.manager.create({**self.values, "interval": "once", "title": "Manual"}, run_now=True)
        with self.assertRaises(ValueError):
            self.manager.action(manual, "run")
        with patch.object(tasks, "execute_prompt", return_value={"status": "completed", "output": "", "message": "Done"}) as execute:
            self.manager.tick(now=604800)
        self.assertEqual(execute.call_args.args[0]["id"], manual)
        self.manager.action(repeating, "run")
        self.manager.action(repeating, "cancel")
        self.assertFalse(self.manager.snapshot()["tasks"][0]["queued"])

    def test_concurrent_tick_cannot_launch_a_second_prompt(self) -> None:
        identifier = self.manager.create(self.values, run_now=True)
        def execute(_task: object, _home: str, _cancel: threading.Event) -> dict[str, str]:
            self.assertFalse(self.manager.tick())
            with self.assertRaises(ValueError):
                self.manager.action(identifier, "run")
            with self.assertRaises(ValueError):
                self.manager.action(identifier, "delete")
            self.manager.action(identifier, "cancel")
            self.assertTrue(_cancel.is_set())
            return {"status": "cancelled", "output": "", "message": "Cancelled"}
        with patch.object(tasks, "execute_prompt", side_effect=execute):
            self.manager.tick()
        self.assertEqual(self.manager.snapshot()["runs"][0]["status"], "cancelled")

    def test_restart_marks_active_runs_interrupted_and_worker_lock_prevents_duplicates(self) -> None:
        self.manager.create(self.values, run_now=True)
        with patch.object(tasks, "execute_prompt", return_value={"status": "running", "output": "", "message": "Running"}):
            self.manager.tick()
        restored = tasks.AgentTasks(self.home)
        other = tasks.AgentTasks(self.home)
        self.addCleanup(restored.close)
        self.addCleanup(other.close)
        with patch.object(tasks.threading, "Thread"):
            restored.start()
            other.start()
        snapshot = restored.snapshot()
        self.assertEqual(snapshot["runs"][0]["status"], "interrupted")
        self.assertFalse(snapshot["tasks"][0]["queued"])
        self.assertIn("already running", other.error)

    def test_unsafe_or_corrupt_storage_is_rejected_without_overwrite(self) -> None:
        self.manager.create(self.values, run_now=False)
        self.manager.path.chmod(0o644)
        with self.assertRaises(RuntimeError):
            tasks.AgentTasks(self.home).snapshot()
        self.manager.path.chmod(0o600)
        for invalid in ({}, [], None):
            self.manager.path.write_text(json.dumps({"version": 1, "tasks": [invalid], "runs": []}), encoding="utf-8")
            original = self.manager.path.read_text()
            with self.assertRaises(RuntimeError):
                tasks.AgentTasks(self.home).create(self.values, run_now=True)
            self.assertEqual(self.manager.path.read_text(), original)
        self.manager.path.unlink()
        target = Path(self.home) / "untouched"
        target.write_text("private")
        self.manager.path.symlink_to(target)
        with self.assertRaises(OSError):
            tasks.AgentTasks(self.home).snapshot()
        self.assertEqual(target.read_text(), "private")

    def test_failed_write_does_not_leave_a_runnable_unsaved_prompt(self) -> None:
        with patch.object(tasks, "write_text_atomic", side_effect=OSError("Full disk")):
            with self.assertRaises(OSError):
                self.manager.create(self.values, run_now=True)
        self.assertEqual(self.manager.snapshot()["tasks"], [])

    def test_prompt_settings_reject_unsafe_modes_paths_models_and_unbounded_text(self) -> None:
        for changes in (
            {"mode": "root"}, {"mode": "inspect", "network": True}, {"interval": "cron"},
            {"directory": "relative/path"}, {"directory": "/tmp", "mode": "workspace"},
            {"model": "--dangerously-bypass-approvals-and-sandbox"}, {"title": "bad\nname"},
            {"prompt": "é" * 3000}, {"network": "true"}, {"directory": str(self.project / "missing")},
            {"timeout_minutes": "0"}, {"timeout_minutes": 10081}, {"timeout_minutes": True},
            {"timeout_minutes": "1.5"}, {"timeout_minutes": "-1"}, {"effort": "unlimited"},
            {"web_search": "shell"}, {"session_history": "true"}, {"temporary_files": "true"},
            {"mode": "inspect", "temporary_files": True},
            {"failure_limit": -1}, {"failure_limit": 11}, {"failure_limit": True},
            {"failure_limit": "1.5"}, {"failure_limit": "unlimited"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                tasks.validate_task({**self.values, **changes}, self.home)
        with tempfile.TemporaryDirectory() as outside:
            link = Path(self.home) / "link"
            link.symlink_to(outside)
            with self.assertRaises(ValueError):
                tasks.validate_task({**self.values, "directory": str(link)}, self.home)
        result = tasks.validate_task({**self.values, "directory": "~", "mode": "inspect", "network": False}, self.home)
        self.assertEqual(result["directory"], self.home)

    def test_workspace_mode_rejects_home_and_protected_home_trees(self) -> None:
        with self.assertRaisesRegex(ValueError, "specific project directory"):
            tasks.validate_task({**self.values, "directory": self.home}, self.home)

        for relative in (".ssh", ".codex", ".agents", ".config", ".local/state/basaltwater"):
            with self.subTest(path=relative):
                protected = Path(self.home) / relative
                protected.mkdir(parents=True, exist_ok=True)
                with self.assertRaisesRegex(ValueError, "cannot overlap credentials"):
                    tasks.validate_task({**self.values, "directory": str(protected)}, self.home)

    def test_runtime_and_original_model_settings_survive_restart_and_edit(self) -> None:
        settings = {**self.values, "timeout_minutes": "10080", "model": "test-model", "effort": "high",
                    "web_search": "cached", "session_history": True}
        identifier = self.manager.create(settings, run_now=True, now=100)
        restored = tasks.AgentTasks(self.home)
        with patch.object(tasks, "execute_prompt", return_value={"status": "completed", "output": "", "message": "Done"}) as execute:
            restored.tick(now=101)
        self.assertEqual(execute.call_args.args[0]["timeout_minutes"], 10080)
        restored.update(identifier, {**settings, "timeout_minutes": 5, "effort": "low"})
        snapshot = tasks.AgentTasks(self.home).snapshot()
        self.assertEqual(snapshot["tasks"][0]["timeout_minutes"], 5)
        self.assertEqual(snapshot["runs"][0]["task"]["timeout_minutes"], 10080)
        self.assertEqual(snapshot["runs"][0]["task"]["effort"], "high")

    def test_model_cache_filters_private_metadata_and_validates_known_efforts(self) -> None:
        cache = Path(self.home) / ".codex/models_cache.json"
        cache.parent.mkdir()
        cache.write_text(json.dumps({"identity": "private-account-data", "models": [
            {"slug": "test-model", "display_name": "Test model", "visibility": "list",
             "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}]},
            {"slug": "hidden", "display_name": "Hidden", "visibility": "hide"},
            {"slug": "--bad", "visibility": "list"},
        ]}))
        models = tasks.codex_models(self.home)
        self.assertEqual(models, [{"slug": "test-model", "name": "Test model", "efforts": ["low", "high"]}])
        with self.assertRaisesRegex(ValueError, "low, high"):
            self.manager.create({**self.values, "model": "test-model", "effort": "ultra"}, run_now=True)
        self.manager.create({**self.values, "model": "test-model", "effort": "high"}, run_now=True)
        cache.write_text("broken")
        self.assertEqual(tasks.codex_models(self.home), [])
        self.assertEqual(tasks.AgentTasks(self.home).snapshot()["tasks"][0]["model"], "test-model")

    def test_model_cache_rejects_symlinks_oversized_files_and_nonregular_files(self) -> None:
        cache = Path(self.home) / ".codex/models_cache.json"
        cache.parent.mkdir()
        target = Path(self.home) / "cache-target"
        target.write_text('{"models": []}')
        cache.symlink_to(target)
        self.assertEqual(tasks.codex_models(self.home), [])
        cache.unlink()
        cache.write_bytes(b" " * (tasks.MAX_STATE_BYTES + 1))
        self.assertEqual(tasks.codex_models(self.home), [])
        cache.unlink()
        os.mkfifo(cache)
        self.assertEqual(tasks.codex_models(self.home), [])

    def test_command_pins_permissions_effort_search_and_session_retention(self) -> None:
        task = tasks.validate_task({**self.values, "model": "test-model", "effort": "high", "web_search": "live"}, self.home)
        command = tasks.codex_command(task, "/test/codex")
        self.assertIn('model_reasoning_effort="high"', command)
        self.assertIn('web_search="live"', command)
        self.assertIn('approval_policy="never"', command)
        self.assertIn("sandbox_workspace_write.writable_roots=[]", command)
        self.assertIn("sandbox_workspace_write.exclude_slash_tmp=true", command)
        self.assertIn("--ephemeral", command)
        self.assertEqual(command[command.index("--model") + 1], "test-model")
        self.assertNotIn("--ephemeral", tasks.codex_command({**task, "session_history": True}, "/test/codex"))
        self.assertIn("sandbox_workspace_write.exclude_slash_tmp=false", tasks.codex_command({**task, "temporary_files": True}, "/test/codex"))

    def test_entire_template_catalog_validates_and_builds_bounded_commands(self) -> None:
        for key, template in agents.PROMPT_TEMPLATES.items():
            with self.subTest(template=key):
                directory = self.home
                task = tasks.validate_task({**template, "directory": str(directory)}, self.home)
                command = tasks.codex_command(task, "/test/codex")
                sandbox = command[command.index("--sandbox") + 1]
                self.assertEqual(sandbox, "read-only" if task["mode"] == "inspect" else "workspace-write")
                self.assertIn('approval_policy="never"', command)
                self.assertIn("--ephemeral", command)
                self.assertEqual(command[-1], "-")
                self.assertNotIn(task["prompt"], command)
                if template["scope"] == "host":
                    if key == "storage":
                        self.assertEqual(task["mode"], "inspect")
                        self.assertFalse(task["network"])
                    else:
                        self.assertEqual(task["mode"], "workspace")
                        self.assertTrue(task["network"])
                        self.assertEqual(task["workspace"], "run-directory")
                        self.assertIn("Do not modify host files", task["prompt"])
                    self.assertFalse(task["temporary_files"])
                if task["mode"] == "workspace":
                    self.assertIn("sandbox_workspace_write.network_access=" + str(task["network"]).lower(), command)
                    self.assertIn("sandbox_workspace_write.exclude_slash_tmp=" + str(not task["temporary_files"]).lower(), command)

    def test_execution_passes_saved_limits_and_scope_guidance_through_stdin(self) -> None:
        for mode, network, temporary in (("inspect", False, False), ("workspace", False, False), ("workspace", True, True)):
            with self.subTest(mode=mode, network=network, temporary=temporary):
                process, selector = MagicMock(), MagicMock()
                process.__enter__.return_value = process
                selector.__enter__.return_value = selector
                selector.get_map.return_value = {}
                process.pid, process.wait.return_value = 1234, 0
                task = {**self.values, "mode": mode, "network": network, "temporary_files": temporary,
                        "web_search": "cached", "timeout_minutes": 120}
                with (
                    patch.object(tasks.os, "geteuid", return_value=1000),
                    patch.object(tasks.subprocess, "Popen", return_value=process) as spawn,
                    patch.object(tasks.selectors, "DefaultSelector", return_value=selector),
                    patch.object(tasks.os, "killpg"),
                ):
                    tasks.execute_prompt(task, self.home, threading.Event())
                instruction = process.stdin.write.call_args.args[0].decode()
                environment = spawn.call_args.kwargs["env"]
                self.assertEqual(environment["SYSTEMCTL_FORCE_BUS"], "1")
                self.assertTrue(environment["DBUS_SESSION_BUS_ADDRESS"])
                self.assertIn(f"mode={mode}; command network={str(network).lower()}", instruction)
                self.assertIn(f"temporary writes={str(temporary).lower()}; web search=cached", instruction)
                self.assertIn("maximum runtime=120 minutes, including waits; repeat=weekly", instruction)
                self.assertIn("no interactive reply is available", instruction)
                self.assertIn("read-only operations through every tool", instruction)
                self.assertIn("Report blocked checks", instruction)
                self.assertTrue(instruction.endswith("Task prompt:\n" + task["prompt"]))
                self.assertNotIn(task["prompt"], spawn.call_args.args[0])

    def test_prompt_is_stdin_and_workspace_network_permission_is_explicit(self) -> None:
        process = MagicMock()
        process.__enter__.return_value = process
        process.pid, process.wait.return_value = 1234, 0
        key = SimpleNamespace(fd=99, fileobj=process.stdout)
        selector = MagicMock()
        selector.__enter__.return_value = selector
        selector.get_map.side_effect = [{99: key}, {}]
        selector.select.return_value = [(key, 1)]
        with (
            patch.object(tasks.os, "geteuid", return_value=1000),
            patch.object(tasks.subprocess, "Popen", return_value=process) as spawn,
            patch.object(tasks.selectors, "DefaultSelector", return_value=selector),
            patch.object(tasks.os, "read", return_value=b"Validation passed"),
            patch.object(tasks.os, "killpg") as kill,
        ):
            result = tasks.execute_prompt(self.values, self.home, threading.Event())
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["output"], "Validation passed")
        command = spawn.call_args.args[0]
        self.assertNotIn(self.values["prompt"], command)
        self.assertEqual(command[-1], "-")
        self.assertIn("sandbox_workspace_write.network_access=true", command)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", command)
        self.assertIn(self.values["prompt"].encode(), process.stdin.write.call_args.args[0])
        self.assertTrue(spawn.call_args.kwargs["start_new_session"])
        kill.assert_called_with(1234, tasks.signal.SIGKILL)

    def test_cancel_and_timeout_terminate_the_process_group(self) -> None:
        for cancelled in (True, False):
            with self.subTest(cancelled=cancelled):
                process, selector = MagicMock(), MagicMock()
                process.__enter__.return_value = process
                selector.__enter__.return_value = selector
                selector.get_map.return_value = {1: object()}
                process.pid, process.wait.return_value = 1234, -9
                cancel = threading.Event()

                def launch(*_args: object, **_kwargs: object) -> object:
                    if cancelled:
                        cancel.set()
                    return process

                with (
                    patch.object(tasks.os, "geteuid", return_value=1000),
                    patch.object(tasks.subprocess, "Popen", side_effect=launch),
                    patch.object(tasks.selectors, "DefaultSelector", return_value=selector),
                    patch.object(tasks.time, "monotonic", side_effect=[0, 9999, 9999]),
                    patch.object(tasks.os, "killpg") as kill,
                ):
                    result = tasks.execute_prompt(self.values, self.home, cancel)
                self.assertEqual(result["status"], "cancelled" if cancelled else "failed")
                kill.assert_called_with(1234, tasks.signal.SIGKILL)

    def test_excessive_output_is_stopped_and_only_a_bounded_tail_is_retained(self) -> None:
        process, selector = MagicMock(), MagicMock()
        process.__enter__.return_value = process
        selector.__enter__.return_value = selector
        process.pid, process.wait.return_value = 1234, -9
        key = SimpleNamespace(fd=99, fileobj=process.stdout)
        selector.get_map.return_value = {99: key}
        selector.select.return_value = [(key, 1)]
        with (
            patch.object(tasks.os, "geteuid", return_value=1000),
            patch.object(tasks.subprocess, "Popen", return_value=process),
            patch.object(tasks.selectors, "DefaultSelector", return_value=selector),
            patch.object(tasks.os, "read", return_value=b"x" * 4096),
            patch.object(tasks, "MAX_STREAM_BYTES", 8192),
            patch.object(tasks.os, "killpg") as kill,
        ):
            result = tasks.execute_prompt(self.values, self.home, threading.Event())
        self.assertEqual(result["status"], "failed")
        self.assertIn("output limit", result["message"])
        self.assertTrue(result["output"].startswith("… earlier output omitted …"))
        self.assertLessEqual(len(result["output"].encode()), tasks.MAX_OUTPUT_BYTES + 128)
        kill.assert_called_with(1234, tasks.signal.SIGKILL)

    def test_long_runtime_allows_waiting_beyond_default_even_after_stdout_closes(self) -> None:
        process, selector = MagicMock(), MagicMock()
        process.__enter__.return_value = process
        selector.__enter__.return_value = selector
        selector.get_map.return_value = {}
        process.pid = 1234
        with (
            patch.object(tasks.os, "geteuid", return_value=1000),
            patch.object(tasks.subprocess, "Popen", return_value=process),
            patch.object(tasks.selectors, "DefaultSelector", return_value=selector),
            patch.object(tasks.time, "monotonic", side_effect=[0, 4000, 7201]),
            patch.object(tasks.os, "killpg") as kill,
        ):
            def wait(timeout: float) -> int:
                if process.wait.call_count == 1:
                    kill.assert_not_called()
                    raise tasks.subprocess.TimeoutExpired("codex", timeout)
                return -9
            process.wait.side_effect = wait
            result = tasks.execute_prompt({**self.values, "timeout_minutes": 120}, self.home, threading.Event())
        self.assertEqual(result["status"], "failed")
        self.assertIn("120-minute limit", result["message"])
        kill.assert_called_with(1234, tasks.signal.SIGKILL)

    def test_short_runtime_is_enforced_and_malformed_output_remains_bounded(self) -> None:
        process, selector = MagicMock(), MagicMock()
        process.__enter__.return_value = process
        selector.__enter__.return_value = selector
        process.pid, process.wait.return_value = 1234, -9
        key = SimpleNamespace(fd=99, fileobj=process.stdout)
        selector.get_map.return_value = {99: key}
        selector.select.return_value = [(key, 1)]
        with (
            patch.object(tasks.os, "geteuid", return_value=1000),
            patch.object(tasks.subprocess, "Popen", return_value=process),
            patch.object(tasks.selectors, "DefaultSelector", return_value=selector),
            patch.object(tasks.time, "monotonic", side_effect=[0, 59, 61, 61]),
            patch.object(tasks.os, "read", return_value=b"\xff" * 4096),
            patch.object(tasks.os, "killpg"),
        ):
            result = tasks.execute_prompt({**self.values, "timeout_minutes": 1}, self.home, threading.Event())
        self.assertEqual(result["status"], "failed")
        self.assertIn("1-minute limit", result["message"])
        self.assertLessEqual(len(result["output"].encode()), tasks.MAX_OUTPUT_BYTES + 128)

    def test_root_execution_is_blocked_and_missing_codex_fails_explicitly(self) -> None:
        with patch.object(tasks.os, "geteuid", return_value=0), patch.object(tasks.subprocess, "Popen") as spawn:
            with self.assertRaises(RuntimeError):
                tasks.execute_prompt(self.values, self.home, threading.Event())
        spawn.assert_not_called()
        with patch.object(tasks, "_tool_path", return_value=None):
            with self.assertRaises(ValueError):
                self.manager.create(self.values, run_now=True)


class AgentScreenTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = os.path.realpath(self.temporary.name)
        self.project = Path(self.home) / "project"
        self.project.mkdir()
        self.state = panel.WebPanelState({"host": "example.test", "username": "agent", "system_type": "agent_vm",
                                         "features": {}, "services": [], "access": []}, agent_home=self.home)
        self.enterContext(patch.object(panel, "discover_basaltwater_web_services", return_value=[]))
        self.enterContext(patch.object(self.state, "features", return_value=PanelFeatures(tools=frozenset({"codex", "git"}))))
        self.state.agent_diagnostics = agents.AgentDiagnostics(self.temporary.name, features=lambda: self.state.features())
        for target, attribute, value in ((tasks.AgentTasks, "available", True), (tasks, "_tool_path", "/test/codex")):
            mocked = patch.object(target, attribute, return_value=value)
            mocked.start()
            self.addCleanup(mocked.stop)
        tools_mock = patch.object(agents, "_tool_path", side_effect=lambda name, home: f"/test/{name}" if name in {"codex", "git"} else None)
        tools_mock.start()
        self.addCleanup(tools_mock.stop)

    def handler(self, path: str, values: dict[str, str] | str) -> panel.WebPanelHandler:
        handler = object.__new__(panel.WebPanelHandler)
        handler.state, handler.path = self.state, path
        body = (urllib.parse.urlencode(values) if isinstance(values, dict) else values).encode()
        handler.headers = {"Content-Length": str(len(body))}
        handler.rfile = BytesIO(body)
        for name in ("_send", "send_response", "send_header", "end_headers"):
            setattr(handler, name, Mock())
        return handler

    def test_screen_works_without_t3_and_rendering_never_launches_checks_or_prompts(self) -> None:
        with patch.object(self.state.agent_diagnostics, "trigger") as checks, patch.object(tasks, "execute_prompt") as execute:
            page = agents.render_agents(self.state, panel._PAGE_STYLE, {"template": "maintenance"})
        checks.assert_not_called()
        execute.assert_not_called()
        self.assertIn('href="/agents?view=tasks" aria-current="page"', page)
        self.assertIn(agents.PROMPT_TEMPLATES["maintenance"]["title"], page)
        self.assertIn("Create schedule", page)
        self.assertNotIn("Update T3 Code</button>", page)
        self.assertIn("read-only sandbox", page)

    def test_host_templates_prefill_home_without_starting_work(self) -> None:
        with patch.object(tasks, "execute_prompt") as execute, patch.object(self.state.agent_diagnostics, "trigger") as checks:
            for key in agents._available_templates(self.state.manifest, self.temporary.name, self.state.features()):
                with self.subTest(template=key):
                    query = agents.parse_agent_query("template=" + key)
                    page = agents.render_agents(self.state, panel._PAGE_STYLE, query)
                    directory = self.temporary.name
                    self.assertIn(f'name="directory" value="{directory}"', page)
                    self.assertIn(f'href="/agents?template={key}" aria-current="true"', page)
        execute.assert_not_called()
        checks.assert_not_called()
        self.assertEqual(self.state.agent_tasks.snapshot()["tasks"], [])

    def test_optional_templates_are_hidden_without_features_or_commands(self) -> None:
        self.state.manifest.update({"services": [None, "Gogs", {"label": []}],
                                    "access": [{"label": None}],
                                    "features": {"t3code": False, "notification_ingest": "true"}})
        with patch.object(readiness, "inspect_agent_tools") as inspect_tools, patch.object(readiness, "inspect_t3code") as inspect_t3:
            page = agents.render_agents(self.state, panel._PAGE_STYLE, {"view": "templates"})
        inspect_tools.assert_not_called()
        inspect_t3.assert_not_called()
        self.assertNotIn("Repository work ·", page)
        self.assertIn("Host checks and maintenance ·", page)
        for key, template in agents.PROMPT_TEMPLATES.items():
            if "requires" in template:
                self.assertNotIn(f'href="/agents?template={key}"', page)

    def test_codex_without_git_omits_repository_templates_and_worktrees(self) -> None:
        with patch.object(agents, "_tool_path", side_effect=lambda name, home: "/test/codex" if name == "codex" else None), patch.object(
            self.state, "features", return_value=PanelFeatures(tools=frozenset({"codex"})),
        ):
            page = agents.render_agents(self.state, panel._PAGE_STYLE, {"view": "new"})
        self.assertNotIn("Repository work ·", page)
        self.assertNotIn('<option value="worktree"', page)
        self.assertIn("Host checks and maintenance ·", page)
        self.assertIn("New prompt task", page)

    def test_policy_conflicts_are_shown_before_submission_and_drafts_remain_available(self) -> None:
        path = Path(self.temporary.name) / "requirements.toml"
        content = ('allowed_web_search_modes = []\n[allowed_permission_profiles]\n":read-only" = true\n')
        path.write_text(content)
        before = self.state.agent_tasks.snapshot()
        with patch.object(policy, "REQUIREMENTS_PATH", path), patch.object(tasks, "execute_prompt") as execute:
            for key in ("maintenance",):
                with self.subTest(template=key):
                    page = agents.render_agents(self.state, panel._PAGE_STYLE, {"template": key})
                    self.assertIn("Policy conflict:", page)
                    self.assertIn("Execution policy conflict", page)
                    self.assertIn('value="draft">Save draft</button>', page)
            page = agents.render_agents(self.state, panel._PAGE_STYLE, {"template": "storage"})
            self.assertNotIn("Execution policy conflict", page)
        execute.assert_not_called()
        self.assertEqual(self.state.agent_tasks.snapshot(), before)
        self.assertEqual(path.read_text(), content)

    def test_optional_templates_follow_specific_configuration_and_installed_commands(self) -> None:
        cases = (
            ("t3-readiness", {"features": {"t3code": True}}, (), "T3 Code configured"),
            ("containers", {}, ("docker",), "Container CLI detected"),
            ("containers", {}, ("podman",), "Container CLI detected"),
            ("web-hosting", {"services": [{"label": "Web server"}]}, (), "Web server configured"),
            ("web-hosting", {}, ("nginx",), "Web hosting command detected"),
            ("web-hosting", {}, ("basaltwater-web",), "Web hosting command detected"),
            ("shared-storage", {"access": [{"label": "Samba / SMB"}]}, (), "Samba configured"),
            ("shared-storage", {}, ("smbd",), "Shared storage command detected"),
            ("shared-storage", {}, ("mount.cifs",), "Shared storage command detected"),
            ("shared-storage", {}, ("sshfs",), "Shared storage command detected"),
            ("remote-desktop", {"access": [{"label": "Remote desktop"}]}, (), "Remote desktop configured"),
            ("remote-desktop", {}, ("xrdp",), "xrdp command detected"),
            ("homebox-health", {"services": [{"label": "HomeBox"}]}, (), "HomeBox configured"),
            ("gogs-health", {"services": [{"label": "Gogs"}]}, (), "Gogs configured"),
            ("gogs-health", {}, ("gogs",), "Gogs command detected"),
            ("antistatic-health", {"services": [{"label": "Antistatic lobby"}]}, (), "Antistatic configured"),
            ("antistatic-health", {"services": [{"label": "Antistatic DB"}]}, (), "Antistatic configured"),
            ("notifications-health", {"features": {"notification_ingest": True}}, (), "Notification ingest enabled"),
            ("privilege-health", {"services": [{"label": "Privilege approvals"}]}, (), "Privilege approvals configured"),
        )
        original = self.state.manifest.copy()
        for key, configuration, commands, reason in cases:
            with self.subTest(template=key, configuration=configuration, commands=commands), patch.object(
                agents, "_tool_path", side_effect=lambda name, home: f"/test/{name}" if name in (*commands, "codex", "git") else None,
            ), patch.object(self.state, "features", return_value=PanelFeatures(
                tools=frozenset({"codex", "git", *commands}), t3=key == "t3-readiness",
            )), patch.object(tasks.subprocess, "Popen") as spawn:
                self.state.manifest = {**original, **configuration}
                templates = agents._available_templates(self.state.manifest, self.temporary.name, self.state.features())
                self.assertEqual({key for key, template in templates.items() if "requires" in template}, {key})
                self.assertEqual(templates[key]["availability"], reason)
                page = agents.render_agents(self.state, panel._PAGE_STYLE, agents.parse_agent_query("template=" + key))
                self.assertIn(f'href="/agents?template={key}" aria-current="true"', page)
                self.assertIn(reason, page)
                directory = self.temporary.name
                self.assertIn(f'name="directory" value="{directory}"', page)
                self.assertEqual(self.state.agent_tasks.snapshot()["tasks"], [])
                spawn.assert_not_called()

    def test_selected_t3_enables_template(self) -> None:
        runtime = Path(self.temporary.name) / ".t3/runtime"
        runtime.mkdir(parents=True)
        self.state.features = Mock(return_value=PanelFeatures(tools=frozenset({"codex", "git"}), t3=True))
        page = agents.render_agents(self.state, panel._PAGE_STYLE, {"template": "t3-readiness"})
        self.assertIn("T3 Code configured", page)
        self.assertIn('href="/agents?template=t3-readiness" aria-current="true"', page)
        runtime.rmdir()
        self.state.features.return_value = PanelFeatures(tools=frozenset({"codex", "git"}))
        self.assertNotIn("t3-readiness", agents._available_templates(self.state.manifest, self.temporary.name, self.state.features()))

    def test_unselected_leftover_t3_and_github_are_not_probed_or_exposed(self) -> None:
        with patch.object(self.state, "features", return_value=PanelFeatures(tools=frozenset({"codex"}), t3=False)), \
             patch.object(agents, "_tool_path", side_effect=lambda name, home: "/leftover" if name in {"gh", "git", "codex"} else None) as find_tool, \
             patch.object(readiness, "inspect_agent_tools", return_value=[]) as inspect_tools, \
             patch.object(readiness, "inspect_t3code") as inspect_t3, \
             patch.object(readiness, "inspect_agent_maintenance", return_value={"status": "inactive", "active": False}), \
             patch.object(readiness, "load_agent_readiness_record", return_value=None):
            (Path(self.temporary.name) / ".t3/runtime").mkdir(parents=True)
            templates = agents._available_templates(self.state.manifest, self.temporary.name, self.state.features())
            page = agents.render_agents(self.state, panel._PAGE_STYLE, {})
            self.state.agent_diagnostics._collect()
        self.assertNotIn("t3-readiness", templates)
        self.assertNotIn("github-actions", templates)
        self.assertNotIn("T3 Code readiness", page)
        self.assertNotIn("GitHub Actions failures", page)
        self.assertNotIn("Update T3 Code</button>", page)
        inspect_tools.assert_called_once_with(["codex"], home=self.temporary.name)
        self.assertEqual(self.state.agent_diagnostics.snapshot()["status"], "loaded")
        self.assertFalse("Repository work ·" in page)
        inspect_t3.assert_not_called()
        self.assertFalse({"gh", "git", "claude", "opencode"} & {call.args[0] for call in find_tool.call_args_list})

    def test_unavailable_template_link_shows_error_without_prefilling_or_disabling_custom_work(self) -> None:
        query = agents.parse_agent_query("template=containers")
        page = agents.render_agents(self.state, panel._PAGE_STYLE, query)
        self.assertIn('role="alert"', page)
        self.assertIn("This template is unavailable", page)
        self.assertIn('name="title" value=""', page)
        self.assertNotIn(agents.PROMPT_TEMPLATES["containers"]["title"], page)
        self.assertNotIn('value="run" disabled', page)
        self.assertEqual(self.state.agent_tasks.snapshot()["tasks"], [])

    def test_saved_conditional_task_remains_editable_after_software_is_removed(self) -> None:
        template = agents.PROMPT_TEMPLATES["containers"]
        identifier = self.state.agent_tasks.create({**template, "directory": self.temporary.name}, run_now=False, draft=True)
        before = self.state.agent_tasks.snapshot()
        page = agents.render_agents(self.state, panel._PAGE_STYLE, {"edit": identifier})
        self.assertIn(f'name="title" value="{template["title"]}"', page)
        self.assertIn("Save changes</button>", page)
        self.assertNotIn('href="/agents?template=containers"', page)
        self.assertEqual(self.state.agent_tasks.snapshot(), before)

    def test_new_template_defaults_are_visible_and_save_with_matching_permissions(self) -> None:
        self.enterContext(patch.object(self.state, "features", return_value=PanelFeatures(
            tools=frozenset({"codex", "git", "gh"}), t3=True,
        )))
        (Path(self.temporary.name) / ".t3/runtime").mkdir(parents=True)
        self.state.manifest.update({"features": {"t3code": True, "notification_ingest": True},
                                    "services": [{"label": label} for label in ("HomeBox", "Gogs", "Antistatic DB", "Privilege approvals")]})
        installed = patch.object(agents, "_tool_path", return_value="/test/tool")
        installed.start()
        self.addCleanup(installed.stop)
        cases = (
            ("daily-maintenance", "workspace", "daily", 30, True, False, "disabled"),
            ("backups", "workspace", "once", 15, True, False, "disabled"),
            ("updates", "workspace", "once", 15, True, False, "disabled"),
            ("network", "workspace", "once", 15, True, False, "disabled"),
            ("storage", "inspect", "once", 15, False, False, "disabled"),
            ("incident", "workspace", "once", 20, True, False, "disabled"),
            ("certificates", "workspace", "once", 10, True, False, "disabled"),
            ("t3-readiness", "workspace", "once", 15, True, False, "disabled"),
            ("containers", "workspace", "once", 15, True, False, "disabled"),
            ("web-hosting", "workspace", "once", 15, True, False, "disabled"),
            ("shared-storage", "workspace", "once", 15, True, False, "disabled"),
            ("remote-desktop", "workspace", "once", 10, True, False, "disabled"),
            ("homebox-health", "workspace", "once", 15, True, False, "disabled"),
            ("gogs-health", "workspace", "once", 15, True, False, "disabled"),
            ("antistatic-health", "workspace", "once", 15, True, False, "disabled"),
            ("notifications-health", "workspace", "once", 10, True, False, "disabled"),
            ("privilege-health", "workspace", "once", 15, True, False, "disabled"),
        )
        for key, mode, interval, runtime, network, temporary_files, web_search in cases:
            with self.subTest(template=key):
                template = agents.PROMPT_TEMPLATES[key]
                page = agents.render_agents(self.state, panel._PAGE_STYLE, {"template": key})
                self.assertIn(f'<option value="{mode}" selected>', page)
                self.assertIn(f'<option value="{interval}" selected>', page)
                self.assertIn(f'name="timeout_minutes" min="1" max="10080" step="1" value="{runtime}"', page)
                self.assertIn(f'<option value="{web_search}" selected>', page)
                self.assertIn('<details class="agent-template-group" open>', page)
                values = {"csrf": self.state.csrf_token, "title": template["title"], "prompt": template["prompt"],
                          "directory": self.home,
                          "mode": template["mode"], "interval": template["interval"],
                          "workspace": template.get("workspace", "existing"),
                          "timeout_minutes": str(template.get("timeout_minutes", tasks.DEFAULT_TIMEOUT_MINUTES)), "web_search": template.get("web_search", "disabled"),
                          "submit": "run" if interval == "once" else "schedule"}
                if template["network"]:
                    values["network"] = "1"
                if template.get("temporary_files"):
                    values["temporary_files"] = "1"
                handler = self.handler("/actions/agent-task/save", values)
                handler.do_POST()
                handler.send_response.assert_called_with(303)
                saved = self.state.agent_tasks.snapshot()["tasks"][-1]
                self.assertEqual((saved["mode"], saved["interval"], saved["timeout_minutes"], saved["network"],
                                  saved["temporary_files"], saved["web_search"]),
                                 (mode, interval, runtime, network, temporary_files, web_search))
                self.assertEqual(saved["queued"], interval == "once")
                self.assertEqual(saved["workspace"], template.get("workspace", "existing"))
        self.assertNotIn("Repository work ·", page)
        self.assertIn("Host checks and maintenance ·", page)
        self.assertIn("20 min cap · command network", page)

    def test_form_creates_schedule_after_csrf_and_validation_then_redirects(self) -> None:
        values = {"csrf": self.state.csrf_token, "title": "Review", "prompt": "Inspect this host",
                  "directory": self.temporary.name, "mode": "inspect", "interval": "daily", "submit": "schedule"}
        handler = self.handler("/actions/agent-task/save", values)
        with patch.object(tasks, "execute_prompt") as execute:
            handler.do_POST()
        execute.assert_not_called()
        handler.send_response.assert_called_with(303)
        handler.send_header.assert_any_call("Location", "/agents?view=tasks")
        snapshot = self.state.agent_tasks.snapshot()
        self.assertTrue(snapshot["tasks"][0]["enabled"])
        self.assertFalse(snapshot["tasks"][0]["queued"])

    def test_worktree_post_requires_selected_git_for_create_and_edit(self) -> None:
        values = {"csrf": self.state.csrf_token, "title": "Worktree", "prompt": "Inspect later",
                  "directory": str(self.project), "mode": "workspace", "interval": "once",
                  "workspace": "worktree", "submit": "draft"}
        identifier = self.state.agent_tasks.create({**values, "workspace": "existing"}, run_now=False, draft=True)
        before = self.state.agent_tasks.snapshot()
        for fields in (values, {**values, "id": identifier, "submit": "save"}):
            with self.subTest(editing="id" in fields), patch.object(
                self.state, "features", return_value=PanelFeatures(tools=frozenset({"codex"})),
            ), patch.object(self.state.agent_tasks, "create") as create, patch.object(self.state.agent_tasks, "update") as update:
                handler = self.handler("/actions/agent-task/save", fields)
                handler.do_POST()
                self.assertEqual(handler._send.call_args.args[0].value, 422)
                self.assertTrue("Git must be selected and installed" in handler._send.call_args.args[1])
                create.assert_not_called()
                update.assert_not_called()
        self.assertEqual(self.state.agent_tasks.snapshot(), before)
        handler = self.handler("/actions/agent-task/save", values)
        handler.do_POST()
        handler.send_response.assert_called_once_with(303)
        self.assertEqual(self.state.agent_tasks.snapshot()["tasks"][-1]["workspace"], "worktree")

    def test_save_draft_accepts_every_form_field_without_launching_or_scheduling(self) -> None:
        values = {"csrf": self.state.csrf_token, "id": "", "title": "Prepare work", "prompt": "Inspect later",
                  "directory": str(self.project), "mode": "workspace", "interval": "daily", "submit": "draft",
                  "model": "", "custom_model": "test-model", "effort": "high", "timeout_minutes": "120",
                  "web_search": "cached", "network": "1", "temporary_files": "1", "session_history": "1", "failure_limit": "5", "repeat_minutes": "60"}
        self.assertEqual(len(values), 18)
        handler = self.handler("/actions/agent-task/save", values)
        with patch.object(tasks, "execute_prompt") as execute:
            handler.do_POST()
            self.assertFalse(self.state.agent_tasks.tick(now=9999999999))
        execute.assert_not_called()
        handler.send_response.assert_called_with(303)
        task = self.state.agent_tasks.snapshot()["tasks"][0]
        self.assertEqual(task["failure_limit"], 5)
        self.assertTrue(task["draft"])
        self.assertFalse(task["enabled"])
        self.assertFalse(task["queued"])
        page = agents.render_agents(self.state, panel._PAGE_STYLE, {"view": "tasks"})
        self.assertIn('>Draft</span>', page)
        self.assertIn('<dt>Schedule</dt><dd>Every 24 hours</dd>', page)
        self.assertIn("Start schedule</button>", page)

    def test_custom_schedule_form_edit_copy_and_reuse_preserve_interval(self) -> None:
        values = {"csrf": self.state.csrf_token, "title": "Six-hour checkup", "prompt": "Inspect",
                  "directory": self.temporary.name, "mode": "inspect", "interval": "custom",
                  "repeat_minutes": "360", "submit": "schedule"}
        handler = self.handler("/actions/agent-task/save", values)
        with patch.object(tasks, "execute_prompt") as execute:
            handler.do_POST()
        execute.assert_not_called()
        handler.send_response.assert_called_with(303)
        task = self.state.agent_tasks.snapshot()["tasks"][0]
        self.assertTrue(task["enabled"])
        for action in ("edit", "copy"):
            page = agents.render_agents(self.state, panel._PAGE_STYLE, {action: task["id"]})
            self.assertIn('<option value="custom" selected>', page)
            self.assertIn('name="repeat_minutes" min="1" max="43200" step="1" value="360"', page)
        self.state.agent_tasks.action(task["id"], "run")
        with patch.object(tasks, "execute_prompt", return_value={"status": "completed", "output": "", "message": "Done"}):
            self.state.agent_tasks.tick()
        run = self.state.agent_tasks.snapshot()["runs"][0]
        page = agents.render_agents(self.state, panel._PAGE_STYLE, {"reuse": run["id"]})
        self.assertIn('<option value="once" selected>', page)
        self.assertIn('value="360"', page)
        handler = self.handler("/actions/agent-task/save", {**values, "repeat_minutes": "<script>", "submit": "draft"})
        handler.do_POST()
        self.assertEqual(handler._send.call_args.args[0].value, 422)
        self.assertIn("&lt;script&gt;", handler._send.call_args.args[1])
        self.assertEqual(len(self.state.agent_tasks.snapshot()["tasks"]), 1)

    def test_persistent_goal_form_accepts_full_unicode_prompt_and_criteria(self) -> None:
        values = {"csrf": self.state.csrf_token, "id": "", "title": "Bounded goal", "prompt": "é" * 2000,
                  "directory": str(self.project), "mode": "workspace", "interval": "once", "submit": "draft",
                  "model": "", "custom_model": "", "effort": "", "timeout_minutes": "30",
                  "web_search": "disabled", "failure_limit": "3", "repeat_minutes": "60",
                  "persistence": "checkpoint", "workspace": "directory", "continue_until_done": "1",
                  "completion_criteria": "é" * 2000, "continuation_minutes": "5", "max_runs": "3",
                  "deadline_at": "", "token_budget": "0", "daily_limit": "0", "backoff_minutes": "10",
                  "history_limit": "100"}
        self.assertGreater(len(urllib.parse.urlencode(values).encode()), 16 * 1024)
        self.assertGreater(len(values), 18)
        handler = self.handler("/actions/agent-task/save", values)
        with patch.object(tasks, "execute_prompt") as execute:
            handler.do_POST()
        execute.assert_not_called()
        handler.send_response.assert_called_with(303)
        task = self.state.agent_tasks.snapshot()["tasks"][0]
        self.assertTrue(task["draft"])
        self.assertTrue(task["continue_until_done"])
        self.assertEqual(task["max_runs"], 3)
        self.assertEqual(task["completion_criteria"], values["completion_criteria"])

    def test_panel_hides_prompt_controls_and_rejects_posts_without_codex(self) -> None:
        values = {"csrf": self.state.csrf_token, "title": "Prepare", "prompt": "Inspect later",
                  "directory": self.temporary.name, "mode": "inspect", "interval": "once", "submit": "draft"}
        with patch.object(tasks, "_tool_path", return_value=None), patch.object(agents, "_tool_path", return_value=None), patch.object(self.state, "features", return_value=PanelFeatures(t3=True)):
            page = agents.render_agents(self.state, panel._PAGE_STYLE, {"view": "diagnostics"})
            self.assertNotIn('class="agent-form"', page)
            self.assertIn('action="/actions/agent-diagnostics"', page)
            denied = self.handler("/actions/agent-task/save", {**values, "csrf": "wrong"})
            denied.do_POST()
            self.assertEqual(denied._send.call_args.args[0].value, 404)
            handler = self.handler("/actions/agent-task/save", values)
            handler.do_POST()
            self.assertEqual(handler._send.call_args.args[0].value, 404)
        self.assertEqual(len(self.state.agent_tasks.snapshot()["tasks"]), 0)

    def test_duplicate_and_reuse_links_prefill_reviewable_settings_without_mutation(self) -> None:
        settings = {"title": "Review <repo>", "prompt": "Original <prompt>", "directory": str(self.project),
                    "mode": "workspace", "interval": "weekly", "network": True, "temporary_files": True,
                    "model": "historical-model", "effort": "high", "timeout_minutes": 120, "web_search": "cached", "failure_limit": 5}
        identifier = self.state.agent_tasks.create(settings, run_now=True)
        with patch.object(tasks, "execute_prompt", return_value={"status": "completed", "output": "", "message": "Done"}):
            self.state.agent_tasks.tick()
        run = self.state.agent_tasks.snapshot()["runs"][0]
        self.state.agent_tasks.update(identifier, {**settings, "prompt": "Edited prompt", "model": "current-model"})
        before = self.state.agent_tasks.snapshot()
        for name, source, expected_prompt, expected_model, interval in (
            ("copy", identifier, "Edited prompt", "current-model", "weekly"),
            ("reuse", run["id"], "Original &lt;prompt&gt;", "historical-model", "once"),
        ):
            with self.subTest(name=name), patch.object(tasks, "execute_prompt") as execute:
                query = agents.parse_agent_query(f"{name}={source}")
                page = agents.render_agents(self.state, panel._PAGE_STYLE, query)
            execute.assert_not_called()
            self.assertIn('name="id" value=""', page)
            self.assertIn(expected_prompt, page)
            self.assertIn(f'<option value="{expected_model}" selected>', page)
            self.assertIn(f'<option value="{interval}" selected>', page)
            self.assertIn('value="120"', page)
            self.assertIn('name="failure_limit" min="0" max="10" step="1" value="5"', page)
            self.assertIn('value="draft">Save draft', page)
            self.assertNotIn("Save changes</button>", page)
            self.assertEqual(self.state.agent_tasks.snapshot(), before)
        self.state.agent_tasks.action(identifier, "delete")
        page = agents.render_agents(self.state, panel._PAGE_STYLE, {"reuse": run["id"]})
        self.assertIn("Original &lt;prompt&gt;", page)

    def test_missing_copy_or_history_source_is_reported_without_creating_a_task(self) -> None:
        for name in ("copy", "reuse"):
            with self.subTest(name=name):
                page = agents.render_agents(self.state, panel._PAGE_STYLE, {name: "a" * 32})
                self.assertIn("source task or run is no longer available", page)
                self.assertIn('name="id" value=""', page)
                self.assertIn('name="title" value=""', page)
                self.assertEqual(self.state.agent_tasks.snapshot()["tasks"], [])

    def test_summary_shows_outcomes_runtime_exit_codes_and_automatic_pause(self) -> None:
        settings = {"title": "Review", "prompt": "Inspect", "directory": self.temporary.name,
                    "mode": "inspect", "interval": "daily", "failure_limit": 1}
        identifier = self.state.agent_tasks.create(settings, run_now=True, now=100)
        with patch.object(tasks.time, "monotonic", side_effect=(10, 135)), patch.object(
            tasks, "execute_prompt", return_value={"status": "failed", "output": "", "message": "password=private-value", "exit_code": 2},
        ):
            self.state.agent_tasks.tick(now=100)
        page = agents.render_agents(self.state, panel._PAGE_STYLE, {})
        self.assertIn("0 drafts · 1 paused after failures", page)
        self.assertIn("1 failed or interrupted · 0 cancelled · 1 finished run", page)
        self.assertNotIn("private-value", page)
        history = agents.render_agents(self.state, panel._PAGE_STYLE, {"view": "history"})
        self.assertIn("2m 05s duration · exit code 2", history)
        page = agents.render_agents(self.state, panel._PAGE_STYLE, {"view": "tasks"})
        self.assertIn('>Auto-paused</span>', page)
        self.assertIn('<dt>Schedule</dt><dd>Every 24 hours</dd>', page)
        self.assertIn("1 consecutive failure · pause at 1", page)
        self.assertIn("Run once keeps the schedule paused", page)
        self.assertIn("Resume clears the failure count", page)
        self.assertIn(f'href="/agents?copy={identifier}"', page)
        self.assertIn("Reuse run settings", history)
        self.assertNotIn("private-value", page)

    def test_dashboard_activity_uses_saved_state_without_collecting_or_showing_prompts(self) -> None:
        settings = {"title": "Review <host>", "prompt": "private-prompt-marker", "directory": self.temporary.name,
                    "mode": "inspect", "interval": "daily", "failure_limit": 1}
        self.state.agent_tasks.create(settings, run_now=True, now=100)
        with patch.object(tasks, "execute_prompt", return_value={"status": "failed", "output": "private-output-marker", "message": "Failed"}):
            self.state.agent_tasks.tick(now=100)
        self.state.agent_tasks.create({**settings, "title": "Draft"}, run_now=False, draft=True)
        self.state.agent_tasks.create({**settings, "title": "Running <check>", "interval": "custom", "repeat_minutes": 360}, run_now=True, now=100)
        self.state.agent_tasks.create({**settings, "title": "Queued", "interval": "once"}, run_now=True)

        def inspect_running(*_args: object) -> dict[str, str]:
            with (
                patch.object(agents.time, "time", return_value=225),
                patch.object(panel, "discover_basaltwater_web_services", return_value=[]),
                patch.object(panel, "discover_certificate_trust", return_value=None),
                patch.object(panel, "collect_system_overview", return_value=[]),
                patch.object(self.state, "audit_snapshot", return_value={"status": "ok", "events": []}),
                patch.object(self.state, "service_health") as health,
                patch.object(self.state.agent_diagnostics, "trigger") as checks,
                patch.object(tasks.subprocess, "Popen") as spawn,
            ):
                page = panel.render_page(self.state)
            health.assert_not_called()
            checks.assert_not_called()
            spawn.assert_not_called()
            self.assertIn("Agent activity", page)
            self.assertIn("1 running", page)
            self.assertIn("1 queued", page)
            self.assertIn("1 repeating", page)
            self.assertIn("1 draft · 4 saved tasks", page)
            self.assertIn("1 auto-paused", page)
            self.assertIn("1 saved task last failed or interrupted", page)
            self.assertIn("Review &lt;host&gt;", page)
            self.assertIn("Running: Running &lt;check&gt;", page)
            self.assertIn("2m 05s elapsed · 27m 55s remaining", page)
            self.assertIn("Next scheduled: Running &lt;check&gt;", page)
            self.assertNotIn("private-prompt-marker", page)
            self.assertNotIn("private-output-marker", page)
            self.assertNotIn('http-equiv="refresh"', page)
            screen = agents.render_agents(self.state, panel._PAGE_STYLE, {"view": "history"})
            for run in self.state.agent_tasks.snapshot()["runs"]:
                self.assertIn(f'href="/agents?run={run["id"]}#run-{run["id"]}"', page)
                self.assertIn(f'id="run-{run["id"]}"', screen)
            return {"status": "completed", "output": "", "message": "Done"}
        with patch.object(tasks, "execute_prompt", side_effect=inspect_running):
            self.state.agent_tasks.tick(now=100)

    def test_dashboard_unavailable_and_scheduler_failure_are_explicit(self) -> None:
        with patch.object(self.state.agent_tasks, "snapshot", side_effect=RuntimeError("private-storage-path")):
            page = agents.render_agent_activity(self.state)
        self.assertIn("Agent activity is unavailable", page)
        self.assertNotIn("private-storage-path", page)
        self.assertNotIn("Idle", page)
        self.state.agent_tasks.error = "Scheduler stopped"
        page = agents.render_agent_activity(self.state)
        self.assertIn("Scheduler needs attention", page)
        self.assertIn("saved counts do not prove it is executing work", page)

    def test_agent_dashboard_summarizes_saved_maintenance_and_inbox_without_running_checks(self) -> None:
        AgentInbox(self.temporary.name).send("worker", "operator", "password=private-value <feedback>")
        records = {"reports": [{"checked_at": "2026-02-03T04:05:06+00:00", "issues": [{"severity": "warning"}]}]}
        with (
            patch.object(self.state, "features", return_value=PanelFeatures(tools=frozenset({"codex"}), maintenance=True)),
            patch.object(maintenance, "load_policy", return_value={**MAINTENANCE_DEFAULTS, "security": True, "routines": True}),
            patch.object(maintenance, "load_reports", return_value=records),
            patch.object(maintenance, "request_check") as maintenance_check,
            patch.object(self.state.agent_diagnostics, "trigger") as readiness,
            patch.object(tasks, "execute_prompt") as execute,
        ):
            page = agents.render_agents(self.state, panel._PAGE_STYLE, {})
        maintenance_check.assert_not_called()
        readiness.assert_not_called()
        execute.assert_not_called()
        self.assertIn('<time data-local-time datetime="2026-02-03T04:05:06+00:00"', page)
        self.assertIn("</time> · 1 finding</p>", page)
        self.assertIn("1 unread message</strong>", page)
        self.assertIn("Start your first task", page)
        self.assertIn('href="/agents?view=templates"', page)
        self.assertNotIn('aria-label="Agent workflow summary"', page)
        self.assertIn("&lt;feedback&gt;", page)
        self.assertNotIn("private-value", page)
        self.assertIn("Automatic host checks off · security audits off · housekeeping off", page)
        self.assertIn('value="run">Check once now</button>', page)
        for detailed in ('class="agent-form"', 'id="agent-history-heading"', 'id="maintenance-settings-form"',
                         'action="/actions/agent-diagnostics"'):
            self.assertNotIn(detailed, page)

    def test_agent_dashboard_respects_feature_gates_and_storage_permission_failures(self) -> None:
        with patch.object(maintenance, "load_policy") as load_policy, patch.object(AgentInbox, "list", return_value=[]) as inbox:
            with (patch.object(self.state, "features", return_value=PanelFeatures(t3=True)),
                  patch.object(self.state.agent_tasks, "snapshot") as snapshot):
                page = agents.render_agents(self.state, panel._PAGE_STYLE, {})
                self.assertEqual(page, agents.render_agents(self.state, panel._PAGE_STYLE, {"view": "dashboard"}))
            snapshot.assert_not_called()
            self.assertIn("Coding workspace", page)
            for unavailable in ("Work queue", "Recent runs", "Manage T3 updates", "?view=tasks", "?view=history"):
                self.assertNotIn(unavailable, page)
            load_policy.assert_not_called()
            self.assertNotIn('action="/actions/maintenance-agent"', page)
            self.assertNotIn('href="/agents?view=new"', page)
            with patch.object(self.state, "features", return_value=PanelFeatures()):
                agents.render_agents(self.state, panel._PAGE_STYLE, {})
            self.assertEqual(inbox.call_count, 2)
        with (
            patch.object(self.state, "features", return_value=PanelFeatures(tools=frozenset({"codex"}), maintenance=True)),
            patch.object(self.state.agent_tasks, "snapshot", side_effect=PermissionError("Unreadable <tasks>")),
            patch.object(maintenance, "load_policy", side_effect=PermissionError("private-policy")),
            patch.object(AgentInbox, "list", side_effect=PermissionError("private-inbox")),
        ):
            page = agents.render_agents(self.state, panel._PAGE_STYLE, {})
        self.assertIn("Unreadable &lt;tasks&gt;", page)
        self.assertIn("Retry task storage", page)
        self.assertNotIn("No saved tasks need review", page)
        self.assertNotIn("No runs recorded", page)
        self.assertIn("Maintenance state unavailable", page)
        self.assertIn("Inbox state unavailable", page)
        self.assertNotIn('aria-label="Agent workflow summary"', page)
        self.assertNotIn("private-policy", page)
        self.assertNotIn("private-inbox", page)

    def test_dashboard_attention_counts_latest_saved_task_outcomes(self) -> None:
        settings = {"title": "Review", "prompt": "Inspect", "directory": self.temporary.name,
                    "mode": "inspect", "interval": "once"}
        identifier = self.state.agent_tasks.create(settings, run_now=True)
        for status in ("failed", "completed"):
            with patch.object(tasks, "execute_prompt", return_value={"status": status, "output": "", "message": status}):
                self.state.agent_tasks.tick()
            page = agents.render_agent_activity(self.state)
            self.assertIn('1 saved task last failed or interrupted' if status == "failed" else '0 saved tasks last failed or interrupted', page)
            if status == "failed":
                self.state.agent_tasks.action(identifier, "run")
        self.state.agent_tasks.action(identifier, "delete")
        page = agents.render_agent_activity(self.state)
        self.assertIn("0 saved tasks last failed or interrupted", page)
        self.assertIn("Review latest run", page)

    def test_run_link_opens_only_selected_history_and_reports_evicted_records(self) -> None:
        identifier = self.state.agent_tasks.create({"title": "Review", "prompt": "Inspect", "directory": self.temporary.name,
                                                   "mode": "inspect", "interval": "once"}, run_now=True)
        with patch.object(tasks, "execute_prompt", return_value={"status": "completed", "output": "Report", "message": "Done"}):
            self.state.agent_tasks.tick()
            self.state.agent_tasks.action(identifier, "run")
            self.state.agent_tasks.tick()
        records = self.state.agent_tasks.snapshot()
        selected = records["runs"][0]["id"]
        with patch.object(tasks, "execute_prompt") as execute:
            page = agents.render_agents(self.state, panel._PAGE_STYLE, agents.parse_agent_query(f"run={selected}"))
        execute.assert_not_called()
        self.assertEqual(self.state.agent_tasks.snapshot(), records)
        self.assertIn(f'id="run-{selected}" class="agent-panel agent-run" open', page)
        self.assertNotIn(f'id="run-{records["runs"][1]["id"]}" class="agent-panel agent-run" open', page)
        self.assertNotIn('class="agent-form"', page)
        self.assertNotIn('id="agent-tasks-heading"', page)
        self.assertIn('href="/agents?view=history" aria-current="page"', page)
        page = agents.render_agents(self.state, panel._PAGE_STYLE, {"run": "a" * 32})
        self.assertIn("no longer in retained history", page)

    def test_follow_up_block_redirects_to_retained_receipt_after_hot_history_eviction(self) -> None:
        proposal = {
            "title": "Restart the approved service",
            "reason": "The service check needs one separately approved restart.",
            "prompt": "Verify the service after its approved restart.",
            "directory": str(self.project),
            "mode": "workspace",
            "workspace": "existing",
            "network": False,
            "temporary_files": False,
            "writable_directories": [],
            "operator_requirements": [],
            "service_restarts": ["example.service"],
            "storage_operation": "none",
        }
        source_task_id = self.state.agent_tasks.create({
            "title": "Inspect service",
            "prompt": "Inspect service state without changing it.",
            "directory": self.home,
            "mode": "inspect",
            "interval": "once",
            "history_limit": 1,
        }, run_now=True)
        with patch.object(tasks, "MAX_RUNS", 1), patch.object(tasks, "execute_prompt", return_value={
            "status": "completed", "outcome": "blocked", "message": "Approval required", "output": "",
            "follow_up": proposal,
        }):
            self.assertTrue(self.state.agent_tasks.tick())
        source_run_id = self.state.agent_tasks.snapshot()["runs"][0]["id"]
        request_id = "d" * 32
        request_form = self.handler("/actions/agent-task", {
            "csrf": self.state.csrf_token, "id": source_task_id, "run_id": source_run_id,
            "action": "follow-up-privilege",
        })
        with patch("lib.agent_task_followups.load_policy", return_value={"services": {}}), patch(
            "lib.agent_task_followups.exchange", return_value={"id": request_id, "state": "pending"},
        ) as broker:
            request_form.do_POST()
        self.assertEqual(request_form._send.call_args.args[0].value, 200, request_form._send.call_args.args[1])
        broker.assert_called_once()

        self.state.agent_tasks.action(source_task_id, "run")
        with patch.object(tasks, "MAX_RUNS", 1), patch.object(tasks, "execute_prompt", return_value={
            "status": "completed", "message": "A newer result", "output": "",
        }):
            self.assertTrue(self.state.agent_tasks.tick())
        dashboard = agents.render_agents(self.state, "", {})
        attention = dashboard.split("Needs attention</h2>")[1].split("</section>")[0]
        self.assertIn(proposal["reason"], attention)
        self.assertNotIn("A newer result", attention)

        later_task_id = self.state.agent_tasks.create({
            "title": "Later task", "prompt": "Inspect current state.", "directory": self.home,
            "mode": "inspect", "interval": "once", "history_limit": 1,
        }, run_now=True)
        with patch.object(tasks, "MAX_RUNS", 1), patch.object(tasks, "execute_prompt", return_value={
            "status": "completed", "message": "Done", "output": "",
        }):
            self.assertTrue(self.state.agent_tasks.tick())
        snapshot = self.state.agent_tasks.snapshot()
        self.assertEqual([run["task"]["id"] for run in snapshot["runs"]], [later_task_id])
        self.assertEqual(self.state.agent_tasks.contexts.receipt(source_task_id, source_run_id)["id"], source_run_id)
        with patch("lib.agent_task_followups.exchange") as exchange:
            dashboard = agents.render_agents(self.state, "", {})
            page = agents.render_agents(self.state, "", {"view": "tasks"})
        exchange.assert_not_called()
        self.assertIn(f'href="/agents?view=tasks#task-{source_task_id}"', dashboard)
        self.assertIn(proposal["reason"], dashboard)
        self.assertIn(f'href="/agents?receipt={source_task_id}.{source_run_id}">Review source evidence', page)
        self.assertIn("Check approval and launch", page)
        self.assertIn("last saved check", page)
        self.assertEqual(self.state.agent_tasks.snapshot(), snapshot)

        block_form = self.handler("/actions/agent-task", {
            "csrf": self.state.csrf_token, "id": source_task_id, "run_id": source_run_id,
            "action": "follow-up-block",
        })
        with patch("lib.agent_task_followups.load_policy", return_value={"services": {}}), patch(
            "lib.agent_task_followups.exchange", side_effect=[OSError("cancel unavailable"), OSError("status unavailable")],
        ) as broker:
            block_form.do_POST()
        self.assertEqual(broker.call_args_list[0].args[0], {"action": "cancel", "id": request_id})
        self.assertEqual(broker.call_args_list[1].args[0], {"action": "status", "id": request_id})
        block_form.send_response.assert_called_once_with(303)
        block_form.send_header.assert_any_call("Location", f"/agents?receipt={source_task_id}.{source_run_id}")

        receipt_page = self.handler(f"/agents?receipt={source_task_id}.{source_run_id}", "")
        receipt_page.do_GET()
        self.assertEqual(receipt_page._send.call_args.args[0].value, 200)
        page = receipt_page._send.call_args.args[1]
        self.assertIn("Retained run receipt", page)
        self.assertIn("Follow-up blocked by the operator", page)
        self.assertIn("Retry service cancellation", page)
        self.assertNotIn("This run is no longer in retained history", page)
        self.assertEqual(self.state.agent_tasks.contexts.receipt(source_task_id, source_run_id)["follow_up"], proposal)
        self.assertEqual(len([task for task in self.state.agent_tasks.snapshot()["tasks"]
                              if task.get("source_run_id") == source_run_id]), 0)

    def test_reviewed_follow_up_submission_redirects_to_source_receipt(self) -> None:
        proposal = {
            "title": "Verify the service",
            "reason": "The restricted check needs a reviewed workspace task.",
            "prompt": "Verify the service state and report evidence.",
            "directory": str(self.project),
            "mode": "workspace",
            "workspace": "existing",
            "network": False,
            "temporary_files": False,
            "writable_directories": [],
            "operator_requirements": [],
            "service_restarts": [],
            "storage_operation": "none",
        }
        source_task_id = self.state.agent_tasks.create({
            "title": "Inspect service", "prompt": "Inspect without changing it.",
            "directory": self.home, "mode": "inspect", "interval": "once",
        }, run_now=True)
        with patch.object(tasks, "execute_prompt", return_value={
            "status": "completed", "outcome": "blocked", "message": "Access restricted", "output": "",
            "follow_up": proposal,
        }):
            self.state.agent_tasks.tick()
        source_run_id = self.state.agent_tasks.snapshot()["runs"][0]["id"]
        handler = self.handler("/actions/agent-task/save", {
            "csrf": self.state.csrf_token,
            "id": "",
            "title": proposal["title"],
            "prompt": "Review the retained evidence, then verify the service state and report evidence.",
            "directory": str(self.project),
            "mode": "workspace",
            "interval": "once",
            "workspace": "existing",
            "source_task_id": source_task_id,
            "source_run_id": source_run_id,
            "submit": "run",
        })
        with patch.object(tasks, "execute_prompt") as execute:
            handler.do_POST()
        execute.assert_not_called()
        handler.send_response.assert_called_once_with(303)
        handler.send_header.assert_any_call("Location", f"/agents?receipt={source_task_id}.{source_run_id}")
        child = self.state.agent_tasks.snapshot()["tasks"][-1]
        self.assertEqual(child["source_task_id"], source_task_id)
        self.assertEqual(child["source_run_id"], source_run_id)
        self.assertTrue(child["queued"])

    def test_service_approval_error_keeps_reviewed_follow_up_form(self) -> None:
        proposal = {
            "title": "Verify the restarted service",
            "reason": "A separately approved restart is needed first.",
            "prompt": "Verify the service state and report evidence.",
            "directory": str(self.project),
            "mode": "workspace",
            "workspace": "existing",
            "network": False,
            "temporary_files": False,
            "writable_directories": [],
            "operator_requirements": [],
            "service_restarts": ["example.service"],
            "storage_operation": "none",
        }
        source_task_id = self.state.agent_tasks.create({
            "title": "Inspect service", "prompt": "Inspect without changing it.",
            "directory": self.home, "mode": "inspect", "interval": "once",
        }, run_now=True)
        with patch.object(tasks, "execute_prompt", return_value={
            "status": "completed", "outcome": "blocked", "message": "Access restricted", "output": "",
            "follow_up": proposal,
        }):
            self.state.agent_tasks.tick()
        source_run_id = self.state.agent_tasks.snapshot()["runs"][0]["id"]
        submitted_prompt = "Review the retained receipt before verifying the restarted service."
        handler = self.handler("/actions/agent-task/save", {
            "csrf": self.state.csrf_token,
            "id": "",
            "title": proposal["title"],
            "prompt": submitted_prompt,
            "directory": str(self.project),
            "mode": "workspace",
            "interval": "once",
            "workspace": "existing",
            "service_restarts": "example.service",
            "source_task_id": source_task_id,
            "source_run_id": source_run_id,
            "submit": "run",
        })
        with patch("lib.agent_task_followups.load_policy", return_value={"services": {}}), patch(
            "lib.agent_task_followups.exchange", side_effect=OSError("broker unavailable"),
        ):
            handler.do_POST()
        status, page = handler._send.call_args.args[:2]
        self.assertEqual(status.value, 503)
        self.assertIn("The service request submission was not confirmed (broker unavailable)", page)
        self.assertIn(submitted_prompt, page)
        self.assertIn(f'name="source_task_id" value="{source_task_id}"', page)
        self.assertIn(f'name="source_run_id" value="{source_run_id}"', page)
        self.assertEqual(len(self.state.agent_tasks.snapshot()["tasks"]), 1)

    def test_task_and_history_filters_are_scoped_and_bookmarkable(self) -> None:
        manager = self.state.agent_tasks
        settings = {"title": "Daily inspection", "prompt": "Inspect", "directory": self.temporary.name,
                    "mode": "inspect", "interval": "daily"}
        manager.create(settings, run_now=True, now=100)
        manager.create({**settings, "title": "Unfinished draft"}, run_now=False, draft=True)

        def render(query: str) -> str:
            return agents.render_agents(self.state, panel._PAGE_STYLE, agents.parse_agent_query(query))

        page = render("view=tasks&filter=draft")
        self.assertIn("Unfinished draft", page)
        self.assertNotIn("Daily inspection", page)
        self.assertIn('href="/agents?view=tasks&amp;filter=draft">Refresh status', page)
        self.assertIn("Daily inspection", render("view=tasks&filter=queued"))
        with patch.object(tasks, "execute_prompt", return_value={"status": "failed", "output": "", "message": "Failure"}):
            manager.tick(now=101)
        self.assertIn("Daily inspection", render("view=history&filter=issues"))
        self.assertIn("No runs match", render("view=history&filter=completed"))
        snapshot = manager.snapshot()
        with patch.object(manager, "snapshot", return_value=snapshot):
            for outcome, group in (("blocked", "issues"), ("waiting", "waiting"), ("progress", "progress")):
                snapshot["runs"][0].update(status="completed", outcome=outcome)
                self.assertIn("Daily inspection", render("view=history&filter=" + group))
                self.assertIn("No runs match", render("view=history&filter=completed"))
        for bad in ("view=history&filter=draft", "view=tasks&filter=paused&filter=queued", "view=new&filter=all"):
            with self.assertRaises(ValueError):
                agents.parse_agent_query(bad)

    def test_composer_tasks_and_dashboard_are_separate(self) -> None:
        identifier = self.state.agent_tasks.create({"title": "Draft", "prompt": "Inspect", "directory": self.temporary.name,
                                                   "mode": "inspect", "interval": "once"}, run_now=False, draft=True)
        for query in ({"template": "backups"}, {"edit": identifier}, {"copy": identifier}):
            with self.subTest(query=query):
                page = agents.render_agents(self.state, panel._PAGE_STYLE, query)
                self.assertIn('class="agent-form"', page)
                self.assertNotIn('id="agent-tasks-heading"', page)
                self.assertNotIn('id="agent-history-heading"', page)
        page = agents.render_agents(self.state, panel._PAGE_STYLE, {"view": "tasks"})
        self.assertIn('id="agent-tasks-heading"', page)
        self.assertNotIn('class="agent-form"', page)
        dashboard = agents.render_agents(self.state, panel._PAGE_STYLE, {})
        self.assertIn("Agents dashboard", dashboard)
        self.assertIn('href="/agents?view=tasks"', dashboard)
        self.assertNotIn('id="agent-tasks-heading"', dashboard)

    def test_active_run_timing_and_remaining_cap_are_snapshots_not_auto_reload(self) -> None:
        settings = {"title": "Long review", "prompt": "Inspect", "directory": self.temporary.name,
                    "mode": "inspect", "interval": "daily", "timeout_minutes": 10}
        manager = self.state.agent_tasks
        identifier = manager.create(settings, run_now=True, now=100)
        with patch.object(tasks, "execute_prompt", return_value={"status": "running", "output": "", "message": "Running"}):
            manager.tick(now=100)
        snapshot = manager.snapshot()
        run = snapshot["runs"][0]
        run["finished_at"] = None
        with patch.object(manager, "snapshot", return_value=snapshot), patch.object(agents.time, "time", return_value=225):
            page = agents.render_agents(self.state, panel._PAGE_STYLE, {"view": "tasks"})
            self.assertIn('<span data-active-state>Running</span>: Long review', page)
            self.assertIn(f'hidden data-run-report href="/agents?run={run["id"]}#run-{run["id"]}"', page)
            self.assertIn("2m 05s elapsed · 7m 55s remaining at page load", page)
            self.assertIn("1 running", page)
            self.assertNotIn('http-equiv="refresh"', page)
            run["task"]["deadline_at"] = 250
            snapshot["tasks"][0]["cancel_requested"] = True
            for query in ({}, {"view": "tasks"}, {"run": run["id"]}):
                with self.subTest(query=query):
                    page = agents.render_agents(self.state, panel._PAGE_STYLE, query)
                    self.assertIn("Cancellation requested", page)
                    self.assertIn("25s remaining at page load", page)
                    self.assertIn(f'href="/agents?view=tasks#task-{identifier}"', page)
                    self.assertNotIn("Finished —", page)
            self.assertIn("25s remaining at page load", agents.render_agent_activity(self.state))
            run["task"]["deadline_at"] = 220
            page = agents.render_agents(self.state, panel._PAGE_STYLE, {"run": run["id"]})
            self.assertIn("deadline reached", page)
            self.assertIn("awaiting final status", page)

    def test_queue_distinguishes_immediate_deferred_and_event_work(self) -> None:
        manager = self.state.agent_tasks
        settings = {"title": "Timed", "prompt": "Inspect", "directory": self.home,
                    "mode": "inspect", "interval": "daily", "daily_limit": 1}
        identifier = manager.create(settings, run_now=True, now=100)
        manager.create({**settings, "title": "Event", "interval": "event"}, run_now=False)
        with (patch.object(agents.time, "time", return_value=200),
              patch.object(agents, "worker_status", return_value={"installed": True, "running": False}),
              patch.object(tasks, "execute_prompt", return_value={"status": "completed", "output": "", "message": "Done"}) as execute):
            page = agents.render_agents(self.state, "", {"view": "tasks"})
            self.assertIn("Waiting in queue", page)
            self.assertIn("Waiting for an external event", page)
            self.assertIn("Check the worker service", page)
            manager.tick(now=100)
            manager.action(identifier, "run")
            manager.tick(now=200)
            page = agents.render_agents(self.state, "", {"view": "tasks"})
            self.assertIn("Daily limit reached", page)
            self.assertIn("1970-01-02 00:00 UTC", page)
            self.assertIn("Cancel queued run</button>", page)
            execute.assert_called_once()

    def test_failed_one_time_tasks_stay_visible_and_link_to_retained_evidence(self) -> None:
        manager = self.state.agent_tasks
        settings = {"title": "Check <host>", "prompt": "Inspect", "directory": self.home,
                    "mode": "inspect", "interval": "once"}
        for status, outcome in (("completed", "complete"), ("failed", "blocked"), ("failed", "failed"),
                                ("interrupted", None), ("completed", "waiting")):
            manager.create(settings, run_now=True)
            with patch.object(tasks, "execute_prompt", return_value={
                "status": status, "outcome": outcome, "output": "", "message": "password=private-value",
            }):
                manager.tick()
        before = manager.snapshot()
        with (patch.object(agents, "codex_models", side_effect=AssertionError("Unrelated editor data")),
              patch.object(agents, "_available_templates", side_effect=AssertionError("Unrelated catalog"))):
            dashboard = agents.render_agents(self.state, "", {})
            page = agents.render_agents(self.state, "", {"view": "tasks"})
            with patch.object(manager.contexts, "pending_follow_ups", side_effect=AssertionError("Unrelated receipts")):
                history = agents.render_agents(self.state, "", {"view": "history"})
        visible, archived = page.split('<details class="agent-completed">')
        self.assertIn(before["tasks"][0]["id"], archived)
        self.assertIn("1 completed", dashboard)
        self.assertIn("1 blocked", dashboard)
        self.assertIn("1 waiting", dashboard)
        self.assertIn("No automatic retry", visible)
        self.assertIn("partial changes", visible)
        self.assertIn("<dd>Blocked", visible)
        self.assertIn("missing access", visible)
        for run in before["runs"][1:4]:
            identifier = run["task"]["id"]
            self.assertIn(f'href="/agents?view=tasks#task-{identifier}"', dashboard)
            self.assertIn(f'id="task-{identifier}"', visible)
            self.assertIn(f'href="/agents?receipt={identifier}.{run["id"]}"', history)
        self.assertNotIn("private-value", dashboard + page + history)
        self.assertEqual(manager.snapshot(), before)

    def test_evicted_failure_keeps_a_path_to_the_last_receipt(self) -> None:
        settings = {"title": "Check", "prompt": "Inspect", "directory": self.home,
                    "mode": "inspect", "interval": "once"}
        manager = self.state.agent_tasks
        with patch.object(tasks, "MAX_RUNS", 1), patch.object(tasks, "execute_prompt", side_effect=[
            {"status": "failed", "output": "", "message": "Access failed"},
            {"status": "completed", "output": "", "message": "Done"},
        ]):
            identifier = manager.create(settings, run_now=True)
            manager.tick()
            receipt = identifier + "." + manager.snapshot()["runs"][0]["id"]
            manager.create(settings, run_now=True)
            manager.tick()
        page = agents.render_agents(self.state, "", {"view": "tasks"})
        visible = page.split('<details class="agent-completed">')[0]
        self.assertIn(f'href="/agents?receipt={receipt}"', visible)
        self.assertIn("Outside recent history", visible)
        self.assertIn("Retained run receipt", agents.render_agents(self.state, "", {"receipt": receipt}))

    def test_invalid_csrf_duplicate_fields_and_unknown_actions_do_not_mutate(self) -> None:
        for body, status in (
            ({"csrf": "wrong", "id": "a" * 32, "action": "run"}, 403),
            ({"csrf": "é", "id": "a" * 32, "action": "run"}, 403),
            (f"csrf={self.state.csrf_token}&csrf={self.state.csrf_token}&id={'a' * 32}&action=run", 403),
            ({"csrf": self.state.csrf_token, "id": "a" * 32, "action": "shell"}, 422),
            ({"csrf": self.state.csrf_token, "command": "rm -rf /"}, 400),
        ):
            with self.subTest(body=body):
                handler = self.handler("/actions/agent-task", body)
                handler.do_POST()
                self.assertEqual(handler._send.call_args.args[0].value, status)
        self.assertEqual(self.state.agent_tasks.snapshot()["tasks"], [])

    def test_validation_error_preserves_escaped_prompt_for_correction(self) -> None:
        handler = self.handler("/actions/agent-task/save", {"csrf": self.state.csrf_token, "title": "<test>",
            "prompt": "<script>bad()</script>", "directory": "relative", "mode": "inspect", "interval": "once", "submit": "run"})
        handler.do_POST()
        status, page = handler._send.call_args.args[:2]
        self.assertEqual(status.value, 422)
        self.assertIn("&lt;script&gt;", page)
        self.assertNotIn("<script>", page)
        self.assertNotIn('value="run" disabled', page)
        self.assertEqual(self.state.agent_tasks.snapshot()["tasks"], [])

    def test_settings_form_saves_custom_model_effort_runtime_and_options(self) -> None:
        values = {"csrf": self.state.csrf_token, "title": "Long review", "prompt": "Wait for a backup, then review",
                  "directory": str(self.project), "mode": "workspace", "interval": "daily", "submit": "schedule",
                  "model": "", "custom_model": "custom-model", "effort": "medium", "timeout_minutes": "1440",
                  "web_search": "cached", "network": "1", "session_history": "1", "temporary_files": "1", "id": ""}
        handler = self.handler("/actions/agent-task/save", values)
        handler.do_POST()
        handler.send_response.assert_called_with(303)
        task = self.state.agent_tasks.snapshot()["tasks"][0]
        self.assertEqual(task["timeout_minutes"], 1440)
        self.assertEqual(task["model"], "custom-model")
        self.assertEqual(task["effort"], "medium")
        self.assertTrue(task["network"])
        self.assertTrue(task["session_history"])
        self.assertTrue(task["temporary_files"])
        self.assertEqual(task["web_search"], "cached")
        page = agents.render_agents(self.state, panel._PAGE_STYLE, {"edit": task["id"]})
        self.assertIn('<option value="custom-model" selected>', page)
        self.assertIn('value="1440"', page)
        overview = agents.render_agents(self.state, panel._PAGE_STYLE, {"view": "tasks"})
        self.assertNotIn('class="agent-form"', overview)
        self.assertIn('href="/agents?view=new"', overview)
        self.assertIn("1440 min cap", overview)

    def test_model_dropdown_uses_only_cache_labels_and_keeps_default_available(self) -> None:
        with patch.object(agents, "codex_models", return_value=[{"slug": "test-model", "name": "Test <model>", "efforts": ["low"]}]):
            page = agents.render_agents(self.state, panel._PAGE_STYLE, {"view": "new"})
        self.assertIn('<select name="model">', page)
        self.assertIn('<option value="test-model">Test &lt;model&gt;</option>', page)
        self.assertIn("Configured default", page)
        self.assertIn('name="effort"', page)
        self.assertIn('name="timeout_minutes"', page)

    def test_invalid_runtime_and_checkbox_are_rejected_without_creating_tasks(self) -> None:
        values = {"csrf": self.state.csrf_token, "title": "Review", "prompt": "Inspect host",
                  "directory": self.temporary.name, "mode": "inspect", "interval": "once", "submit": "run"}
        for changes in ({"timeout_minutes": "0"}, {"session_history": "true"}, {"effort": "unlimited"}, {"failure_limit": "11"}):
            with self.subTest(changes=changes):
                handler = self.handler("/actions/agent-task/save", {**values, **changes})
                handler.do_POST()
                self.assertEqual(handler._send.call_args.args[0].value, 422)
        self.assertEqual(self.state.agent_tasks.snapshot()["tasks"], [])

    def test_query_rejects_unsupported_filters_before_rendering(self) -> None:
        for query in ("load=1", "template=no", "edit=../../etc/passwd", "template=repository&template=maintenance",
                      "view=unknown", "view=new&view=templates", "view=new&template=repository",
                      "copy=../task", "reuse=no", "run=../history", f"run={'a' * 32}&run={'a' * 32}", f"copy={'a' * 32}&reuse={'b' * 32}"):
            with self.subTest(query=query), self.assertRaises(ValueError):
                agents.parse_agent_query(query)

    def test_new_task_and_template_views_only_prepare_work(self) -> None:
        before = self.state.agent_tasks.snapshot()
        with patch.object(tasks, "execute_prompt") as execute, patch.object(self.state.agent_diagnostics, "trigger") as checks:
            for view in ("new", "templates"):
                query = agents.parse_agent_query("view=" + view)
                page = agents.render_agents(self.state, panel._PAGE_STYLE, query)
                self.assertIn('aria-label="Agents"', page)
                if view == "new":
                    self.assertIn('class="agent-form"', page)
                    self.assertIn("<h1>New prompt task</h1>", page)
                    self.assertNotIn('href="/agents?view=new"', page)
                else:
                    self.assertIn("<h1>Task templates</h1>", page)
                    self.assertNotIn('href="/agents?view=templates"', page)
                    self.assertNotIn('class="agent-form"', page)
                self.assertEqual(self.state.agent_tasks.snapshot(), before)
        execute.assert_not_called()
        checks.assert_not_called()

    def test_task_list_prioritizes_queue_and_attention_and_links_to_results(self) -> None:
        settings = {"title": "Draft", "prompt": "Inspect", "directory": self.temporary.name,
                    "mode": "inspect", "interval": "once"}
        draft = self.state.agent_tasks.create(settings, run_now=False, draft=True)
        blocked = self.state.agent_tasks.create({**settings, "title": "Blocked", "keep": True}, run_now=True)
        with patch.object(tasks, "execute_prompt", return_value={"status": "completed", "outcome": "blocked", "output": "Report", "message": "Needs access"}):
            self.state.agent_tasks.tick()
        run = self.state.agent_tasks.snapshot()["runs"][0]
        queued = self.state.agent_tasks.create({**settings, "title": "Queued"}, run_now=True)
        page = agents.render_agents(self.state, panel._PAGE_STYLE, {"view": "tasks"})
        positions = [page.index(f'<h3 id="task-{identifier}"') for identifier in (queued, blocked, draft)]
        self.assertEqual(positions, sorted(positions))
        self.assertIn(f'href="/agents?run={run["id"]}#run-{run["id"]}">View latest result', page)
        self.assertIn('<dt>Latest result</dt><dd>Blocked', page)
        self.assertIn('Cancel queued run</button>', page)
        self.assertIn('class="agent-task agent-task-attention"', page)

    def test_readiness_refresh_and_results_distinguish_missing_and_unchecked_tools(self) -> None:
        snapshot = {"status": "running"}
        with (patch.object(self.state.agent_diagnostics, "snapshot", return_value=snapshot),
              patch.object(self.state.agent_diagnostics, "trigger") as trigger):
            page = agents.render_agents(self.state, panel._PAGE_STYLE, {"view": "diagnostics"})
            self.assertIn('href="/agents?view=diagnostics">Refresh status', page)
            self.assertIn('role="status">Checks are running', page)
            self.assertNotIn('action="/actions/agent-diagnostics"', page)
            snapshot.update(status="failed", message="Failed <check>")
            page = agents.render_agents(self.state, panel._PAGE_STYLE, {"view": "diagnostics"})
            self.assertIn('role="alert">Failed &lt;check&gt;', page)
            self.assertIn('action="/actions/agent-diagnostics"', page)
            trigger.assert_not_called()
        snapshot.update(status="loaded", t3=None, checked_at=1, maintenance={"status": "inactive", "active": False},
                        record=None, record_error="", tools=[{"tool": "codex", "installed": False},
                            {"tool": "gh", "installed": True, "credential": None}])
        results = agents._render_diagnostics(snapshot, "fixture", maintenance=False)
        self.assertIn("Codex", results)
        self.assertIn("Not installed", results)
        self.assertIn("GitHub CLI", results)
        self.assertIn("Not checked", results)
        self.assertNotIn("No credential file", results)
        self.assertNotIn("/maintenance-agent", results)

    def test_diagnostics_skip_t3_when_absent_and_do_not_repair_when_present(self) -> None:
        with (
            patch.object(readiness, "inspect_agent_tools", return_value=[]) as tools_check,
            patch.object(readiness, "inspect_agent_maintenance", return_value={"status": "inactive", "active": False}),
            patch.object(readiness, "load_agent_readiness_record", return_value=None),
            patch.object(readiness, "inspect_t3code", return_value={"status": "healthy", "checks": {}}) as t3_check,
        ):
            self.state.agent_diagnostics._collect()
            t3_check.assert_not_called()
            (Path(self.temporary.name) / ".t3/runtime").mkdir(parents=True)
            self.state.agent_diagnostics._collect()
            t3_check.assert_not_called()
            self.enterContext(patch.object(self.state, "features", return_value=PanelFeatures(
                tools=frozenset({"codex", "gh"}), t3=True,
            )))
            self.state.agent_diagnostics._collect()
        self.assertEqual([call.args[0] for call in tools_check.call_args_list], [["codex"], ["codex"], ["codex", "gh"]])
        t3_check.assert_called_once_with(home=self.temporary.name, fix=False)

    def test_state_diagnostics_resolve_features_again_after_selection_changes(self) -> None:
        state = panel.WebPanelState(self.state.manifest, agent_home=self.temporary.name)
        with (
            patch.object(panel, "discover_features", side_effect=[
                PanelFeatures(tools=frozenset({"codex", "gh"}), t3=True),
                PanelFeatures(tools=frozenset({"codex"})),
            ]) as discover,
            patch.object(readiness, "inspect_agent_tools", return_value=[]) as inspect_tools,
            patch.object(readiness, "inspect_t3code", return_value={"status": "healthy", "checks": {}}) as inspect_t3,
            patch.object(readiness, "inspect_agent_maintenance", return_value={"status": "inactive", "active": False}),
            patch.object(readiness, "load_agent_readiness_record", return_value=None),
        ):
            state.agent_diagnostics._collect()
            self.assertIsNotNone(state.agent_diagnostics.snapshot()["t3"])
            state.agent_diagnostics._collect()
        self.assertEqual(discover.call_count, 2)
        self.assertEqual([call.args[0] for call in inspect_tools.call_args_list], [["codex", "gh"], ["codex"]])
        inspect_t3.assert_called_once_with(home=self.temporary.name, fix=False)
        self.assertIsNone(state.agent_diagnostics.snapshot()["t3"])


    def test_history_redacts_common_credentials_and_shows_original_prompt(self) -> None:
        self.state.agent_tasks.create({"title": "Check <host>", "prompt": "Inspect <host>", "directory": self.temporary.name,
                                       "mode": "inspect", "interval": "once", "network": False}, run_now=True)
        with patch.object(tasks, "execute_prompt", return_value={"status": "failed", "message": "Denied", "output": "password=private-value <script>"}):
            self.state.agent_tasks.tick()
        page = agents.render_agents(self.state, panel._PAGE_STYLE, {"view": "history"})
        self.assertNotIn("private-value", page)
        self.assertNotIn("<script>", page)
        self.assertIn("Inspect &lt;host&gt;", page)
        self.assertIn("failed", page)


if __name__ == "__main__":
    unittest.main()
