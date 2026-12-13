"""Source-bound language coverage, comparisons and independent approvals."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from common.service_tools.web_panel_publishing_navigation import record_href
from common.service_tools.web_panel_publishing_writing import _translation_checks
from common.service_tools.web_panel_service import WebPanelHandler
from tests import test_web_panel_publishing as panel


class TranslationTests(unittest.TestCase):
    handler = panel.PublishingPanelTests.handler
    complete = panel.PublishingPanelTests.complete
    approve = panel.PublishingPanelTests.approve

    def setUp(self):
        panel.PublishingPanelTests.setUp(self)
        self.enterContext(patch.object(WebPanelHandler, "_trusted_panel_proxy", return_value=True))
        self.source = self.publisher.draft("game", "en", "Old title", "Hello {name} {name} · https://example.test/game")
        self.spanish = self.publisher.draft("game", "es", "Título", "Hola {name} · https://example.test/demo",
                                            source=self.source["id"])

    def page(self, query="view=writing"):
        handler = self.handler("/publishing?" + query)
        handler.do_GET()
        self.assertEqual(handler._send.call_args.args[0], 200)
        return handler._send.call_args.args[1]

    def test_language_status_and_warnings_do_not_grant_approval(self):
        self.approve(self.source)
        html = self.page()
        for label in ("itch.io · owner/game:linux", "es · Needs review", "fr · Missing", "Missing links",
                      "Added links", "Missing placeholders", "Source en · " + self.source["id"][:8]):
            self.assertIn(label, html)
        with self.assertRaises(ValueError):
            self.publisher.export(self.spanish["id"])
        self.approve(self.spanish)
        self.assertIn("es · Approved", self.page())
        self.assertEqual(self.publisher.export(self.spanish["id"])["body"], self.spanish["body"])

    def test_source_edits_show_escaped_changes_and_invalidate_previous_translations(self):
        self.approve(self.spanish)
        updated = self.publisher.draft("game", "en", "New title", "<script>unsafe</script>", replaces=self.source["id"])
        html = self.page()
        for text in ("Changes since previous source", "<del>Old</del>", "<ins>New</ins>", "Re-review required",
                     "es · Missing", "Source en · " + updated["id"][:8]):
            self.assertIn(text, html)
        self.assertNotIn("<script>unsafe", html)
        with self.assertRaises(ValueError):
            self.publisher.export(self.spanish["id"])

    def test_old_translation_links_open_the_exact_draft_and_previous_source(self):
        with self.publisher.store.transaction() as db:
            for i in range(205):
                self.publisher.store.put(db, "drafts", {**self.source, "id": f"fixture-{i}"})
        fragment = "draft-" + self.spanish["id"]
        self.assertEqual(record_href(fragment), f'/publishing?draft={self.spanish["id"]}#{fragment}')
        html = self.page("draft=" + self.source["id"])
        self.assertIn(f'?draft={self.spanish["id"]}#{fragment}', html)
        html = self.page("draft=" + self.spanish["id"])
        self.assertEqual(html.count(f'id="{fragment}"'), 1)
        self.assertIn("https://example.test/game", html)
        self.assertIn("https://example.test/demo", html)

    def test_reordered_tokens_are_valid_and_repeated_placeholders_are_counted(self):
        source = {"title": "{{title}}", "body": "See https://example.test/a. %1$s %1$s ${owner} {player}"}
        translated = {"title": "{{title}}", "body": "{player} %1$s ${owner} %1$s https://example.test/a"}
        self.assertEqual(_translation_checks(source, translated), "")
        self.assertIn("%1$s × 2", _translation_checks(source, {**translated, "body": ""}))
        self.assertIn("%username%", _translation_checks({**source, "title": "%username%"}, translated))
