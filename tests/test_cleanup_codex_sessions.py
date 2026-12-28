from __future__ import annotations

import json
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from io import StringIO
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import cleanup_codex_sessions
from scripts.cleanup_codex_sessions import append_receipt, components, reconcile


class CodexSessionCleanupTests(unittest.TestCase):
    def test_apply_uses_the_inactivity_window_from_the_preview(self) -> None:
        home = Path(self.enterContext(TemporaryDirectory()))
        (home / ".codex").mkdir()
        plan = home / "plan.json"
        now = datetime(2026, 12, 28, tzinfo=UTC)
        with (patch.object(Path, "home", return_value=home),
              patch.object(cleanup_codex_sessions, "datetime") as clock,
              patch.object(cleanup_codex_sessions, "native_state"),
              patch.object(cleanup_codex_sessions, "connection"),
              patch.object(cleanup_codex_sessions.subprocess, "check_output", return_value="--force Delete by UUID"),
              patch.object(cleanup_codex_sessions, "snapshot", return_value=({}, [])),
              patch.object(cleanup_codex_sessions, "apply", return_value={}) as apply,
              redirect_stdout(StringIO())):
            clock.now.return_value = now
            with patch("sys.argv", ["cleanup", "--retention-days", "30", "--plan", str(plan)]):
                cleanup_codex_sessions.main()
            self.assertEqual(json.loads(plan.read_text()), {"retention_days": 30, "groups": []})
            with patch("sys.argv", ["cleanup", "--apply", str(plan)]):
                cleanup_codex_sessions.main()
            self.assertEqual(apply.call_args.args[3], now - timedelta(days=30))
            plan.write_text('{"groups": []}')
            with patch("sys.argv", ["cleanup", "--apply", str(plan)]):
                cleanup_codex_sessions.main()
            self.assertEqual(apply.call_args.args[3], now - timedelta(days=7))

    def test_apply_rejects_overriding_the_planned_window(self) -> None:
        with patch("sys.argv", ["cleanup", "--apply", "/unused", "--retention-days", "1"]), redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit) as error:
                cleanup_codex_sessions.main()
        self.assertEqual(error.exception.code, 2)

    def test_preview_rejects_a_window_shorter_than_seven_days(self) -> None:
        with patch("sys.argv", ["cleanup", "--plan", "/unused", "--retention-days", "6"]), redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit) as error:
                cleanup_codex_sessions.main()
        self.assertEqual(error.exception.code, 2)

    def test_group_orders_shared_fork_and_spawned_children_before_sources(self) -> None:
        groups = components(
            {("parent", "spawn"), ("parent", "shared-fork"), ("spawn", "grandchild")},
            {"parent", "spawn", "shared-fork", "grandchild", "independent"},
        )
        group = next(group for group in groups if "parent" in group)
        self.assertLess(group.index("shared-fork"), group.index("parent"))
        self.assertLess(group.index("grandchild"), group.index("spawn"))
        self.assertLess(group.index("spawn"), group.index("parent"))
        self.assertIn(["independent"], groups)

    def test_out_of_scope_dependent_still_appears_in_group(self) -> None:
        self.assertEqual(components({("approved", "unreviewed")}, {"approved"}),
                         [["unreviewed", "approved"]])

    def test_cyclic_group_has_no_deletion_order(self) -> None:
        self.assertEqual(components({("a", "b"), ("b", "a")}, {"a", "b"}), [[]])

    def test_reconciliation_preserves_partial_native_deletion(self) -> None:
        with TemporaryDirectory() as directory, sqlite3.connect(":memory:") as db:
            db.executescript("""
                CREATE TABLE threads (id TEXT);
                INSERT INTO threads VALUES ('partial'), ('untouched');
                CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT, deleted_at TEXT);
                CREATE TABLE orchestration_v2_projection_thread_item_counts (thread_id TEXT, item_count INTEGER);
                INSERT INTO orchestration_v2_projection_threads VALUES ('t3', NULL);
                INSERT INTO orchestration_v2_projection_thread_item_counts VALUES ('t3', 12);
            """)
            journal = Path(directory) / "receipts"
            rollout = Path(directory) / "existing.jsonl"
            rollout.touch()
            fd = os.open(journal, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                for sid in ("removed", "partial", "untouched"):
                    append_receipt(fd, {"id": sid, "owner": "t3", "result": "attempt",
                                        "item_count": 12, "path": str(rollout.with_stem(sid))})
                paths = {"untouched": [rollout]}
                self.assertEqual(reconcile(fd, db, db, paths), ({"partial"}, 0))
                self.assertEqual(reconcile(fd, db, db, paths), ({"partial"}, 0))
            finally:
                os.close(fd)
            dispositions = [json.loads(line)["result"] for line in journal.read_text().splitlines()]
            self.assertEqual(dispositions, ["attempt", "attempt", "attempt", "deleted", "retryable"])
