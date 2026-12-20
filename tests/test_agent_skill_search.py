"""Exercise offline search as shipped, from outside the working tree."""

from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SEARCH = Path("basaltwater-docs/scripts/search.py")
SCRIPT = Path(__file__).resolve().parents[1] / "common/agent_skills" / SEARCH


class SkillSearchTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def query(self, *args, script=SCRIPT, status=0):
        process = subprocess.run([sys.executable, "-I", str(script), "--json", *args],
                                 capture_output=True, cwd=self.home, timeout=15)
        self.assertEqual(process.returncode, status, (process.stdout, process.stderr))
        reply = json.loads(process.stdout)
        self.assertEqual(reply["ok"], status == 0)
        self.assertEqual(reply["schema_version"], 1)
        return reply

    def test_search_finds_procedures_instead_of_examples(self):
        for query, scope, suffix in [
            ("desktop screenshot", "skills", "basaltwater-desktop/references/interaction.md"),
            ("review threads", "skills", "basaltwater-pull-requests/references/readiness.md"),
            ("lost task receipt", "skills", "basaltwater-agent-tasks/references/scheduling.md"),
            ("OpenCode override", "docs", "agent-skill-access.md"),
            ("How do I see the output of a failed background job?", "skills", "references/tool-output.md"),
            ("playwright held keys", "skills", "references/playwright.md"),
            ("missing skill", "skills", "basaltwater-docs/references/discovery.md"),
        ]:
            with self.subTest(query=query):
                result = self.query("--scope", scope, query)
                self.assertTrue(result["coverage_complete"])
                hit = result["items"][0]
                self.assertTrue(Path(hit["path"]).as_posix().endswith(suffix), hit)
                lines = Path(hit["path"]).read_text(encoding="utf-8").splitlines()
                self.assertLessEqual(hit["line"], hit["match_line"])
                self.assertLessEqual(hit["match_line"], hit["end_line"])
                self.assertIn(hit["excerpt"], lines[hit["match_line"] - 1])
                if scope == "skills":
                    self.assertTrue(Path(hit["entrypoint"]).is_file())
                    self.assertTrue(Path(hit["path"]).is_relative_to(Path(hit["entrypoint"]).parent))
                else:
                    self.assertIsNone(hit["entrypoint"])
        hit = self.query("--scope", "all", "--", "--installation-context")["items"][0]
        self.assertIn("--installation-context", hit["excerpt"])

    @unittest.skipIf(os.name == "nt", "Linux setup")
    def test_catalog_install_upgrade_and_drift(self):
        from common.agent_steps import install_managed_agent_skills
        from lib.agent_skill_bundles import SKILL_CATALOG_PROVIDERS

        account = type("Account", (), dict(pw_dir=str(self.home), pw_uid=os.getuid(), pw_gid=os.getgid()))
        tools = ["codex", "opencode", "claude", "antigravity"]
        with patch("common.agent_steps.pwd.getpwnam", return_value=account), patch("os.chown"):
            install_managed_agent_skills("agent", tools, ("basaltwater-project-development",))
            self.assertTrue(install_managed_agent_skills("agent", tools))
            self.assertFalse(install_managed_agent_skills("agent", tools))
        for directory, _ in SKILL_CATALOG_PROVIDERS:
            root = self.home / directory / "skills"
            script = root / SEARCH
            bundle = root / "basaltwater-pull-requests"
            (bundle / "references/personal.md").write_text("personalmarker")
            self.assertEqual(self.query("personalmarker", script=script)["total"], 0)
            hit = self.query("merge readiness", "--skill", "pull-requests", script=script)["items"][0]
            self.assertEqual(Path(hit["path"]), bundle / "references/readiness.md")
            self.assertEqual(self.query("--scope", "docs", "merge", script=script, status=2)["issue"], "invalid_input")
            Path(hit["path"]).write_text("personalmarker")
            result = self.query("personalmarker", script=script)
            self.assertFalse(result["coverage_complete"])
            self.assertEqual(result["items"], [])
            self.assertEqual(self.query("credentials", "--skill", "desktop", script=script, status=1)["issue"],
                             "unavailable")

    def test_windows_inventory_uses_bom_backslashes_and_uppercase_hashes(self):
        script = self.home / SEARCH
        script.parent.mkdir(parents=True)
        shutil.copyfile(SCRIPT, script)
        bundle = self.home / "basaltwater-demo"
        (bundle / "references").mkdir(parents=True)
        files = {"SKILL.md": "---\nname: basaltwater-demo\nmetadata:\n  managed-by: basaltwater\n---\n# Demo\n",
                 "references/steps.MD": "# Guide\n## One\n```sh\n# Example\n```\nLookup α\n## Two\nLookup β\n"}
        files["references/table.md"] = "# Table\n| " + "x" * 220 + " | --flag-example |"
        hashes = {}
        for name, text in files.items():
            data = text.replace("\n", "\r\n").encode()
            (bundle / name).write_bytes(data)
            hashes[name.replace("/", "\\")] = sha256(data).hexdigest().upper()
        inventory = bundle / ".basaltwater-windows-files.json"
        inventory.write_text(json.dumps(dict(Version=1, Complete=True, Files=hashes)), encoding="utf-8-sig")
        table = self.query("--", "--flag-example", script=script)
        self.assertIn("--flag-example", table["items"][0]["excerpt"])
        first = self.query("lookup", "--limit", "1", script=script)
        self.assertTrue(first["output_truncated"])
        self.assertEqual(first["items"][0]["heading"], "Guide / One")
        self.assertEqual(first["items"][0]["end_line"], 6)
        last = self.query("lookup", "--offset", str(first["next_offset"]), script=script)
        self.assertEqual(last["items"][0]["line"], 7)
        self.assertIsNone(last["next_offset"])
        if os.name == "nt":
            return
        path = bundle / "references/steps.MD"
        path.rename(self.home / "outside")
        path.symlink_to(self.home / "outside")
        self.query("lookup", script=script, status=1)

    def test_invalid_input(self):
        for args in (("!",), ("term", "--limit", "21"), ("a", "--skill", "../personal")):
            self.assertEqual(self.query(*args, status=2)["issue"], "invalid_input")
