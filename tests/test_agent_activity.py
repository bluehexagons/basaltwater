"""Restart activity checks against temporary process and T3 database fixtures."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from lib.agent.activity import _one_shot, _t3_work_active, active_agent_workloads
from lib.agent.tasks import codex_command


START = "2026-10-18T10:00:00+00:00"
NOW = "2026-10-18T11:00:00+00:00"
OLD = "2026-10-17T10:00:00+00:00"


class AgentActivityTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.proc = self.root / "proc"
        self.proc.mkdir()
        (self.proc / "stat").write_text("btime 0\n")
        userdata = self.root / "userdata"
        userdata.mkdir()
        self.database = userdata / "statev2.sqlite"
        self.writer = sqlite3.connect(self.database)
        self.addCleanup(self.writer.close)
        self.writer.execute("PRAGMA journal_mode=WAL")
        self.writer.executescript("""
            CREATE TABLE orchestration_v2_projection_runs (
                run_id TEXT PRIMARY KEY, thread_id TEXT, status TEXT, requested_at TEXT);
            CREATE TABLE orchestration_v2_projection_provider_turns (
                provider_turn_id TEXT, thread_id TEXT, node_id TEXT,
                status TEXT, started_at TEXT);
            CREATE TABLE orchestration_v2_projection_runtime_requests (
                thread_id TEXT, node_id TEXT, provider_turn_id TEXT, status TEXT);
            CREATE TABLE orchestration_v2_projection_nodes (
                node_id TEXT, parent_node_id TEXT);
            CREATE TABLE orchestration_v2_projection_subagents (
                subagent_id TEXT, origin TEXT, status TEXT, started_at TEXT,
                completed_at TEXT, child_thread_id TEXT);
            CREATE TABLE orchestration_v2_projection_turn_items (
                type TEXT, status TEXT, updated_at TEXT, run_id TEXT,
                node_id TEXT, payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_provider_threads (
                status TEXT, updated_at TEXT, payload_json TEXT);
        """)

    def process(self, pid, name, args, *, parent=1):
        process = self.proc / str(pid)
        process.mkdir()
        (process / "comm").write_text(name + "\n")
        (process / "stat").write_text(f"{pid} ({name}) S {parent}" + " 0" * 18)
        (process / "cmdline").write_bytes(b"\0".join(os.fsencode(arg) for arg in args) + b"\0")
        (process / "fd").mkdir()
        return process

    def insert(self, table, **values):
        self.writer.execute(
            f"INSERT INTO orchestration_v2_projection_{table} ({','.join(values)}) "
            f"VALUES ({','.join('?' for _ in values)})", tuple(values.values()),
        )
        self.writer.commit()

    def active(self):
        return _t3_work_active(self.database, START, os.getuid())

    def workflow_schema(self):
        self.writer.executescript("""
            CREATE TABLE workflow_runs (run_id TEXT PRIMARY KEY, status TEXT, ended_at TEXT);
            CREATE TABLE workflow_steps (
                run_id TEXT, name TEXT, kind TEXT, status TEXT, started_at TEXT, ended_at TEXT,
                PRIMARY KEY (run_id, name));
            CREATE TABLE cluster_runners (last_heartbeat TEXT);
        """)
        self.writer.execute("INSERT INTO cluster_runners VALUES (?)", (NOW,))

    def test_scheduled_ephemeral_codex_command_is_active_with_global_options(self):
        command = codex_command({
            "mode": "inspect", "model": "example", "effort": "low",
            "web_search": "disabled", "session_history": False,
        }, "/usr/bin/codex")
        self.assertIn("--ephemeral", command)
        self.process(101, "codex", command)
        self.assertEqual(active_agent_workloads(os.getuid(), proc_root=str(self.proc)),
                         ["coding agent task"])

    def test_codex_global_option_values_and_prompts_are_not_subcommands(self):
        for index, arguments in enumerate((
            ["-c", "exec", "app-server"],
            ["--model=exec", "app-server"],
            ["-mexec", "app-server"],
            ["--cloud", "--env", "exec"],
            ["--cloud", "--env=exec"],
            ["--", "exec"],
            ["please review this", "exec"],
        )):
            with self.subTest(arguments=arguments):
                process = self.process(101 + index, "codex", ["codex", *arguments])
                self.assertFalse(_one_shot(process, "codex"))

    def test_codex_exec_alias_and_review_after_options(self):
        for index, subcommand in enumerate(("exec", "e", "review")):
            process = self.process(101 + index, "codex",
                                   ["codex", "-cmodel=example", "--search", subcommand])
            self.assertTrue(_one_shot(process, "codex"))

    def test_codex_cloud_exec_process_counts_as_work(self):
        self.process(101, "codex", ["codex", "exec", "--cloud", "--env", "fixture", "Check"])
        self.assertEqual(active_agent_workloads(os.getuid(), proc_root=str(self.proc)),
                         ["coding agent task"])

    def test_agy_single_prompt_print_mode_counts_as_work(self):
        for index, arguments in enumerate((
            ["-p", "Check"],
            ["--print", "Check"],
            ["--prompt=Check"],
            ["-model", "gemini-4-neon", "-p", "Check", "--output-format", "json"],
            ["--sandbox", "--print=Check", "--input-format=text", "--", "--hub"],
        )):
            with self.subTest(arguments=arguments):
                process = self.process(301 + index, "agy", ["agy", *arguments])
                self.assertTrue(_one_shot(process, "agy"))
        self.assertEqual(active_agent_workloads(os.getuid(), proc_root=str(self.proc)),
                         ["coding agent task"])

    def test_agy_interactive_persistent_and_unclassified_modes_do_not_block(self):
        for index, arguments in enumerate((
            [],
            ["--resume", "conv-1"],
            ["acp", "--gemini-dir", "/tmp/profile"],
            ["acp", "-p", "Check"],
            ["remote-control", "start"],
            ["--hub"],
            ["-p", "Check", "--hub"],
            ["-p", "Check", "--remote-control"],
            ["-p", "Check", "--help"],
            ["-p", "Check", "--input-format", "stream-json"],
            ["--input-format=stream-json", "--output-format=stream-json", "-p", "Check"],
            ["--model", "-p"],
            ["--", "-p", "Check"],
            ["-p"],
            ["--print="],
            ["--unknown-flag", "-p", "Check"],
            ["--model"],
            ["---bad", "-p", "Check"],
        )):
            with self.subTest(arguments=arguments):
                process = self.process(401 + index, "agy", ["agy", *arguments])
                self.assertFalse(_one_shot(process, "agy"))
        server = self.process(500, "t3", ["t3", "serve"])
        (server / "fd/3").symlink_to(self.database)
        self.process(501, "agy", ["agy", "-p", "Check"], parent=500)
        self.assertEqual(active_agent_workloads(os.getuid(), proc_root=str(self.proc)), [])

    def test_unclassified_sessions_do_not_hold_back_a_restart(self):
        for index, arguments in enumerate((["--new-option", "value", "exec"],
                                           ["-c", "x" * 5000, "exec"],
                                           ["--model"])):
            with self.subTest(case=index):
                self.process(101 + index, "codex", ["codex", *arguments])
                self.assertEqual(active_agent_workloads(os.getuid(), proc_root=str(self.proc)), [])
        for index, (name, arguments) in enumerate((("claude", ["claude"]),
                                                   ("claude", ["claude", "--resume"]),
                                                   ("opencode", ["opencode"]))):
            with self.subTest(name=name, arguments=arguments):
                self.process(201 + index, name, arguments)
                self.assertEqual(active_agent_workloads(os.getuid(), proc_root=str(self.proc)), [])

    def test_unreadable_session_does_not_hide_other_work(self):
        unreadable = self.process(101, "codex", ["codex"])
        (unreadable / "cmdline").unlink()
        (unreadable / "cmdline").mkdir()
        self.process(102, "claude", ["claude", "-p", "Check"])
        self.assertEqual(active_agent_workloads(os.getuid(), proc_root=str(self.proc)),
                         ["coding agent task"])

    def test_one_disappearing_rollout_does_not_hide_another_live_turn(self):
        cli = self.process(101, "codex", ["codex", "app-server"])
        sessions = self.root / "sessions"
        sessions.mkdir()
        rollout = sessions / "rollout-current.jsonl"
        rollout.write_text('{"type":"event_msg","payload":{"type":"task_started"}}\n')
        gone = cli / "fd/3"
        live = cli / "fd/4"
        gone.symlink_to(sessions / "rollout-closed.jsonl")
        live.symlink_to(rollout)
        with patch("lib.agent.activity._process_files", return_value=(set(), [gone, live])):
            self.assertEqual(active_agent_workloads(os.getuid(), proc_root=str(self.proc)),
                             ["coding agent turn"])
            (cli / "cmdline").unlink()
            self.assertEqual(active_agent_workloads(os.getuid(), proc_root=str(self.proc)),
                             ["coding agent turn"])
            rollout.write_text('{"type":"event_msg","payload":{"type":"task_complete"}}\n')
            self.assertEqual(active_agent_workloads(os.getuid(), proc_root=str(self.proc)), [])

    def test_malformed_rollout_event_does_not_break_lifecycle_inspection(self):
        cli = self.process(101, "codex", ["codex"])
        sessions = self.root / "sessions"
        sessions.mkdir()
        rollout = sessions / "rollout-current.jsonl"
        (cli / "fd/4").symlink_to(rollout)
        for kind, expected in (("task_started", ["coding agent turn"]), ("turn_aborted", [])):
            rollout.write_text(json.dumps({"type": "event_msg", "payload": {"type": kind}})
                               + '\n{"type":"event_msg","payload":{"type":[]}}\n' + "[" * 2000)
            self.assertEqual(active_agent_workloads(os.getuid(), proc_root=str(self.proc)), expected)

    def test_claude_stream_input_can_stay_connected_between_prompts(self):
        for index, (args, active) in enumerate((
            (["-p", "Check"], True),
            (["--print", "--output-format", "stream-json"], True),
            (["--input-format=text", "--print"], True),
            (["--print", "--input-format", "stream-json"], False),
            (["--input-format=stream-json", "-p"], False),
            (["--", "--print"], False),
        )):
            with self.subTest(args=args):
                process = self.process(101 + index, "claude", ["claude", *args])
                self.assertEqual(_one_shot(process, "claude"), active)

    def test_unrelated_private_descriptors_and_truncated_process_names(self):
        manager = self.process(101, "systemd", ["systemd", "--user"])
        (manager / "fd/3").symlink_to("/dev/null")
        other = self.process(102, "other", ["other"])
        (other / "comm").write_bytes(b"other\xc3\n")
        (other / "stat").write_bytes(b"102 (other\xc3) S 1" + b" 0" * 18)
        with patch.object(Path, "readlink", side_effect=PermissionError):
            self.assertEqual(active_agent_workloads(os.getuid(), proc_root=str(self.proc)), [])
            cli = self.process(103, "codex", ["codex", "exec", "Check"])
            (cli / "fd/3").symlink_to("/dev/null")
            self.assertEqual(active_agent_workloads(os.getuid(), proc_root=str(self.proc)),
                             ["coding agent task"])

    def test_unreadable_server_descriptors_or_process_list_still_defer(self):
        issues = []
        server = self.process(101, "t3", ["t3", "serve"])
        (server / "fd/3").symlink_to(self.database)
        with patch.object(Path, "readlink", side_effect=PermissionError("private detail")):
            self.assertIsNone(active_agent_workloads(
                os.getuid(), proc_root=str(self.proc), on_error=issues.append))
        with patch.object(Path, "iterdir", side_effect=PermissionError("private detail")):
            self.assertIsNone(active_agent_workloads(
                os.getuid(), proc_root=str(self.proc), on_error=issues.append))
        self.assertEqual(issues, ["process descriptors unavailable", "process list unavailable"])

    def test_missing_boot_time_is_not_a_disappearing_server(self):
        server = self.process(101, "t3", ["t3", "serve"])
        (server / "fd/3").symlink_to(self.database)
        (self.proc / "stat").unlink()
        self.assertIsNone(active_agent_workloads(os.getuid(), proc_root=str(self.proc)))

    def test_indexed_history_does_not_exhaust_idle_check_budget(self):
        # Scale down both the history and the progress limit. A table scan
        # runs out of steps even though the recovery indexes have few entries.
        self.writer.executescript("""
            CREATE INDEX recover_runs ON orchestration_v2_projection_runs(status, thread_id)
                WHERE status IN ('queued', 'preparing', 'starting', 'running', 'waiting');
            CREATE INDEX recover_items ON orchestration_v2_projection_turn_items(run_id)
                WHERE type IN ('command_execution', 'dynamic_tool', 'subagent')
                  AND status IN ('pending', 'running', 'waiting');
            CREATE INDEX live_turns ON orchestration_v2_projection_provider_turns(thread_id, node_id)
                WHERE status IN ('starting', 'running', 'waiting');
            WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<5000)
                INSERT INTO orchestration_v2_projection_runs(run_id, status)
                SELECT i, 'completed' FROM n;
            INSERT INTO orchestration_v2_projection_turn_items(run_id, type, status)
                SELECT run_id, 'command_execution', 'completed' FROM orchestration_v2_projection_runs;
            INSERT INTO orchestration_v2_projection_provider_turns(provider_turn_id, status)
                SELECT run_id, 'completed' FROM orchestration_v2_projection_runs;
        """)
        self.insert("runs", run_id="wait", status="waiting", requested_at=NOW)
        self.insert("turn_items", type="command_execution", status="pending", updated_at=NOW)
        with patch("lib.agent.activity._T3_QUERY_BUDGET", 10000):
            self.assertFalse(self.active())
            self.insert("provider_turns", provider_turn_id="current", status="running", started_at=NOW)
            self.assertTrue(self.active())
            self.writer.execute("UPDATE orchestration_v2_projection_provider_turns SET status='waiting' "
                                "WHERE provider_turn_id='current'")
            self.writer.commit()
            self.assertFalse(self.active())
            self.insert("turn_items", type="command_execution", status="running",
                        updated_at=NOW, payload_json="{}")
            self.assertTrue(self.active())
            self.writer.execute("DROP INDEX recover_items")
            self.writer.commit()
            server = self.process(101, "t3", ["t3", "serve"])
            (server / "fd/3").symlink_to(self.database)
            issues = []
            self.assertIsNone(active_agent_workloads(
                os.getuid(), proc_root=str(self.proc), on_error=issues.append))
            self.assertEqual(issues, ["T3 activity query exceeded its limit"])

    def test_native_child_outlives_completed_parent_even_with_parent_request(self):
        self.insert("runs", run_id="run", thread_id="thread", status="completed", requested_at=NOW)
        self.insert("provider_turns", provider_turn_id="turn", thread_id="thread",
                    node_id="root", status="completed", started_at=NOW)
        self.insert("runtime_requests", thread_id="thread", node_id="root",
                    provider_turn_id="turn", status="pending")
        self.insert("subagents", subagent_id="child", origin="provider_native",
                    status="running", started_at=NOW, completed_at=None)
        server = self.process(101, "t3", ["t3", "serve"])
        (server / "fd/3").symlink_to(self.database)
        self.process(102, "codex", ["codex", "app-server"], parent=101)
        self.assertEqual(active_agent_workloads(os.getuid(), proc_root=str(self.proc)),
                         ["T3 agent work"])
        self.writer.execute("UPDATE orchestration_v2_projection_subagents "
                            "SET status='completed', completed_at=?", (NOW,))
        self.writer.commit()
        self.assertEqual(active_agent_workloads(os.getuid(), proc_root=str(self.proc)), [])

    def test_old_terminal_and_unstarted_native_children_do_not_block(self):
        for status, started, completed in (("completed", NOW, NOW), ("running", OLD, None),
                                            ("idle", NOW, None), ("pending", None, None)):
            self.insert("subagents", subagent_id="child", origin="provider_native",
                        status=status, started_at=started, completed_at=completed)
        self.assertFalse(self.active())

    def test_child_waiting_for_human_does_not_block(self):
        self.insert("subagents", subagent_id="child", origin="provider_native",
                    status="waiting", started_at=NOW, completed_at=None,
                    child_thread_id="child-thread")
        self.insert("turn_items", type="subagent", status="waiting", updated_at=NOW,
                    node_id="child", payload_json="{}")
        self.assertTrue(self.active())
        self.insert("nodes", node_id="approval", parent_node_id="tool")
        self.insert("nodes", node_id="tool", parent_node_id="child")
        self.insert("runtime_requests", thread_id="child-thread", node_id="approval",
                    provider_turn_id="child-turn", status="pending")
        self.assertFalse(self.active())
        self.insert("subagents", subagent_id="sibling", origin="provider_native",
                    status="running", started_at=NOW, completed_at=None,
                    child_thread_id="sibling-thread")
        self.assertTrue(self.active())

    def test_child_request_with_separate_root_resolves_by_child_thread(self):
        self.insert("subagents", subagent_id="child", origin="provider_native",
                    status="waiting", started_at=NOW, completed_at=None,
                    child_thread_id="child-thread")
        self.insert("turn_items", type="subagent", status="waiting", updated_at=NOW,
                    node_id="child", payload_json="{}")
        self.insert("nodes", node_id="approval", parent_node_id="child-root")
        self.insert("runtime_requests", thread_id="child-thread", node_id="approval",
                    provider_turn_id="child-turn", status="pending")
        self.assertFalse(self.active())
        self.insert("turn_items", type="subagent", status="running", updated_at=NOW,
                    node_id="sibling", payload_json="{}")
        self.assertTrue(self.active())

    def test_approval_does_not_hide_independent_background_command(self):
        self.insert("nodes", node_id="approval", parent_node_id="waiting-tool")
        self.insert("runtime_requests", thread_id="thread", node_id="approval",
                    provider_turn_id="turn", status="pending")
        self.insert("turn_items", type="command_execution", status="waiting", updated_at=NOW,
                    node_id="waiting-tool", payload_json="{}")
        self.assertFalse(self.active())
        self.insert("turn_items", type="command_execution", status="running", updated_at=NOW,
                    node_id="independent-tool", payload_json="{}")
        self.assertTrue(self.active())

    def test_unrelated_request_does_not_hide_executing_provider_turn(self):
        self.insert("provider_turns", provider_turn_id="turn", thread_id="thread",
                    node_id="child", status="running", started_at=NOW)
        self.insert("runtime_requests", thread_id="thread", node_id="root",
                    provider_turn_id="parent-turn", status="pending")
        self.assertTrue(self.active())
        self.insert("runtime_requests", thread_id="thread", node_id="child",
                    provider_turn_id="turn", status="pending")
        self.assertFalse(self.active())

    def test_background_items_outlive_parent_and_ignore_passive_or_abandoned_work(self):
        self.insert("runs", run_id="run", thread_id="thread", status="completed", requested_at=NOW)
        for kind in ("subagent", "command_execution", "dynamic_tool"):
            with self.subTest(kind=kind):
                self.insert("turn_items", type=kind, status="running", updated_at=NOW,
                            run_id="run", node_id="child", payload_json="{}")
                self.assertTrue(self.active())
                self.writer.execute("DELETE FROM orchestration_v2_projection_turn_items")
        self.insert("runs", run_id="abandoned", thread_id="thread",
                    status="rolled_back", requested_at=NOW)
        for kind, status, timestamp, run_id, payload in (
            ("subagent", "running", OLD, "run", {}),
            ("command_execution", "completed", NOW, "run", {}),
            ("command_execution", "running", NOW, "abandoned", {}),
            ("dynamic_tool", "running", NOW, "run", {"input": {"persistent": True}}),
        ):
            self.insert("turn_items", type=kind, status=status, updated_at=timestamp,
                        run_id=run_id, node_id="child", payload_json=json.dumps(payload))
        self.assertFalse(self.active())

    def test_background_roster_excludes_monitors_and_old_servers(self):
        for timestamp, tasks in ((OLD, [{"kind": "subagent"}]),
                                 (NOW, [{"kind": "monitor"}])):
            self.insert("provider_threads", status="idle", updated_at=timestamp,
                        payload_json=json.dumps({"pendingBackgroundTasks": tasks}))
        self.assertFalse(self.active())
        self.insert("provider_threads", status="idle", updated_at=NOW,
                    payload_json=json.dumps({"pendingBackgroundTasks": [{"kind": "subagent"}]}))
        self.assertTrue(self.active())

    def test_claude_scheduled_jobs_are_idle_between_runs(self):
        job = {"kind": "command", "taskId": "claude-session-cron:job-1"}
        self.insert("provider_threads", status="idle", updated_at=NOW,
                    payload_json=json.dumps({"pendingBackgroundTasks": [job]}))
        self.assertFalse(self.active())
        self.insert("provider_threads", status="idle", updated_at=NOW,
                    payload_json=json.dumps({"pendingBackgroundTasks": [
                        job, {"kind": "command", "taskId": "build"}]}))
        self.assertTrue(self.active())

    def test_a_due_claude_scheduled_job_is_active(self):
        self.insert("provider_threads", status="active", updated_at=NOW,
                    payload_json=json.dumps({"pendingBackgroundTasks": [
                        {"kind": "command", "taskId": "claude-session-cron:job-1"}]}))
        self.insert("runs", run_id="due", thread_id="thread", status="running", requested_at=NOW)
        self.assertTrue(self.active())

    def test_queued_and_human_waiting_runs_are_idle(self):
        self.insert("runs", run_id="queued", thread_id="thread", status="queued", requested_at=NOW)
        self.insert("runs", run_id="waiting", thread_id="other", status="running", requested_at=NOW)
        self.insert("runtime_requests", thread_id="other", node_id="root",
                    provider_turn_id=None, status="pending")
        self.assertFalse(self.active())

    def test_workflow_code_remains_active_during_a_sibling_wait(self):
        self.workflow_schema()
        self.writer.execute("INSERT INTO workflow_runs VALUES ('run', 'waiting', NULL)")
        self.writer.executemany(
            "INSERT INTO workflow_steps VALUES ('run', ?, ?, 'running', ?, NULL)",
            [(kind, kind, NOW) for kind in ("queue", "sleep", "ask", "agent")]
            + [("old-code", "step", OLD)],
        )
        self.writer.commit()
        self.assertFalse(self.active())
        self.writer.execute(
            "INSERT INTO workflow_steps VALUES ('run', 'build', 'step', 'running', ?, NULL)",
            (NOW,),
        )
        self.writer.commit()
        self.assertTrue(self.active())
        self.writer.execute("DELETE FROM cluster_runners")
        self.writer.commit()
        self.assertFalse(self.active())
        self.writer.execute("INSERT INTO cluster_runners VALUES (?)", (OLD,))
        self.writer.commit()
        self.assertFalse(self.active())
        self.writer.execute("UPDATE cluster_runners SET last_heartbeat = ?", (NOW,))
        self.writer.execute("UPDATE workflow_runs SET status = 'paused'")
        self.writer.commit()
        self.assertFalse(self.active())

    def test_workflow_journal_without_a_runner_table_still_protects_current_steps(self):
        self.workflow_schema()
        self.writer.execute("DROP TABLE cluster_runners")
        self.writer.execute("INSERT INTO workflow_runs VALUES ('run', 'running', NULL)")
        self.writer.execute("INSERT INTO workflow_steps VALUES ('run', 'code', 'step', 'running', ?, NULL)",
                            (NOW,))
        self.writer.commit()
        self.assertTrue(self.active())
        self.writer.execute("UPDATE workflow_steps SET status='completed', ended_at=?", (NOW,))
        self.writer.commit()
        self.assertFalse(self.active())

    def test_cancelled_workflow_cleanup_counts_until_finished(self):
        self.workflow_schema()
        self.writer.execute("INSERT INTO workflow_runs VALUES ('run', 'cancelled', ?)", (NOW,))
        self.writer.execute(
            "INSERT INTO workflow_steps VALUES ('run', 'build', 'step', 'failed', ?, ?)",
            (NOW, NOW),
        )
        self.writer.commit()
        self.assertFalse(self.active())
        self.writer.execute(
            "INSERT INTO workflow_steps VALUES ('run', 'onEnd', 'step', 'running', ?, NULL)",
            (NOW,),
        )
        self.writer.commit()
        self.assertTrue(self.active())
        self.writer.execute(
            "UPDATE workflow_steps SET status = 'completed', ended_at = ? WHERE name = 'onEnd'",
            (NOW,),
        )
        self.writer.commit()
        self.assertFalse(self.active())

    def test_relocated_live_database_uses_workflow_status_from_its_wal(self):
        self.writer.close()
        relocated = self.root / "relocated.sqlite"
        self.database.rename(relocated)
        self.database.symlink_to(relocated)
        self.writer = sqlite3.connect(self.database)
        self.addCleanup(self.writer.close)
        self.writer.execute("PRAGMA journal_mode=WAL")
        self.workflow_schema()
        self.writer.execute("INSERT INTO workflow_runs VALUES ('run', 'running', NULL)")
        self.writer.execute(
            "INSERT INTO workflow_steps VALUES ('run', 'code', 'step', 'running', ?, NULL)",
            (NOW,),
        )
        self.writer.commit()

        ownership = self.database.with_name("server-owner.sqlite")
        ownership.touch()
        server = self.process(101, "t3", ["t3", "serve"])
        (server / "fd/3").symlink_to(ownership)
        # Linux reports the resolved path, even though SQLite opened statev2.sqlite.
        (server / "fd/4").symlink_to(relocated)
        self.assertEqual(active_agent_workloads(os.getuid(), proc_root=str(self.proc)),
                         ["T3 agent work"])
        self.writer.execute("UPDATE workflow_runs SET status = 'waiting'")
        self.writer.execute("UPDATE workflow_steps SET kind = 'ask'")
        self.writer.commit()
        self.assertEqual(active_agent_workloads(os.getuid(), proc_root=str(self.proc)), [])

    def test_retained_v1_database_only_defers_restart_while_open(self):
        legacy = self.database.with_name("state.sqlite")
        legacy.touch()
        server = self.process(101, "node", ["node", "server.js"])
        (server / "fd/3").symlink_to(self.database)
        self.assertEqual(active_agent_workloads(os.getuid(), proc_root=str(self.proc)), [])
        legacy_server = self.process(102, "node", ["node", "server.js"])
        (legacy_server / "fd/3").symlink_to(legacy)
        self.assertIsNone(active_agent_workloads(os.getuid(), proc_root=str(self.proc)))

    def test_ownership_probe_does_not_read_database_open_in_another_process(self):
        self.writer.close()
        relocated = self.root / "relocated.sqlite"
        self.database.rename(relocated)
        self.database.symlink_to(relocated)
        # An unrelated process has the relocated file open, with no usable T3 schema.
        relocated.write_text("not a database")
        ownership = self.database.with_name("server-owner.sqlite")
        ownership.touch()
        probe = self.process(101, "t3", ["t3", "doctor"])
        (probe / "fd/3").symlink_to(ownership)
        reader = self.process(102, "reader", ["reader"])
        (reader / "fd/3").symlink_to(relocated)
        self.assertEqual(active_agent_workloads(os.getuid(), proc_root=str(self.proc)), [])

    def test_incomplete_workflow_journal_reports_unknown_activity(self):
        self.workflow_schema()
        self.writer.execute("DROP TABLE workflow_steps")
        self.writer.commit()
        server = self.process(101, "t3", ["t3", "serve"])
        (server / "fd/3").symlink_to(self.database)
        self.assertIsNone(active_agent_workloads(os.getuid(), proc_root=str(self.proc)))

    def test_missing_schema_is_unknown_activity_instead_of_idle(self):
        self.writer.execute("DROP TABLE orchestration_v2_projection_subagents")
        self.writer.commit()
        server = self.process(101, "t3", ["t3", "serve"])
        (server / "fd/3").symlink_to(self.database)
        self.assertIsNone(active_agent_workloads(os.getuid(), proc_root=str(self.proc)))


if __name__ == "__main__":
    unittest.main()
