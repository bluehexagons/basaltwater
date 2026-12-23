from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from scripts.cleanup_codex_sessions import append_receipt, components, reconcile


class CodexSessionCleanupTests(unittest.TestCase):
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
