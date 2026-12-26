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
            ("Where are my skills installed?", "skills", "basaltwater-docs/references/discovery.md"),
            ("How do I get a screenshot of the desktop?", "skills", "basaltwater-desktop/references/interaction.md"),
            ("How to retry a failed task", "skills", "basaltwater-agent-tasks/references/scheduling.md"),
            ("How do I fix failed checks?", "skills", "basaltwater-pull-requests/references/monitoring.md"),
            ("What is blocking this PR?", "skills", "basaltwater-pull-requests/references/readiness.md"),
            ("What changed on this branch?", "skills", "basaltwater-catch-up/references/branch-status.md"),
            ("inspect a failed scheduled task", "skills", "basaltwater-agent-tasks/references/scheduling.md"),
            ("Electron smoke test", "skills", "references/electron-testing.md"),
            ("Electron smoke test", "all", "references/electron-testing.md"),
            ("search.py", "skills", "basaltwater-docs/SKILL.md"),
            ("Basaltwater agent instructions", "docs", "AGENTS.md"),
            ("Build webhooks over Cloudflare Tunnel", "docs", "web/config/webhook_cloudflare_setup.md"),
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
                if scope in ("skills", "all"):
                    self.assertTrue(Path(hit["entrypoint"]).is_file())
                    self.assertTrue(Path(hit["path"]).is_relative_to(Path(hit["entrypoint"]).parent))
                else:
                    self.assertIsNone(hit["entrypoint"])
        hit = self.query("--scope", "all", "--", "--installation-context")["items"][0]
        self.assertIn("--installation-context", hit["excerpt"])
        self.assertFalse(hit["partial"])
        self.assertTrue(self.query("Electron absentkeyword")["items"][0]["partial"])
        self.assertEqual(self.query("--", "--installation-context-typo")["items"], [])

    def test_task_queries_surface_focused_sections_across_platforms(self):
        for query, filename, heading in (
            ("Record a Godot game on native Windows with application audio", "windows-process-audio.md",
             "Record application audio from a supervised game"),
            ("Where should I run a disposable rootless Podman build?", "containers.md", "Choose the test host"),
            ("How do I recover the result of a failed background command?", "tool-output.md", "Keep the original run"),
        ):
            with self.subTest(query=query):
                result = self.query("--scope", "all", query)
                hit = result["items"][0]
                self.assertEqual(Path(hit["path"]).name, filename, result["items"])
                self.assertTrue(hit["heading"].endswith(heading), hit)
        result = self.query("--scope", "all", "Record a Godot game on native Windows with application audio")
        self.assertTrue(result["items"][0]["partial"])
        self.assertIn("godot", result["items"][0]["missing_terms"])
        self.assertNotIn("windows", result["items"][0]["missing_terms"])

    def test_everyday_questions_find_guides_that_use_other_words(self):
        for query, scope, expected in (
            ("How do I run the tests?", "all", "contributing/checks.md"),
            ("add a new CLI command", "all", "contributing/common-changes.md"),
            ("My disk is full", "all", "references/diagnostics.md"),
            ("upgrading the codex CLI", "skills", "agent-operations/references/readiness.md"),
            ("commit and push", "all", "references/publishing.md"),
            ("clean up old docker images", "skills", "references/containers.md"),
            ("make the landing page look less generic", "skills", "basaltwater-frontend-design/SKILL.md"),
            ("match a screenshot reference", "skills", "basaltwater-frontend-design/SKILL.md"),
            ("dashboard layout without cards", "skills", "frontend-design/references/web-applications.md"),
        ):
            with self.subTest(query=query):
                items = self.query("--scope", scope, "--limit", "3", query)["items"]
                self.assertTrue(any(Path(item["path"]).as_posix().endswith(expected) for item in items), items)
        # Report the words in the question, not their stems or related terms.
        hit = self.query("upgrading absentkeywords")["items"][0]
        self.assertIn("absentkeywords", hit["missing_terms"])
        self.assertTrue(set(hit["missing_terms"]) <= {"upgrading", "absentkeywords"})

    def test_other_forms_of_a_word_match_without_the_plain_one(self):
        script = self.home / "common/agent_skills" / SEARCH
        script.parent.mkdir(parents=True)
        shutil.copy2(SCRIPT, script)
        guide = script.parents[2] / "basaltwater-example/SKILL.md"
        guide.parent.mkdir()
        lines = ["# Example", "Policies apply here.", "Signed in already.", "It was stopped.", "Caches fill up."]
        guide.write_text("\n\n## Part\n\n".join(lines) + "\n", encoding="utf-8")
        for query, line in (("policy", lines[1]), ("log in", lines[2]), ("login", lines[2]),
                            ("stopping", lines[3]), ("cache", lines[4])):
            with self.subTest(query=query):
                self.assertEqual([hit["excerpt"] for hit in self.query(query, script=script)["items"]], [line])

    def test_path_narrows_the_checkout_scope_from_another_working_directory(self):
        for prefix in ("docs/workstations/", r".\docs\workstations"):
            with self.subTest(prefix=prefix):
                result = self.query("--scope", "docs", "--path", prefix, "Godot project qualification")
                self.assertEqual(Path(result["items"][0]["path"]).name, "windows-game-development.md")
                expected = SCRIPT.parents[4] / "docs/workstations"
                self.assertTrue(all(Path(hit["path"]).is_relative_to(expected) for hit in result["items"]))
        exact = self.query("--scope", "all", "--path", "docs/workstations/windows-wsl.md", "refresh")
        self.assertEqual(exact["files"], 1)
        self.assertTrue(exact["items"])
        self.assertEqual(self.query("--scope", "docs", "--path", "docs/workstation", "Godot", status=1)["issue"],
                         "unavailable")

    @unittest.skipIf(os.name == "nt", "Ubuntu WSL setup")
    def test_search_in_the_wsl_setup_catalog(self):
        from common.wsl_steps import WSL_SKILL_NAMES, install_wsl_agent_skills
        from lib.config import SetupConfig

        config = SetupConfig(host="localhost", username="agent", system_type="server_wsl",
                             machine_type="wsl", agent_tools=["codex"])
        account = type("Account", (), dict(pw_dir=str(self.home), pw_uid=os.getuid(), pw_gid=os.getgid()))
        with patch("common.agent_steps.pwd.getpwnam", return_value=account), patch("os.chown"):
            install_wsl_agent_skills(config)
        script = self.home / ".agents/skills" / SEARCH
        listing = self.query("--list", "--limit", "20", script=script)
        self.assertTrue(listing["coverage_complete"])
        self.assertEqual({item["heading"] for item in listing["items"]}, set(WSL_SKILL_NAMES))
        update = self.query("--path", r"basaltwater-docs\references", "refresh WSL saved source", script=script)
        self.assertTrue(update["coverage_complete"])
        self.assertIn("Ubuntu WSL provider", update["items"][0]["heading"])

    def test_browse_skills_then_one_outline(self):
        paths = []
        offset = 0
        while offset is not None:
            page = self.query("--list", "--offset", str(offset), "--limit", "12")
            for item in page["items"]:
                entry = Path(item["path"])
                self.assertEqual(item["heading"], entry.parent.name)
                self.assertIn("description: " + item["excerpt"], entry.read_text(encoding="utf-8"))
                paths.append(entry)
            offset = page["next_offset"]
        self.assertEqual(paths, sorted(SCRIPT.parents[2].glob("basaltwater-*/SKILL.md")))
        outline = self.query("--list", "--skill", "basaltwater-pull-requests")
        self.assertEqual(Path(outline["items"][0]["path"]).name, "SKILL.md")
        guide = next(item for item in outline["items"] if item["path"].endswith("monitoring.md"))
        self.assertIn("GitHub outside T3", guide["excerpt"])
        self.assertEqual(guide["entrypoint"], outline["items"][0]["path"])
        selected = self.query("--list", "--path",
                              "common/agent_skills/basaltwater-pull-requests/references/monitoring.md")
        self.assertEqual(selected["files"], 1)
        self.assertEqual(selected["total"], 1)
        self.assertEqual(Path(selected["items"][0]["path"]).name, "monitoring.md")
        self.assertEqual(selected["items"][0]["entrypoint"], outline["items"][0]["path"])

    @unittest.skipIf(os.name == "nt", "Linux setup")
    def test_catalog_install_upgrade_and_drift(self):
        from common.agent_steps import install_managed_agent_skills
        from lib.agent.skill_bundles import SKILL_CATALOG_PROVIDERS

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
            guides = self.query("--list", "--skill", "pull-requests", "--limit", "20", script=script)
            self.assertNotIn("personal.md", str(guides))
            self.assertTrue(all(Path(row["path"]).is_relative_to(bundle) for row in guides["items"]))
            hit = self.query("merge readiness", "--skill", "pull-requests", script=script)["items"][0]
            self.assertEqual(Path(hit["path"]), bundle / "references/readiness.md")
            self.assertEqual(self.query("--scope", "docs", "merge", script=script, status=2)["issue"], "invalid_input")
            Path(hit["path"]).write_text("personalmarker")
            result = self.query("personalmarker", script=script)
            self.assertFalse(result["coverage_complete"])
            self.assertEqual(result["items"], [])
            self.assertEqual(self.query("credentials", "--skill", "desktop", script=script, status=1)["issue"],
                             "unavailable")

    @unittest.skipIf(os.name == "nt", "Linux symlink fixture")
    def test_linked_skill_directory_reports_incomplete_coverage(self):
        from lib.agent.skill_bundles import install_skill_bundle

        root = self.home / ".agents/skills"
        root.mkdir(parents=True)
        with patch("os.chown"):
            install_skill_bundle(SCRIPT.parents[2] / "basaltwater-docs", root / "basaltwater-docs",
                                 os.getuid(), os.getgid())
        (root / "basaltwater-linked").symlink_to(self.home / "missing")
        result = self.query("--list", script=root / SEARCH)
        self.assertFalse(result["coverage_complete"])
        self.assertEqual(result["skipped"], 1)
        (root / "basaltwater-linked").unlink()
        bundle = root / "basaltwater-broken"
        bundle.mkdir()
        (bundle / ".basaltwater-files.json").symlink_to(self.home / "missing")
        result = self.query("--list", script=root / SEARCH)
        self.assertFalse(result["coverage_complete"])
        self.assertEqual(result["skipped"], 1)

    def test_installed_search_respects_the_installers_front_matter_boundary(self):
        from lib.agent.skill_metadata import has_managed_metadata, skill_front_matter

        script = self.home / SEARCH
        script.parent.mkdir(parents=True)
        shutil.copyfile(SCRIPT, script)
        bundle = self.home / "basaltwater-demo"
        bundle.mkdir()
        inventory = bundle / ".basaltwater-files.json"
        inventory.write_text(json.dumps(dict(version=1, complete=True, files={})))
        inventory.chmod(0o600)
        marker = "name: basaltwater-demo\nmetadata:\n  managed-by: basaltwater\n"
        for header in (marker, marker.replace("metadata:", "metadata:\n  version: 1"),
                       "---\n" + marker, "...\n" + marker, "```yaml\n" + marker):
            with self.subTest(header=header):
                text = "---\n" + header + "---\n# Test\ndescription: Body example\n"
                entrypoint = bundle / "SKILL.md"
                entrypoint.write_text(text)
                entrypoint.chmod(0o644)
                expected = has_managed_metadata(skill_front_matter(text)[0])
                result = self.query("--list", script=script, status=0 if expected else 1)
                if expected:
                    self.assertEqual(result["items"][0]["excerpt"], "")

    @unittest.skipIf(os.name == "nt", "Linux catalog ownership and modes")
    def test_installed_search_accepts_legacy_inventory_and_rejects_unsafe_files(self):
        from lib.agent.skill_catalog import inspect_skill_catalogs
        from lib.agent.skill_bundles import install_skill_bundle

        root = self.home / ".agents" / "skills"
        root.mkdir(parents=True)
        for name in ("basaltwater-docs", "basaltwater-catch-up"):
            with patch("os.chown"):
                install_skill_bundle(SCRIPT.parents[2] / name, root / name, os.getuid(), os.getgid())
        script = root / SEARCH
        bundle = root / "basaltwater-catch-up"
        inventory = bundle / ".basaltwater-files.json"
        record = json.loads(inventory.read_bytes())
        del record["complete"]
        inventory.write_text(json.dumps(record))
        hit = self.query("What changed on this branch?", script=script)
        self.assertTrue(hit["coverage_complete"])
        self.assertEqual(Path(hit["items"][0]["path"]), bundle / "references/branch-status.md")
        for path in (bundle / "SKILL.md", bundle / "references/branch-status.md", inventory):
            with self.subTest(path=path.name):
                original_mode = path.stat().st_mode & 0o777
                path.chmod(0o664)
                comparison = inspect_skill_catalogs(str(self.home), names={bundle.name})
                self.assertEqual(comparison["catalogs"][0]["skills"][0]["status"], "unsafe")
                result = self.query("--list", script=script)
                self.assertFalse(result["coverage_complete"])
                self.assertNotIn(bundle.name, [item["heading"] for item in result["items"]])
                path.chmod(original_mode)
        for updates in ({"complete": False}, {"pending": {}}, {"version": True}):
            inventory.write_text(json.dumps({**record, **updates}))
            self.query("--list", "--skill", bundle.name, script=script, status=1)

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
            path = bundle / name
            path.write_bytes(data)
            path.chmod(0o644)
            hashes[name.replace("/", "\\")] = sha256(data).hexdigest().upper()
        inventory = bundle / ".basaltwater-windows-files.json"
        inventory.write_text(json.dumps(dict(Version=1, Complete=True, Files=hashes)), encoding="utf-8-sig")
        inventory.chmod(0o600)
        table = self.query("--", "--flag-example", script=script)
        self.assertIn("--flag-example", table["items"][0]["excerpt"])
        for flag in ("--flag", "-flag-example", "--FLAG-example", "--flag-examples"):
            self.assertEqual(self.query("--", flag, script=script)["total"], 0)
        outline = self.query("--list", "--skill", "demo", script=script)
        self.assertEqual(outline["total"], 3)
        self.assertNotIn("Example", str(outline))
        first = self.query("lookup", "--limit", "1", script=script)
        self.assertTrue(first["output_truncated"])
        self.assertEqual(first["items"][0]["heading"], "Guide / One")
        self.assertEqual(first["items"][0]["end_line"], 6)
        last = self.query("lookup", "--offset", str(first["next_offset"]), script=script)
        self.assertEqual(last["items"][0]["line"], 7)
        self.assertIsNone(last["next_offset"])
        selected = self.query("--path", r"basaltwater-demo\references\steps.MD", "lookup", script=script)
        self.assertEqual(selected["files"], 1)
        self.assertEqual(selected["total"], 2)
        listing = self.query("--list", "--path", r"basaltwater-demo\references\steps.MD", script=script)
        self.assertEqual(listing["total"], 1)
        # Windows TEMP can spell the path with an 8.3 alias.
        self.assertEqual(listing["items"][0]["entrypoint"], str((bundle / "SKILL.md").resolve(strict=True)))
        inventory.write_text(json.dumps(dict(Version=1, Files=hashes)), encoding="utf-8-sig")
        self.query("lookup", script=script, status=1)
        inventory.write_text(json.dumps(dict(Version=1, Complete=True, Files=hashes)), encoding="utf-8-sig")
        if os.name == "nt":
            return
        path = bundle / "references/steps.MD"
        path.rename(self.home / "outside")
        path.symlink_to(self.home / "outside")
        self.query("lookup", script=script, status=1)

    def test_invalid_input(self):
        for args in ((), ("!",), ("term", "--limit", "21"), ("a", "--skill", "../personal"),
                     ("--list", "query"), ("--list", "--scope", "docs"), ("--list", "--skill", ""),
                     ("term", "--path", "docs/../docs"), ("term", "--path", r"C:\checkout\docs"),
                     ("term", "--path", "/docs"), ("term", "--path", r"\\example\docs")):
            self.assertEqual(self.query(*args, status=2)["issue"], "invalid_input")
