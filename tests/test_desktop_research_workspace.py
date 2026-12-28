"""Offline research selections behave the same in plain folders and Git worktrees."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import hashlib
from io import StringIO
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from desktop import research_workspace as research
from desktop import run_checkpoint
from lib import desktop_cli


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.root / "project"
        self.source = self.folder / "research.json"
        self.store = self.root / "private"
        self.folder.mkdir()
        (self.folder / "app").mkdir()
        self.brief = self.folder / "app" / "plan.md"
        self.brief.write_bytes("Export hand 🎨\r\n".encode())
        self.reference = self.folder / "notes.txt"
        self.reference.write_text("Inspect the label")
        self.entry = {"brief": "app/plan.md", "references": ["notes.txt"]}
        self.data = {"schema_version": 1, "workspace_id": "personal",
                     "subjects": {"editor": self.entry, "game": {"brief": "unavailable.md"}}}
        self.source.write_text(json.dumps(self.data))
        self.parser = argparse.ArgumentParser()
        desktop_cli.add_desktop_subparser(self.parser.add_subparsers())

    def cli(self, *args, status=0):
        argv = ["desktop", "evidence", *map(str, args), "--json"]
        with redirect_stdout(output := StringIO()):
            code = desktop_cli.run_desktop_command(self.parser.parse_args(argv))
        self.assertEqual(code, status, output.getvalue())
        return json.loads(output.getvalue())

    def bind(self):
        return self.cli("workspace", self.source, "--subject", "editor", "--bind-store", self.store)

    def start(self, digest, *extra, status=0):
        return self.cli("run", "start", "--run-id", "check", "--attempt-id", "first", "--phase", "review",
                        "--research-map", self.source, "--subject", "editor", "--selection-sha256", digest,
                        "--store", self.store, *extra, status=status)

    def lookup(self):
        return self.cli("workspace", self.source, "--subject", "editor", "--store", self.store,
                        "--run-id", "check", "--attempt-id", "first")

    def test_review_then_start_rechecks_exact_files_and_preserves_snapshots(self):
        report = self.cli("workspace", self.source, "--subject", "editor")
        self.assertEqual(report["store_state"], "unselected")
        self.assertFalse(report["input_authority"])
        self.assertFalse(self.store.exists())
        self.assertEqual(report["files"][0]["sha256"], hashlib.sha256(self.brief.read_bytes()).hexdigest())
        (self.folder / ".git").mkdir()
        selected = self.bind()
        digest = selected["selection_sha256"]
        self.assertEqual(digest, report["selection_sha256"])
        self.assertEqual(self.lookup()["attempt_state"], "absent")
        self.reference.write_text("Changed")
        self.start(digest, status=2)
        self.assertEqual(self.lookup()["attempt_state"], "absent")
        self.reference.write_text("Inspect the label")
        original = self.start(digest)
        ledger = Path(original["artifact"])
        self.assertEqual(ledger.parent, Path(self.lookup()["attempt_directory"]))
        self.assertEqual((ledger.parent / "brief.md").read_bytes(), self.brief.read_bytes())
        self.assertEqual((ledger.parent / "reference-01.md").read_bytes(), self.reference.read_bytes())
        self.assertNotIn(str(self.folder), ledger.read_text())
        self.assertTrue(original["workspace"]["verified"])
        self.start(digest, status=2)
        self.reference.unlink()
        self.assertEqual(self.lookup()["attempt_state"], "present")
        self.assertTrue(self.cli("run", "finish", ledger)["finished"])
        shutil.rmtree(self.folder)
        self.assertTrue(self.cli("run", "show", ledger)["workspace"]["verified"])
        ledger.with_name("brief.md").write_text("edited")
        ledger.with_name("reference-01.md").unlink()
        reopened = self.cli("run", "show", ledger)
        self.assertEqual(reopened["brief"]["state"], "mismatched")
        self.assertFalse(reopened["workspace"]["verified"])
        self.assertEqual(reopened["workspace"]["files"][1]["state"], "unavailable")
        self.assertTrue(reopened["finished"])

    def test_copies_cannot_reconnect_or_rebind_existing_directory(self):
        digest = self.bind()["selection_sha256"]
        self.start(digest, "--output", self.root / "other", status=2)
        self.start(digest, "--brief", self.brief, status=2)
        duplicate = self.root / "duplicate"
        shutil.copytree(self.folder, duplicate)
        copied = duplicate / self.source.name
        self.assertEqual(research.inspect(str(copied), "editor")["selection_sha256"], digest)
        for source, store in ((copied, self.store), (self.source, self.root / "copy")):
            if not store.exists():
                shutil.copytree(self.store, store)
            with self.assertRaises(ValueError):
                research.inspect(str(source), "editor", store=str(store))
        with self.assertRaises(FileExistsError):
            research.inspect(str(self.source), "editor", bind_store=str(self.store))
        self.store.chmod(0o755)
        with self.assertRaises(ValueError):
            research.inspect(str(self.source), "editor", store=str(self.store))

    def test_only_read_selected_canonical_text_and_reject_ambiguous_json(self):
        script = self.folder / "hook.py"
        script.write_text("raise Exception()")
        (self.folder / "alias.md").symlink_to(self.brief)
        for filename in ("alias.md", "../outside.md", str(self.brief), "app/plan.md", "hook.py", None):
            with self.subTest(name=filename), self.assertRaises(ValueError):
                self.entry["references"] = [filename]
                self.source.write_text(json.dumps(self.data))
                research.inspect(str(self.source), "editor")
        self.source.write_text('{"schema_version":1, "schema_version":1}')
        with self.assertRaises(ValueError):
            research.inspect(str(self.source), "editor")

    def test_reject_store_inside_project_and_tampered_ledger(self):
        with self.assertRaises(ValueError):
            research.inspect(str(self.source), "editor", bind_store=str(self.folder / "out"))
        first = self.start(self.bind()["selection_sha256"])
        ledger = Path(first["artifact"])
        data = json.loads(ledger.read_bytes())
        data["workspace"]["files"][0]["artifact"] = "../other"
        ledger.write_text(json.dumps(data))
        with self.assertRaises(ValueError):
            run_checkpoint.update(str(ledger))
