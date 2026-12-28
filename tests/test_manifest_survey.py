"""Survey realistic checkouts and keep the adoption skill's examples usable."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

from basaltwater import create_basaltwater_parser
from lib.manifest_init import add_project_manifest_subparser, run_project_manifest_command
from lib.manifest_survey import FILES

REFERENCES = Path(__file__).resolve().parents[1] / "common/agent_skills/basaltwater-project-adoption/references"


class SurveyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "fable"
        self.root.mkdir()
        self.git("init", "--quiet")
        self.parser = argparse.ArgumentParser()
        add_project_manifest_subparser(self.parser.add_subparsers())

    def git(self, *arguments):
        subprocess.run(["git", "-C", str(self.root), "-c", "user.name=Test", "-c", "user.email=test@example.com",
                        "-c", "commit.gpgsign=false", *arguments], check=True, capture_output=True)

    def write(self, path, content):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content if isinstance(content, str) else json.dumps(content))

    def init_publishing(self):
        args = self.parser.parse_args(["manifest", "init-publishing", str(self.root), "--itch", "studio/fable",
                                       "--testing-itch", "studio/fable-test", "--channel", "web=fable-{version}.zip"])
        with redirect_stdout(StringIO()):
            self.assertEqual(run_project_manifest_command(args), 0)

    def run_survey(self, *options, path=None):
        args = self.parser.parse_args(["manifest", "survey", str(path or self.root), *options])
        with redirect_stdout(StringIO()) as output:
            status = run_project_manifest_command(args)
        return status, output.getvalue()

    def survey(self, path=None):
        status, output = self.run_survey("--json", path=path)
        self.assertEqual(status, 0, output)
        result = json.loads(output)
        self.assertEqual((result["ok"], result["schema_version"]), (True, 1))
        self.items = {item["name"]: item for item in result["items"]}
        self.assertEqual(result["finding_count"], sum(len(item.get("findings", [])) for item in result["items"]))
        return result

    def findings(self, name):
        self.survey()
        return "\n".join(self.items[name]["findings"])

    def test_untouched_project_gets_reasons_and_parseable_next_commands(self):
        self.write("package.json", {"scripts": {"build": "touch sentinel", "check": "touch sentinel"},
                                    "devDependencies": {"vite": "1"}})
        self.write(".github/workflows/ci.yml", "on: push\n")
        self.write(".gitignore", "/dist/\nnode_modules/\n/artifacts/*\n!/artifacts/.gdignore\n.claude/\n.codex/\n")
        for directory in ("dist", "node_modules", "artifacts", "src", ".claude", ".codex"):
            (self.root / directory).mkdir()
        before = sorted(self.root.rglob("*"))
        result = self.survey(path=self.root / "src")
        self.assertEqual(result["repository"], str(self.root))
        self.assertEqual(result["native_ci"], [".github/workflows/ci.yml"])
        self.assertEqual([name for name in self.items if name != "node"], list(FILES))
        for name in FILES:
            self.assertEqual(self.items[name]["status"], "absent")
            self.assertTrue(self.items[name]["add_when"])
        self.assertEqual(self.items["build"]["detected_kind"], "node-site")
        self.assertEqual(self.items["cleanup"]["unlisted_output"], ["artifacts", "dist"])
        self.assertIn("Pin the Node release", self.items["node"]["findings"][0])
        self.assertEqual(self.items["build"]["next_argv"][:3], ["basaltw", "manifest", "init"])
        self.parser.parse_args(self.items["build"]["next_argv"][1:])
        self.assertEqual(sorted(path for path in self.root.rglob("*") if ".git/" not in str(path)),
                         [path for path in before if ".git/" not in str(path)])

    def test_skill_examples_form_a_project_without_findings(self):
        examples = {name: re.findall(r"(?ms)^```(\w+)\n(.*?)^```", (REFERENCES / f"{name}.md").read_text())
                    for name in ("project-files", "build-ci", "cleanup")}
        def block(name, language, index=0):
            return [body for kind, body in examples[name] if kind == language][index]
        self.write("AGENTS.md", block("project-files", "markdown"))
        self.write("CLAUDE.md", "# Notes\n\n@AGENTS.md\n")
        self.write("CONTRIBUTING.md", "# Contribute\n")
        self.write("docs/basaltwater.md", "# Integration\n")
        self.write("basaltwater-agent.json", block("project-files", "json"))
        self.write("t3.json", block("project-files", "json", 1))
        self.write(".gitignore", block("project-files", "gitignore") + "/dist/\n/artifacts/*\n")
        self.write("basaltwater.json", block("build-ci", "json"))
        self.write(".basaltwater/cleanup.json", block("cleanup", "json"))
        self.init_publishing()
        self.write("package.json", {"scripts": {"build": "vite build", "check:ci": "vitest run"}})
        self.write(".node-version", "24.22.1\n")
        self.git("add", "--all")
        result = self.survey()
        self.assertEqual([finding for item in result["items"] for finding in item["findings"]], [])
        commands = create_basaltwater_parser()[0]
        for item in result["items"]:
            if "next_argv" in item:
                self.assertEqual(item["next_argv"][0], "basaltw")
                commands.parse_args(item["next_argv"][1:])
        self.assertEqual({item["status"] for item in result["items"]}, {"configured"})
        self.assertEqual({self.items[name]["git"] for name in FILES}, {"tracked"})
        self.assertTrue(self.items["t3"]["prepares_worktrees"])
        self.assertEqual(self.items["publishing"]["stages"], ["testing", "live"])
        self.assertEqual(self.items["cleanup"]["rules"], ["build-output (generated)", "review-evidence (agent)"])

    def test_commands_that_no_longer_match_the_project(self):
        self.write("package.json", {"scripts": {"check": "eslint ."}})
        self.write("tools/release.py", "")
        self.write(".gitignore", "/out/\n")
        self.write("basaltwater.json", {"version": 1, "components": [], "ci": {"test": [
            {"argv": ["npm", "run", "check"]}, {"argv": ["npm", "run", "verify"]}, {"argv": ["npm", "test"]},
            {"argv": ["npm", "run", "verify", "--workspace", "app"]}, {"argv": ["yarn", "run", "eslint"]},
            {"argv": ["python3", "tools/release.py"]}, {"argv": ["./tools/missing.sh"]},
            {"argv": ["node", "out/test.js"]}, {"argv": ["python3", "-m", "unittest"]}]}})
        self.write("t3.json", '''{ // Comments are valid here.
          "iconPath": "logo.svg",
          "scripts": [
            {"name": "Check", "command": "npm run check && basaltw node exec -- npm run gone > out/log.txt"},
            {"name": "Elsewhere", "command": "cd app && npm run gone"},
            {"name": "Lines", "command": "npm run check\\nnpm run later"},
            {"name": "Windows", "command": "python .\\\\tools\\\\gone.py"},
            {"name": "Home", "command": "~/bin/tool && ./tools/{a,b}.sh"},
            {"name": "Expanded", "command": "env PATH=\\"$PWD/bin:$PATH\\" ./missing"},
          ]}''')
        build = [line for line in self.findings("build").splitlines() if line.startswith("ci.")]
        self.assertEqual(build, ["ci.test step 2: package.json has no 'verify' script.",
                                 "ci.test step 3: package.json has no 'test' script.",
                                 "ci.test step 7: tools/missing.sh does not exist."])
        self.assertEqual(self.items["t3"]["findings"], ["Action Check: package.json has no 'gone' script.",
                                                        "Action Lines: package.json has no 'later' script.",
                                                        "iconPath names a missing file: logo.svg"])

    def test_git_state_of_policies_records_and_output(self):
        self.write(".gitignore", ".basaltwater/\n")
        self.write("build/kept.txt", "")
        policy = {"version": 1, "instructions": "Stop builds.", "rules": [
            {"name": "output", "paths": ["build"], "strategy": "generated", "instructions": "Rebuild it."}]}
        self.write(".basaltwater/cleanup.json", policy)
        self.write("basaltwater-agent.json", {"version": 1, "artifact_directories": ["build"]})
        self.git("add", "--all")
        self.assertIn("Git ignores .basaltwater/cleanup.json. Ignore /.basaltwater/*", self.findings("cleanup"))
        self.assertIn("Rule output cannot run while Git tracks files in build", self.findings("cleanup"))
        self.assertIn("Git does not ignore build", self.findings("recipes"))
        self.assertEqual(self.items["cleanup"]["git"], "ignored")
        self.write(".gitignore", "")
        self.init_publishing()
        self.assertIn("a private record", self.findings("publishing"))

    def test_node_checks_are_discoverable_without_installing_or_running_tools(self):
        self.write("package.json", {"devDependencies": {"typescript": "*", "oxlint": "*", "oxfmt": "*"},
                                    "scripts": {"fmt:check": "oxfmt --check .", "typecheck": "tsc --noEmit",
                                                "test": "touch sentinel", "lint": "oxlint --fix"}})
        self.survey()
        node = self.items["node"]
        self.assertEqual(node["suggested_checks"], ["fmt:check", "typecheck", "test"])
        self.assertEqual(node["skipped_write_or_watch"], ["lint"])
        self.assertEqual(node["declared_tools"], ["typescript", "oxlint", "oxfmt"])
        self.assertFalse((self.root / "sentinel").exists())

    def test_node_pin_must_fit_the_runtime_policy_and_engines(self):
        self.write("package.json", {"engines": {"node": "^26.12.1"}})
        for pin, expected in (("26", []), ("lts/*", []), ("v26.12.1", []), ("24", []), ("24.22.1", ["engines.node"]),
                              ("22", ["cannot select 22"]),
                              ("18.1.0", ["cannot select 18.1.0", "engines.node"])):
            with self.subTest(pin=pin):
                self.write(".nvmrc", pin + "\n")
                self.survey()
                node = self.items["node"]
                self.assertEqual((node["path"], node["pin"]), (".nvmrc", pin))
                self.assertEqual(len(node["findings"]), len(expected), node)
                for text, finding in zip(expected, node["findings"]):
                    self.assertIn(text, finding)

    def test_components_must_not_leave_build_output_for_git_to_add(self):
        self.write("basaltwater.json", {"version": 1, "components": [
            {"name": "site", "type": "static", "domain": "{{domain}}", "output": "dist", "build": ["make site"]}]})
        self.assertIn("Git does not ignore dist, which site builds", self.findings("build"))
        self.write(".gitignore", "/dist/*\n")
        self.assertNotIn("does not ignore", self.findings("build"))

    def test_agent_instruction_loading_and_links(self):
        self.write("CLAUDE.md", "Follow the guide.\n")
        self.assertIn("other agents read AGENTS.md", self.findings("instructions"))
        self.write(".gitignore", "/private/\n")
        self.write("AGENTS.md", "[Gone](docs/gone.md#part) [Kept](<docs/a b.md>) [Web](https://example.com/x)\n"
                                "[Notes](private/notes.md) [Host](http://[host]/)\n"
                                "`[inline](nope.md)`\n\n```text\n[fenced](nope.md)\n```\n")
        self.write("docs/a b.md", "")
        found = self.findings("instructions")
        self.assertIn("AGENTS.md links to missing files: docs/gone.md", found)
        self.assertNotIn("nope.md", found)
        self.assertNotIn("private", found)
        self.assertNotIn("a b.md", found)
        self.assertIn("skips AGENTS.md", found)
        (self.root / "CLAUDE.md").unlink()
        (self.root / "CLAUDE.md").symlink_to("AGENTS.md")
        self.assertNotIn("skips AGENTS.md", self.findings("instructions"))
        (self.root / "CLAUDE.md").unlink()
        (self.root / "CLAUDE.md").symlink_to("missing.md")
        self.assertNotIn("symlink", self.findings("instructions"))
        (self.root / "CLAUDE.md").unlink()
        outside = self.root.parent / "shared.md"
        outside.write_text("@AGENTS.md\n")
        (self.root / "CLAUDE.md").symlink_to(outside)
        self.assertIn("CLAUDE.md is a symlink to a file outside", self.findings("instructions"))
        (self.root / "CLAUDE.md").unlink()
        self.write(".claude/CLAUDE.md", "@../AGENTS.md\n")
        self.assertNotIn("skips AGENTS.md", self.findings("instructions"))

    def test_sparse_checkout_is_not_mistaken_for_missing_files(self):
        self.write("AGENTS.md", "[Guide](docs/guide.md)\n")
        self.write("docs/guide.md", "")
        self.write("tools/check.sh", "")
        self.write("t3.json", {"scripts": [{"name": "Check", "command": "./tools/check.sh"}]})
        self.write("basaltwater.json", {"version": 1, "components": [], "ci": {"test": [{"argv": ["true"]}]}})
        self.git("add", "--all")
        self.git("commit", "--quiet", "-m", "Start")
        self.git("sparse-checkout", "set", "--no-cone", "/AGENTS.md", "/t3.json")
        self.assertFalse((self.root / "tools").exists())
        self.assertEqual(self.findings("instructions") + self.findings("t3"), "")
        self.assertEqual(self.items["build"]["status"], "not checked out")
        self.assertNotIn("add_when", self.items["build"])

    def test_submodules_symlinks_and_odd_names_do_not_stop_the_survey(self):
        self.write("AGENTS.md", "[Engine](engine/README.md) [Gone](src/gone.md)\n")
        self.write("src/main.c", "")
        self.write("package.json", {})
        self.write("t3.json", {"iconPath": "../logo.svg"})
        (self.root / "gen").mkdir()
        (self.root / "gen" / os.fsdecode(b"\xff.txt")).touch()
        (self.root / "link").symlink_to("gen")
        self.write("basaltwater-agent.json", {"version": 1, "artifact_directories": ["link/out", "dist"]})
        self.write(".gitignore", "/dist/\n")
        self.write(".basaltwater/cleanup.json", {"version": 1, "instructions": "Stop builds.", "rules": [
            {"name": "output", "paths": ["gen"], "strategy": "generated", "instructions": "Rebuild it."}]})
        self.git("add", "--all")
        (self.root / "engine").mkdir()  # A submodule that nobody initialized.
        self.git("update-index", "--add", "--cacheinfo", "160000," + "1" * 40 + ",engine")
        self.write("dist/app", "")
        self.assertEqual(self.findings("instructions"), "AGENTS.md links to missing files: src/gone.md")
        self.assertEqual(self.findings("t3"), "iconPath names a missing file: ../logo.svg")
        self.assertEqual(self.items["recipes"]["findings"],
                         ["Git does not ignore link/out, which artifact_directories lists as output."])
        self.assertEqual(self.items["cleanup"]["unlisted_output"], ["dist"])
        self.assertIn("Git tracks files in gen", self.findings("cleanup"))
        self.write("t3.json", {"iconPath": "https://example.com/icon.svg"})
        self.assertEqual(self.findings("t3"), "")

    def test_one_invalid_file_leaves_the_other_entries_readable(self):
        self.write("AGENTS.md", "# Rules\n")
        self.write("t3.json", {"scripts": [{"name": "No command"}]})
        self.write("basaltwater-agent.json", {"version": 1, "recipe": {}})
        os.mkfifo(self.root / "basaltwater.json")
        self.survey()
        self.assertEqual({name: item["status"] for name, item in self.items.items()}, {
            "instructions": "configured", "build": "invalid", "recipes": "invalid", "t3": "invalid",
            "publishing": "absent", "cleanup": "absent"})
        self.assertIn("name and a command", self.items["t3"]["findings"][0])
        status, text = self.run_survey()
        self.assertEqual(status, 0)
        self.assertIn("t3 · t3.json · invalid", text)
        self.assertIn("  ! t3.json scripts", text)

    def test_directory_outside_git_is_an_input_error(self):
        status, output = self.run_survey("--json", path=self.root.parent)
        self.assertEqual(status, 2)
        self.assertEqual(json.loads(output)["issue"], "invalid_input")


if __name__ == "__main__":
    unittest.main()
