"""Check data-only reference indexing against fictional evidence paths."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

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

    def test_scan_cannot_overlap_with_an_existing_scan(self):
        self.write("docs/results.log", "")
        state = self.home / ".local/state/basaltwater/development-archive"
        state.mkdir(mode=0o700, parents=True)
        fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with patch("scripts.archive_reference_index.subprocess.Popen") as launch:
            with self.assertRaisesRegex(ValueError, "Another archive reference scan"):
                index(self.home, [str(self.target)], ["docs"])
            launch.assert_not_called()

    def test_scan_dispatch_limits_threads_sets_priority_and_retains_lease(self):
        self.write("docs/results.log", "")
        with patch("scripts.archive_reference_index.subprocess.Popen", wraps=subprocess.Popen) as launch:
            index(self.home, [str(self.target)], ["docs"])
        command = launch.call_args.args[0]
        self.assertEqual(command[command.index("--threads") + 1], "2")
        self.assertIn("/usr/bin/timeout", command)
        self.assertIn("/usr/bin/nice", command)
        self.assertIn("/usr/bin/ionice", command)
        self.assertTrue(launch.call_args.kwargs["start_new_session"])
        self.assertEqual(len(launch.call_args.kwargs["pass_fds"]), 1)

    def test_large_gallery_resolves_both_sides_of_embedded_data(self):
        report = self.project / "reports" / "gallery:large.html"
        link = "<a href='../captures/scene%20final.png'>View</a>"
        second = self.project / "captures" / "other.png"
        self.write(report, f"Caption\n{link}<img src='data:{'x' * 5000000}'><img src='../captures/other.png'>")
        result = index(self.home, [str(self.target), str(self.other_target), str(second)], ["repos"])
        self.assertEqual(result["references"], {
            str(self.target): {"exact": [str(report) + ":2"]},
            str(second): {"exact": [str(report) + ":2"]},
        })

    def test_truncated_token_or_changed_offset_is_ambiguous(self):
        report = self.project / "reports" / "review.txt"
        self.write(report, f"{'x' * 20000}/scene%20final.png\n")
        result = index(self.home, [str(self.target)], ["repos"])
        self.assertIn("ambiguous", result["references"][str(self.target)])
        self.write(report, "../captures/scene%20final.png\n")
        with patch("scripts.archive_reference_index.os.pread", return_value=b""):
            result = index(self.home, [str(self.target)], ["repos"])
        self.assertIn("ambiguous", result["references"][str(self.target)])

    def test_oversized_locator_fails_closed_and_releases_scan_lease(self):
        report = self.project / "reports" / "gallery.html"
        self.write(report, f"<a href='../captures/scene%20final.png'>{'x' * 600}</a>\n")
        with patch("scripts.archive_reference_index.MATCH_LIMIT", 40):
            with self.assertRaisesRegex(ValueError, "oversized reference locator"):
                index(self.home, [str(self.target)], ["repos"])
        self.write(report, "<a href='../captures/scene%20final.png'>View</a>\n")
        result = index(self.home, [str(self.target)], ["repos"])
        self.assertEqual(result["references"][str(self.target)], {"exact": [str(report) + ":1"]})

    def test_producer_output_is_separate_from_an_authored_reference(self):
        target = str(self.home / self.target)
        receipt = str(self.target) + ".capture.json"
        stdout = str(self.target) + ".stdout.log"
        record = {"type": "headless-screenshot-result", "status": "ok", "path": target}
        self.write(receipt, json.dumps({"schemaVersion": 1, "requested": {}, "result": record}))
        self.write(stdout, f"filesystem file: {target}\nfilesystem file: {target}.user-data/fs.json\n"
                           + json.dumps(record))
        self.write("docs/QA.md", f"[Keep for the QA result](<{target}>)\n")
        result = index(self.home, [str(self.target)], ["repos", "docs"])
        self.assertEqual(result["references"][str(self.target)], {
            "exact": ["docs/QA.md:1"],
            "provenance": [receipt + ":1", stdout + ":1", stdout + ":2", stdout + ":3"],
        })

    def test_capture_input_and_unrecognized_logs_remain_references(self):
        target = str(self.home / self.target)
        self.write(str(self.target) + ".capture.json", json.dumps({
            "schemaVersion": 1, "requested": {"input": target},
            "result": {"type": "headless-screenshot-result", "status": "ok", "path": target},
        }))
        self.write(str(self.target) + ".stdout.log", f"filesystem file: {target}\n")
        result = index(self.home, [str(self.target)], ["repos"])
        self.assertEqual(result["references"][str(self.target)], {
            "exact": [str(self.target) + ".capture.json:1", str(self.target) + ".stdout.log:1"],
        })
