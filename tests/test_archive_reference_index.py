"""Check data-only reference indexing against fictional evidence paths."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from scripts.archive_reference_index import index


class ReferenceIndexTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = Path("repos/demo/local-artifacts/projects/2026-01-01-demo")
        self.other = self.project.with_name("2026-01-02-other")
        self.target = self.project / "captures" / "scene final.png"
        self.other_target = self.other / "captures" / self.target.name

    def write(self, relative, content):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def test_relative_absolute_and_url_encoded_links_resolve_to_exact_paths(self):
        report = self.project / "reports" / "results.md"
        self.write(report, "[capture](../captures/scene%20final.png)\n")
        self.write("docs/results.log", f"Saved: '{self.home / self.other_target}'\n")
        result = index(self.home, [str(self.target), str(self.other_target)], ["repos", "docs"])
        self.assertEqual(result["references"], {
            str(self.target): {"exact": [str(report) + ":1"]},
            str(self.other_target): {"exact": ["docs/results.log:1"]},
        })

    def test_same_basename_without_a_resolved_base_stays_ambiguous(self):
        self.write("docs/scratch.log", f"Revisit {self.target.name}\n")
        result = index(self.home, [str(self.target), str(self.other_target)], ["docs"])
        self.assertEqual(result["references"], {
            str(self.target): {"ambiguous": ["docs/scratch.log:1"]},
            str(self.other_target): {"ambiguous": ["docs/scratch.log:1"]},
        })

    def test_absolute_other_path_and_chat_files_are_ignored(self):
        self.write("docs/results.log", "Saved: '/tmp/other/scene final.png'\n")
        self.write("docs/chat-history/old.json", f'"{self.home / self.target}"\n')
        result = index(self.home, [str(self.target)], ["docs"])
        self.assertEqual(result["references"], {})
        with self.assertRaisesRegex(ValueError, "reference root"):
            index(self.home, [str(self.target)], ["docs/chat-history"])

    def test_invalid_scope_cannot_be_indexed(self):
        self.write("docs/results.log", "")
        with self.assertRaises(ValueError):
            index(self.home, ["Pictures/general-photo.png"], ["docs"])
        with self.assertRaises(ValueError):
            index(self.home, [str(self.target)], ["docs/../untrusted"])
