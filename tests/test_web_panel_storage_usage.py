"""Storage dashboard rendering, scoped actions and development isolation."""

from __future__ import annotations

from contextlib import ExitStack
import http.client
import io
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from common.service_tools.web_panel_features import PanelFeatures
from common.service_tools import web_panel_storage_cleanup as cleanup
from common.service_tools.web_panel_service import WebPanelHandler, WebPanelState, _PAGE_STYLE
from common.service_tools.web_panel_storage_usage import parse_storage_query, parse_storage_scan, render_storage_usage
from common.service_tools.web_panel_templates import panel_navigation
from common.service_tools.web_panel_status import PanelStatus, StatusCache
from lib.agent_storage_inventory import inspect_session_storage
from scripts.panel_scenarios import Scenario
from scripts.panel_storage_samples import storage_snapshot


class StorageDashboardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.snapshot = storage_snapshot(loaded=False)
        self.manager = Mock()
        self.manager.snapshot.side_effect = lambda: self.snapshot
        self.manager.status_summary.side_effect = lambda: {
            key: value for key, value in self.snapshot.items()
            if key in {"state", "scan_mode", "started_at", "finished_at"}
        }
        self.state = SimpleNamespace(storage_diagnostics=self.manager, manifest={"host": "vm.example.test"},
                                     csrf_token="test-csrf", navigation=lambda current: panel_navigation(current=current),
                                     features=lambda: PanelFeatures())
        self.state.status_cache = StatusCache()
        self.state.status = PanelStatus(self.state)

    def render(self, view: str = "areas") -> str:
        return render_storage_usage(self.state, _PAGE_STYLE, view)

    def handler(self, path: str, fields: dict | None = None):
        handler = object.__new__(WebPanelHandler)
        handler.state = self.state
        handler.path = path
        handler.headers = http.client.HTTPMessage()
        body = urlencode(fields or {}, doseq=True).encode()
        handler.headers["Content-Length"] = str(len(body))
        handler.rfile = io.BytesIO(body)
        handler._send = Mock()
        return handler

    def test_storage_is_available_without_agent_tools(self) -> None:
        self.assertIn("storage", PanelFeatures().pages)
        self.assertIn(("/storage", "Storage", "storage"), panel_navigation(current="storage"))

    def test_query_only_selects_a_single_known_view(self) -> None:
        self.assertEqual(parse_storage_query(""), "areas")
        self.assertEqual(parse_storage_query("view=projects"), "projects")
        self.assertEqual(parse_storage_query("view=cleanup"), "cleanup")
        for query in ("view=", "view=all", "path=/root", "view=areas&view=projects", "view=areas&x=1", "view", "x=" + "a" * 65):
            with self.subTest(query=query), self.assertRaises(ValueError):
                parse_storage_query(query)

    def test_idle_get_never_starts_collection(self) -> None:
        handler = self.handler("/storage")
        handler.do_GET()
        self.assertEqual(handler._send.call_args.args[0], 200)
        document = handler._send.call_args.args[1]
        self.assertIn("Run diagnostic", document)
        self.assertIn("does not read file contents or remove data", document)
        self.manager.start.assert_not_called()
        self.assertNotIn('http-equiv="refresh"', document)
        self.assertNotIn("conic-gradient", document.split("</style>")[-1])

    def test_invalid_get_and_post_cannot_start_scan(self) -> None:
        for path, fields, status in (("/storage?path=/", None, 400),
                                      ("/actions/storage-scan", {"csrf": "wrong"}, 403),
                                      ("/actions/storage-scan", {"csrf": ["test-csrf", "test-csrf"]}, 403),
                                      ("/actions/storage-scan", {"csrf": "test-csrf", "path": "/"}, 400),
                                      ("/actions/storage-scan", {"csrf": "test-csrf", "mode": "all"}, 400),
                                      ("/actions/storage-scan", {"csrf": "test-csrf", "view": "cleanup"}, 400),
                                      ("/actions/storage-scan", {"csrf": "test-csrf", "view": "//example.test"}, 400),
                                      ("/actions/storage-scan", {"csrf": "test-csrf", "view": ["services", "projects"]}, 400),
                                      ("/actions/storage-scan", {"csrf": "test-csrf", "mode": ["quick", "extended"]}, 400),
                                      ("/actions/storage-scan", {"csrf": "test-csrf", "entry_limit": "5000000"}, 400),
                                      ("/actions/storage-scan?view=areas", {"csrf": "test-csrf"}, 400)):
            handler = self.handler(path, fields)
            handler.do_GET() if fields is None else handler.do_POST()
            self.assertEqual(handler._send.call_args.args[0], status)
        self.manager.start.assert_not_called()

    def test_post_starts_scan_and_duplicate_redirects_to_existing_job(self) -> None:
        for started in (True, False):
            self.manager.start.return_value = started
            handler = self.handler("/actions/storage-scan", {"csrf": "test-csrf"})
            handler.do_POST()
            handler._send.assert_called_once_with(303, "", "text/plain", headers={"Location": "/storage"})
        self.assertEqual(self.manager.start.call_count, 2)
        self.manager.start.assert_called_with(mode="quick")

    def test_extended_mode_is_validated_and_selected_through_reruns(self) -> None:
        self.assertEqual(parse_storage_scan({"csrf": ["test-csrf"]}), ("quick", "areas"))
        for fields in ({"mode": []}, {"mode": [""]}):
            with self.assertRaises(ValueError):
                parse_storage_scan(fields)
        handler = self.handler("/actions/storage-scan", {"csrf": "test-csrf", "mode": "extended"})
        handler.do_POST()
        self.assertEqual(handler._send.call_args.args[0], 303)
        self.manager.start.assert_called_once_with(mode="extended")
        self.snapshot = storage_snapshot(loaded=True, mode="extended")
        self.snapshot["state"] = "running"
        document = self.render()
        self.assertIn('<option value="extended" selected>', document)
        self.assertIn('name="mode" disabled', document)
        self.assertIn("60 seconds and 2,000,000 entries", document)

    def test_quick_limit_notice_distinguishes_budget_from_permissions(self) -> None:
        self.snapshot = storage_snapshot(loaded=True, degraded=True)
        self.assertNotIn("Quick scan limit reached", self.render())
        self.snapshot["report"]["entries_scanned"] = 200000
        document = self.render()
        self.assertIn("Quick scan limit reached", document)
        self.assertIn("Choose Extended", document)
        self.assertIn("Permission-denied paths remain partial", document)
        self.snapshot = storage_snapshot(loaded=True, mode="extended")
        self.snapshot["report"]["entries_scanned"] = 2000000
        self.assertNotIn("Quick scan limit reached", self.render())

    def test_running_keeps_last_report_and_results_require_user_action(self) -> None:
        self.snapshot = storage_snapshot(loaded=True)
        self.snapshot["state"] = "running"
        document = self.render("projects")
        for expected in ('Use Refresh status to check progress', "Existing results and scan controls stay as loaded", " disabled", "infra-tools", 'href="/storage?view=projects#breakdown-heading" aria-current="page"'):
            self.assertIn(expected, document)
        self.assertNotIn('http-equiv="refresh"', document)
        self.manager.start.assert_not_called()

    def test_scan_preserves_the_selected_breakdown_on_start_or_duplicate(self) -> None:
        for view in ("services", "projects"):
            self.assertIn(f'name="view" value="{view}"', self.render(view))
            for started in (True, False):
                self.manager.start.return_value = started
                handler = self.handler("/actions/storage-scan", {"csrf": "test-csrf", "mode": "extended", "view": view})
                handler.do_POST()
                self.manager.start.assert_called_with(mode="extended")
                handler._send.assert_called_once_with(303, "", "text/plain", headers={"Location": f"/storage?view={view}"})

    def test_results_include_statistics_accessible_visual_and_coverage(self) -> None:
        self.snapshot = storage_snapshot(loaded=True, degraded=True)
        document = self.render()
        for expected in ("Partial estimate", 'role="img"', "99% used", "76.8 GiB", "2.0 GiB reserved", "58,304", "62,420", "3.8s", "Allocated", "Logical size", "≥ 8.8 GiB", "Coverage", "200,000 entries", "root filesystem", "nested mounts are skipped"):
            self.assertIn(expected, document)
        self.assertNotIn('http-equiv="refresh"', document)
        self.snapshot["report"]["root_filesystem"].update(used_bytes=0, available_bytes=0)
        document = self.render()
        self.assertIn("Capacity unavailable", document)
        self.assertEqual(document.count("<strong>Unavailable</strong>"), 2)
        self.assertNotIn('class="storage-ring"', document)
        self.snapshot["report"]["root_filesystem"] = None
        self.assertIn("Capacity unavailable", self.render())

    def test_views_do_not_add_overlapping_service_and_project_totals(self) -> None:
        self.snapshot = storage_snapshot(loaded=True)
        for view, expected, excluded in (("services", "T3 Code", "infra-tools"), ("projects", "infra-tools", "T3 Code")):
            document = self.render(view)
            self.assertIn(expected, document)
            self.assertNotIn(excluded, document)
            self.assertIn("do not add these totals together", document)
            self.assertIn('href="/storage?view=cleanup#cleanup-start"', document)
            self.assertIn("Measured usage is not a reclaimable space estimate", document)

    def test_unavailable_empty_failure_and_escaping(self) -> None:
        self.snapshot = storage_snapshot(loaded=True, degraded=True)
        row = self.snapshot["report"]["areas"][0]
        row.update(label='<script>alert("x")</script>', path="/home/<unsafe>", allocated_bytes=0, files=0,
                   complete=False, issues=["<private>"])
        self.snapshot["message"] = "<failure>"
        document = self.render()
        self.assertIn("&lt;script&gt;", document)
        self.assertIn("&lt;private&gt;", document)
        self.assertIn("Unavailable", document)
        self.assertIn("Usage unknown", document)
        self.assertNotIn("0.0% of observed allocation", document)
        self.assertIn("% of observed allocation", document)
        self.assertNotIn("<script>", document)
        self.snapshot["report"]["projects"] = []
        self.assertIn("No projects measured", self.render("projects"))
        self.snapshot = {**storage_snapshot(loaded=False), "state": "failed", "message": "Unable to inspect storage."}
        self.assertIn("Diagnostic could not finish", self.render())
        self.assertIn("Run diagnostic", self.render())

    def test_development_scan_never_calls_host_collector(self) -> None:
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            collector = stack.enter_context(patch("lib.storage_diagnostics.collect_storage_usage", side_effect=AssertionError("Host scan")))
            state = WebPanelState({"host": "development.example.test", "username": "operator", "services": [], "features": {}}, agent_home=directory)
            # Scenario seeding uses this disposable store even under root CI.
            stack.enter_context(patch.object(state.agent_tasks, "available", return_value=True))
            scenario = Scenario(state, "degraded", stack)
            self.assertEqual(state.storage_diagnostics.snapshot()["state"], "idle")
            state.storage_diagnostics.start(mode="extended")
            snapshot = state.storage_diagnostics.snapshot()
            self.assertEqual(snapshot["state"], "partial")
            self.assertIn("Synthetic", snapshot["message"])
            self.assertEqual(snapshot["scan_mode"], "extended")
            self.assertEqual(snapshot["report"]["limits"]["entry_limit"], 2000000)
            with ExitStack() as reloaded:
                Scenario(state, "degraded", reloaded)
                self.assertEqual(state.storage_diagnostics.snapshot()["state"], "partial")
            self.assertTrue((Path(directory) / "scenario.json").exists())
            self.assertEqual(scenario.data["storage_loaded"], True)
            collector.assert_not_called()

    def test_non_utf8_project_names_remain_renderable(self) -> None:
        self.snapshot = storage_snapshot(loaded=True)
        self.snapshot["report"]["projects"][0].update(label="project-\udcff", path="/home/operator/repos/project-\udcff")
        document = self.render("projects")
        self.assertIn("project-\\udcff", document)
        document.encode("utf-8")

    def test_cleanup_get_does_not_inspect_and_post_rejects_invalid_requests(self) -> None:
        self.state.storage_cleanup = Mock()
        self.state.storage_cleanup.snapshot.return_value = {
            "running": None, "inventory": None, "result": None, "finished_at": None,
        }
        self.state.storage_cleanup.status_summary.return_value = {
            "state": "idle", "operation": None, "started_at": None, "finished_at": None,
        }
        page = self.handler("/storage?view=cleanup")
        page.do_GET()
        self.assertEqual(page._send.call_args.args[0], 200)
        self.assertIn("Inspect cleanup candidates", page._send.call_args.args[1])
        self.assertIn('data-panel-resource="storage-cleanup"', page._send.call_args.args[1])
        self.assertIn("Managed housekeeping is unavailable", page._send.call_args.args[1])
        for fields, status in (
            ({"csrf": "wrong", "command": "inspect"}, 403),
            ({"csrf": "test-csrf", "command": "inspect", "path": "/"}, 400),
            ({"csrf": "test-csrf", "command": ["inspect", "managed"]}, 400),
            ({"csrf": "test-csrf", "command": "preview", "selection": "/tmp"}, 400),
            ({"csrf": "test-csrf", "command": "apply", "ticket": "a" * 32, "confirmation": "wrong"}, 400),
            ({"csrf": "test-csrf", "command": "cancel"}, 400),
            ({"csrf": "test-csrf", "command": "cancel", "ticket": "invalid"}, 400),
            ({"csrf": "test-csrf", "command": "cancel", "ticket": "a" * 32, "confirmation": "REMOVE OUTPUT"}, 400),
        ):
            with self.subTest(fields=fields):
                post = self.handler(cleanup.ACTION, fields)
                post.do_POST()
                self.assertEqual(post._send.call_args.args[0], status)
        self.state.storage_cleanup.start.assert_not_called()

    def test_session_inspection_measures_cutoffs_and_database_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            transcripts = home / ".codex/sessions"
            transcripts.mkdir(parents=True)
            now = time.time()
            blocks = {}
            for days in (2, 8, 16, 32):
                path = transcripts / f"transcript-{days}.jsonl"
                path.write_bytes(b"Fixture content does not need to be valid JSON.")
                modified = now - days * 86400
                os.utime(path, (modified, modified))
                blocks[days] = path.stat().st_blocks * 512
            database = home / ".t3/userdata/state.sqlite"
            database.parent.mkdir(parents=True)
            database.write_bytes(b"Fixture content does not need to be a database.")
            (transcripts / "skip-link.jsonl").symlink_to(database)
            claude_transcript = home / ".claude/projects/-work-demo/session.jsonl"
            claude_transcript.parent.mkdir(parents=True)
            claude_transcript.write_bytes(b"Fixture content does not need to be valid JSON.")
            modified = now - 40 * 86400
            os.utime(claude_transcript, (modified, modified))
            claude_blocks = claude_transcript.stat().st_blocks * 512
            agy_transcript = home / ".gemini/antigravity-cli/conversations/conv-1.pb"
            agy_transcript.parent.mkdir(parents=True)
            agy_transcript.write_bytes(b"Fixture content.")
            os.utime(agy_transcript, (modified, modified))
            agy_blocks = agy_transcript.stat().st_blocks * 512
            agy_db = home / ".gemini/antigravity-cli/conversation_summaries.db"
            agy_db.write_bytes(b"Fixture summary db.")
            with patch("lib.agent_storage_inventory._mounts", return_value={"/": "ext4"}):
                report = inspect_session_storage(directory)
            saved, archived, claude, antigravity = report["transcripts"]
            self.assertEqual(saved["age_bytes"], {7: blocks[8] + blocks[16] + blocks[32],
                                                  14: blocks[16] + blocks[32], 30: blocks[32]})
            self.assertEqual(archived["status"], "absent")
            self.assertEqual(claude["label"], "Saved Claude Code sessions")
            self.assertEqual(claude["age_bytes"], {7: claude_blocks, 14: claude_blocks, 30: claude_blocks})
            self.assertEqual(antigravity["label"], "Saved Antigravity CLI sessions")
            self.assertEqual(antigravity["age_bytes"], {7: agy_blocks, 14: agy_blocks, 30: agy_blocks})
            self.assertEqual(report["state_bytes"], database.stat().st_blocks * 512 + agy_db.stat().st_blocks * 512)
            self.assertTrue(report["partial"])

    def test_partial_cleanup_labels_only_confirmed_removals_and_keeps_recovery_instructions(self) -> None:
        result = {
            "kind": "apply", "target": ("/work", "build"), "ok": False, "error": "Output changed",
            "effect": "partial", "removed": ["/work/dist"], "recovery_path": "/work/recover<1>",
            "items": [
                {"path": "/work/dist", "status": "measured", "allocated_bytes": 2048},
                {"path": "/work/build", "status": "measured", "allocated_bytes": 1024},
                {"path": "/work/cache", "status": "absent", "allocated_bytes": 0},
            ],
        }
        document = cleanup._result(result, "test-csrf")
        self.assertIn("Some output was removed", document)
        self.assertEqual(document.count("/work/dist"), 1)
        self.assertIn("/work/dist</code><strong>Removed · 2.0 KiB before cleanup", document)
        self.assertIn("/work/build</code><strong>Removal unconfirmed", document)
        self.assertIn("/work/cache</code><strong>Not present at inspection", document)
        self.assertIn("/work/recover&lt;1&gt;", document)
        self.assertIn("Inspect the paths before retrying", document)
        self.assertNotIn("Remove reviewed output", document)

    def test_rejected_cleanup_avoids_empty_list_and_explains_unchanged_files(self) -> None:
        result = {"kind": "apply", "target": ("/work", "build"), "ok": False, "error": "Output changed",
                  "effect": "none", "removed": [], "items": []}
        document = cleanup._result(result, "test-csrf")
        self.assertIn("No files were removed", document)
        self.assertNotIn("cleanup-paths", document)
        self.assertNotIn("Generated output removed", document)

    def test_review_deadline_expires_both_actions_even_if_the_wall_clock_moves_back(self) -> None:
        manager = cleanup.StorageCleanup("/work")
        preview = {"ok": True, "revision": "fixture", "items": [
            {"path": "/work/dist", "status": "measured", "allocated_bytes": 2048},
        ]}
        with patch.object(cleanup, "time") as clock, patch.object(cleanup, "generated_cleanup", return_value=preview) as run:
            clock.time.return_value = 1767225600
            clock.monotonic.return_value = 100
            manager._run("preview", ("/work", "build", None))
            review = manager.snapshot()["result"]
            self.assertEqual(review["expires_at"], "2026-01-01T00:05:00+00:00")
            clock.time.return_value -= 60
            clock.monotonic.return_value += 300
            expired = manager.snapshot()["result"]
            self.assertNotIn("ticket", expired)
            self.assertIn("Review expired", cleanup._result(expired, "test-csrf"))
            for command in ("cancel", "apply"):
                with self.assertRaisesRegex(ValueError, "expired"):
                    manager.start({"command": command, "ticket": review["ticket"]}, diagnostics=self.manager)
            run.assert_called_once_with("/work", "build", apply=False, expected_revision=None)

    def test_cleanup_review_apply_replay_and_managed_dispatch_in_development(self) -> None:
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            state = WebPanelState({"host": "example.test", "username": "operator", "services": [], "features": {}},
                                  agent_home=directory)
            stack.enter_context(patch.object(state.agent_tasks, "available", return_value=True))
            scenario = Scenario(state, "full", stack)
            self.state = state
            self.state.storage_diagnostics.start()

            def post(command: str, status: int = 303, **extra: str) -> dict:
                handler = self.handler(cleanup.ACTION, {"csrf": state.csrf_token, "command": command, **extra})
                handler.do_POST()
                self.assertEqual(handler._send.call_args.args[0], status)
                deadline = time.monotonic() + 2
                while True:
                    snapshot = state.storage_cleanup.snapshot()
                    if not snapshot["running"]:
                        return snapshot
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)

            snapshot = post("inspect")
            self.assertEqual(snapshot["inventory"]["report_at"], state.storage_diagnostics.snapshot()["report"]["generated_at"])
            page = self.handler(cleanup.URL)
            page.do_GET()
            for element in ("Over 14 days", "sample-game", "Preview removal", "Run managed cleanup once"):
                self.assertIn(element, page._send.call_args.args[1])
            rule = snapshot["inventory"]["projects"][0]["rules"][0]
            post("preview", 409, selection="a" * 64)
            review = post("preview", selection=rule["id"])["result"]
            ticket = review["ticket"]
            self.assertFalse(scenario.data.get("output_removed"))
            post("apply", 400, ticket=ticket, confirmation="wrong")
            cancelled = post("cancel", ticket=ticket)
            self.assertEqual(cancelled["result"], {"kind": "cancel"})
            self.assertEqual(cancelled["inventory"], snapshot["inventory"])
            post("apply", 409, ticket=ticket, confirmation=cleanup.CONFIRMATION)
            next_review = post("preview", selection=rule["id"])["result"]
            self.assertNotEqual(ticket, next_review["ticket"])
            post("cancel", 409, ticket=ticket)
            self.assertFalse(scenario.data.get("output_removed"))
            ticket = next_review["ticket"]
            post("apply", ticket=ticket, confirmation=cleanup.CONFIRMATION)
            self.assertTrue(scenario.data["output_removed"])
            post("apply", 409, ticket=ticket, confirmation=cleanup.CONFIRMATION)
            with patch.object(state, "features", return_value=PanelFeatures()):
                post("managed", 409)
                self.assertFalse(scenario.data.get("cleanup_requested"))
            result = post("managed")["result"]
            self.assertEqual(result["kind"], "managed")
            self.assertTrue(scenario.data["cleanup_requested"])
