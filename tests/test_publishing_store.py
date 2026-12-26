"""Database failures preserve recovery state and expose no raw error text."""

from __future__ import annotations

from contextlib import contextmanager
import os
import sqlite3
import time
import unittest
from unittest.mock import patch

from lib.publishing.store import PublishingStore
from tests import test_publishing as fixtures


class PublishingStoreTests(unittest.TestCase):
    complete = fixtures.PublishingTests.complete

    def setUp(self):
        fixtures.PublishingTests.setUp(self)

    def test_connect_errors_use_sanitized_recovery_surface(self):
        with patch("lib.publishing.store.sqlite3.connect", side_effect=sqlite3.OperationalError("SECRET driver error")):
            with self.assertRaises(RuntimeError) as error:
                self.publisher.status()
        self.assertNotIn("SECRET", str(error.exception))
        self.assertIn("database is unavailable", str(error.exception))
        self.assertEqual(self.publisher.status()["projects"][0]["id"], "game")

    def test_write_failure_rolls_back_before_safe_error(self):
        with self.assertRaises(RuntimeError) as error:
            with self.publisher.store.transaction() as db:
                self.publisher.store.put(db, "projects", {**self.project, "id": "not-committed"})
                raise sqlite3.DatabaseError("SECRET database value")
        self.assertNotIn("SECRET", str(error.exception))
        self.assertEqual([row["id"] for row in self.publisher.status()["projects"]], ["game"])

    def test_corrupt_database_is_preserved_instead_of_reinitialized(self):
        path = self.publisher.store.root / "state.sqlite3"
        original = b"SECRET corrupted publishing state"
        path.write_bytes(original)
        with self.assertRaises(RuntimeError) as error:
            self.publisher.status()
        self.assertNotIn("SECRET", str(error.exception))
        self.assertEqual(path.read_bytes(), original)

    def test_schema_reinitializes_after_database_unlink_or_truncation(self):
        path = self.publisher.store.root / "state.sqlite3"
        self.assertEqual([row["id"] for row in self.publisher.status()["projects"]], ["game"])
        path.unlink()
        self.assertEqual(self.publisher.status()["projects"], [])
        self.assertTrue(path.is_file())
        path.write_bytes(b"")
        self.assertEqual(self.publisher.status()["projects"], [])

    def settle_database(self):
        """Date the last write early enough for the scheduler to trust the file times."""
        written = time.time() - 60
        os.utime(self.publisher.store.root / "state.sqlite3", (written, written))

    def test_idle_tick_is_not_remembered_right_after_a_write(self):
        # A second write in the same step of the file clock can leave every file time unchanged.
        self.publisher.tick()
        self.assertIsNone(self.publisher._idle_tick)
        self.settle_database()
        self.publisher.tick()
        self.assertIsNotNone(self.publisher._idle_tick)

    def test_idle_tick_skips_database_until_scheduled_post_is_due(self):
        draft = self.publisher.draft("game", "en", "Release notes", "A new release.", publish_at=1000)
        self.publisher.review_from_panel(draft["id"], draft["hash"], "editor", approve=True)
        self.settle_database()
        with patch("lib.publishing.workflow.now", return_value=999):
            self.publisher.tick()
            with patch.object(self.publisher.store, "transaction", side_effect=AssertionError("should skip idle tick")):
                self.publisher.tick()
        with patch("lib.publishing.workflow.now", return_value=1000):
            self.publisher.tick()
        with self.publisher.store.transaction(readonly=True) as db:
            self.assertEqual(self.publisher.store.get(db, "drafts", draft["id"])["state"], "awaiting-editor")

    def test_idle_tick_detects_write_after_transaction_releases_lock(self):
        transaction = self.publisher.store.transaction
        other = PublishingStore(str(self.publisher.home))

        @contextmanager
        def transaction_then_queue():
            with transaction() as db:
                yield db
            with other.transaction() as db:
                other.put(db, "preparations", {"id": "prep1", "state": "queued"})

        self.settle_database()
        with patch.object(self.publisher.store, "transaction", transaction_then_queue):
            self.publisher.tick()
        self.assertIsNotNone(self.publisher._idle_tick)
        with patch.object(self.publisher, "_wake_idle_worker") as wake:
            self.publisher.tick()
        wake.assert_called_once_with("preparation-worker.lock", queue="preparation")
