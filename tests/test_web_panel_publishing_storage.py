"""Cleanup can remove only reviewed builds without outstanding obligations."""

from __future__ import annotations

from pathlib import Path
import re
import unittest
from unittest.mock import patch

from common.service_tools.web_panel_service import WebPanelHandler
from lib.publishing_artifacts import complete_record
from lib.publishing_release_storage import clean_release_archives
from lib.publishing_storage_plan import inventory, plan, remove_selected, StoragePlanError
from tests import test_web_panel_publishing as panel


class StorageTests(unittest.TestCase):
    handler = panel.PublishingPanelTests.handler
    complete = panel.PublishingPanelTests.complete

    def setUp(self):
        panel.PublishingPanelTests.setUp(self)
        self.enterContext(patch.object(WebPanelHandler, "_trusted_panel_proxy", return_value=True))
        self.store = self.publisher.store
        self.first = self.publisher.prepare("game")
        complete_record(str(self.repo), "build", "internal-2", self.project["record"])
        self.second = self.publisher.prepare("game")
        self.keys = [self.first["id"], self.second["id"]]

    def post(self, action, **values):
        request = self.handler("/actions/publishing/" + action, {"csrf": self.state.csrf_token, **values})
        request.do_POST()
        return request

    def preview(self):
        page = self.post("artifact-remove", artifact=self.keys)._send.call_args.args[1]
        self.assertIn("8 B estimated recovery", page)
        self.assertIn("Review cleanup", page)
        return dict(re.findall('name="(revision|selected)" value="([^"]+)"', page))

    def test_review_confirm_and_cleanup_leave_source_untouched(self):
        fields = self.preview()
        self.assertEqual(self.post("storage-remove", **fields)._send.call_args.args[0], 422)
        self.assertEqual(self.post("storage-remove", **fields, csrf="bad", confirmation="yes")._send.call_args.args[0], 403)
        self.assertEqual(len(self.publisher.status()["artifacts"]), 2)
        result = self.post("storage-remove", **fields, confirmation="yes")
        result.send_header.assert_any_call("Location", "/publishing?view=storage")
        self.assertFalse(self.publisher.status()["artifacts"])
        self.assertTrue(Path(self.first["snapshot"]).is_dir())
        clean_release_archives(self.store)
        for item in (self.first, self.second):
            self.assertFalse(Path(item["snapshot"]).exists())
        self.assertEqual((self.output / "game.bin").read_bytes(), b"game")

    def test_changed_selection_or_new_upload_invalidates_whole_batch(self):
        fields = self.preview()
        changed = self.post("storage-remove", **{**fields, "selected": self.keys[0]}, confirmation="yes")
        self.assertEqual(changed._send.call_args.args[0], 422)
        self.publisher.upload(self.keys[1])
        result = self.post("storage-remove", **fields, confirmation="yes")
        self.assertIn("protected or unavailable", result._send.call_args.args[1])
        self.assertIn("Active or unresolved upload", result._send.call_args.args[1])
        with self.store.transaction() as db:
            self.assertEqual(len(inventory(db)), 2)
            self.assertFalse(self.store.records(db, "archive_cleanup"))

    def test_shared_and_external_archives_count_only_owned_last_references(self):
        storage = {"mount": "/mnt/example", "id": "shared"}
        with self.store.transaction() as db:
            for item in (self.first, self.second):
                item.pop("snapshot")
                item.update(source={"kind": "github", "size": 50}, archive_storage=storage)
                self.store.put(db, "artifacts", item)
            _, one, revision = plan(db, self.keys[:1])
            self.assertEqual(one["locations"], {})
            self.assertEqual(one["shared"], 1)
            self.assertEqual(plan(db, self.keys)[1]["locations"], {"/mnt/example": 50})
            self.second.pop("archive_storage")
            self.second.update(source={"kind": "archive", "size": 99})
            self.store.put(db, "artifacts", self.second)
            self.assertEqual(plan(db, self.keys)[1]["locations"], {"/mnt/example": 50})
        with self.assertRaises(StoragePlanError):
            remove_selected(self.publisher, self.keys[:1], revision)

    def test_review_and_rollback_holds_include_history_outside_recent_records(self):
        with self.store.transaction() as db:
            self.store.put(db, "preparations", {"id": "prep", "artifact": self.keys[0]})
            self.store.put(db, "rollouts", {"id": "release", "members": [{"preparation": "prep"}],
                                             "version_branch": "v1.0.x"})
            self.store.put(db, "artifacts", {**self.second, "public_text": ["notes"]})
            for index in range(210):
                self.store.put(db, "preparations", {"id": f"later-{index}"})
            holds = {item["id"]: item["holds"] for item in inventory(db)}
            self.assertIn("Release review", holds[self.keys[0]])
            self.assertIn("Version branch · v1.0.x", holds[self.keys[0]])
            self.assertIn("Pending text review", holds[self.keys[1]])
            with self.assertRaises(StoragePlanError):
                plan(db, self.keys)
