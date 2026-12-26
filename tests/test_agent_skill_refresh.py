"""Refresh installed skills from source without setup, root or provider launches."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from lib.agent import skill_catalog as catalog
from lib.agent import skill_refresh as refresh
from lib.agent.cli import add_agent_subparser, run_agent_command
from lib.agent.skill_bundles import install_skill_bundle

ENTRYPOINT = "---\nmetadata:\n  managed-by: basaltwater\n---\n"


class SkillRefreshTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = root / "home"
        self.home.mkdir()
        self.sources = root / "checkout/common/agent_skills"
        self.enterContext(patch.object(catalog, "SOURCE_ROOT", self.sources))
        self.enterContext(patch("lib.agent.skill_bundles.os.chown"))
        self.enterContext(patch("lib.atomic_io.os.fchown"))
        self.enterContext(patch.object(refresh.Path, "home", return_value=self.home))
        for name in ("basaltwater-one", "basaltwater-two"):
            (self.sources / name / "references").mkdir(parents=True)
            self.write_source(name, "First")
            for directory in (".agents", ".claude"):
                self.install(name, directory)

    def write_source(self, name: str, text: str) -> None:
        (self.sources / name / "SKILL.md").write_text(f"{ENTRYPOINT}{text}\n")
        (self.sources / name / "references/guide.md").write_text(f"{text} guide\n")

    def installed(self, name: str, directory: str = ".agents") -> Path:
        return self.home / directory / "skills" / name

    def install(self, name: str, directory: str) -> None:
        self.installed(name, directory).parent.mkdir(parents=True, exist_ok=True)
        install_skill_bundle(self.sources / name, self.installed(name, directory), os.getuid(), os.getgid())

    def guide(self, name: str, directory: str = ".agents") -> str:
        return (self.installed(name, directory) / "references/guide.md").read_text()

    def run_command(self, *arguments: str) -> tuple[int, str]:
        parser = argparse.ArgumentParser()
        add_agent_subparser(parser.add_subparsers())
        args = parser.parse_args(["agent", "skills", "refresh", *arguments])
        output = io.StringIO()
        with redirect_stdout(output):
            status = run_agent_command(args)
        return status, output.getvalue()

    def outcomes(self, *arguments: str) -> tuple[int, dict[tuple[str, str], str]]:
        status, output = self.run_command("--json", *arguments)
        report = json.loads(output)
        self.assertEqual(report["ok"], status == 0)
        return status, {(Path(skill["path"]).parents[1].name, skill["name"].removeprefix("basaltwater-")):
                        skill["outcome"] for skill in report["skills"]}

    def test_retires_the_old_generated_antigravity_manifest(self) -> None:
        self.install("basaltwater-one", ".gemini/config")
        manifest = self.home / ".gemini/config/skills.json"
        manifest.write_text(json.dumps({"entries": [
            {"path": str(self.home / ".agents/skills"), "include_only": ["basaltwater-one"]}]}))
        status, output = self.run_command("--dry-run")
        self.assertEqual(status, 0)
        self.assertIn(f"Would remove the old generated Antigravity skill list {manifest}", output)
        self.assertTrue(manifest.exists())
        status, output = self.run_command("--json")
        self.assertEqual((status, json.loads(output)["retired_manifest"]), (0, str(manifest)))
        self.assertFalse(manifest.exists())
        self.assertIsNone(json.loads(self.run_command("--json")[1])["retired_manifest"])

    def test_updates_every_provider_copy_and_then_reports_current(self) -> None:
        self.write_source("basaltwater-one", "Second")
        status, outcomes = self.outcomes()
        self.assertEqual(status, 0)
        self.assertEqual(outcomes, {(".agents", "one"): "updated", (".claude", "one"): "updated",
                                    (".agents", "two"): "current", (".claude", "two"): "current"})
        self.assertEqual(self.guide("basaltwater-one"), "Second guide\n")
        self.assertEqual(self.guide("basaltwater-one", ".claude"), "Second guide\n")
        self.assertEqual(set(self.outcomes()[1].values()), {"current"})

    def test_dry_run_and_name_selection_leave_other_files_alone(self) -> None:
        for name in ("basaltwater-one", "basaltwater-two"):
            self.write_source(name, "Second")
        status, output = self.run_command("--dry-run")
        self.assertEqual((status, output.count("Would update")), (0, 4))
        self.assertNotIn("Restart", output)
        self.assertEqual(self.guide("basaltwater-one"), "First guide\n")
        # Skill search accepts the short name too.
        self.assertEqual(self.outcomes("two")[1], {(".agents", "two"): "updated", (".claude", "two"): "updated"})
        self.assertEqual(self.guide("basaltwater-one"), "First guide\n")

    def test_an_edited_file_blocks_only_its_own_skill_copy(self) -> None:
        edited = self.installed("basaltwater-one") / "references/guide.md"
        edited.write_text("My notes\n")
        for name in ("basaltwater-one", "basaltwater-two"):
            self.write_source(name, "Second")
        status, output = self.run_command()
        self.assertEqual(status, 1)
        self.assertIn(f"Unchanged {self.installed('basaltwater-one')}: Refusing to replace personal or modified", output)
        self.assertIn("1 skill copy was left unchanged", output)
        self.assertEqual(edited.read_text(), "My notes\n")
        self.assertEqual(self.guide("basaltwater-one", ".claude"), "Second guide\n")
        self.assertEqual(self.guide("basaltwater-two"), "Second guide\n")

    def test_never_adds_skills_or_adopts_personal_directories(self) -> None:
        self.write_source("basaltwater-one", "Second")
        (self.installed("basaltwater-one") / "SKILL.md").write_text("Personal instructions\n")
        directory = self.installed("basaltwater-one", ".claude")
        for path in (directory / "references/guide.md", directory / "SKILL.md", directory / ".basaltwater-files.json"):
            path.unlink()
        (directory / "notes.txt").write_text("Mine\n")
        (self.sources / "basaltwater-new").mkdir()
        (self.sources / "basaltwater-new/SKILL.md").write_text(ENTRYPOINT)
        status, outcomes = self.outcomes()
        self.assertEqual(status, 1)
        self.assertEqual((outcomes[".agents", "one"], outcomes[".claude", "one"]), ("skipped", "blocked"))
        self.assertEqual((self.installed("basaltwater-one") / "SKILL.md").read_text(), "Personal instructions\n")
        self.assertFalse((directory / "SKILL.md").exists())
        self.assertFalse(self.installed("basaltwater-new").exists())

    def test_repairs_an_interrupted_delivery(self) -> None:
        (self.installed("basaltwater-one") / "SKILL.md").unlink()
        status, outcomes = self.outcomes("one")
        self.assertEqual((status, outcomes[".agents", "one"]), (0, "updated"))
        self.assertTrue((self.installed("basaltwater-one") / "SKILL.md").is_file())

    def test_unknown_missing_and_foreign_catalogs_explain_the_next_step(self) -> None:
        status, output = self.run_command("three")
        self.assertEqual((status, output), (2, "Error: Unknown skill: basaltwater-three\n"))
        with patch.object(refresh.os, "geteuid", return_value=os.getuid() + 1):
            status, output = self.run_command("--json")
        self.assertEqual((status, json.loads(output)["issue"]), (1, "permission_denied"))
        empty = self.home / "empty"
        empty.mkdir()
        with patch.object(refresh.Path, "home", return_value=empty):
            status, output = self.run_command()
        self.assertEqual(status, 1)
        self.assertIn("Run setup with a coding agent", output)


if __name__ == "__main__":
    unittest.main()
