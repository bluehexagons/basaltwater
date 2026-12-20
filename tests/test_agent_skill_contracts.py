"""Keep shipped skill examples and resources aligned with repository contracts."""

from __future__ import annotations

import json
import re
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

from basaltwater import create_basaltwater_parser
from common.agent_steps import AGENT_SKILLS_ROOT
from common.cachyos_steps import CACHYOS_SKILLS, CACHYOS_T3_SKILL
from common.godot_web_steps import GODOT_AGENT_SKILLS
from common.wsl_steps import WSL_SKILL_NAMES
from common.service_tools.basaltwater_web import _parser as gateway_parser
from lib.agent_skill_bundles import (
    BASE_AGENT_SKILL_NAMES,
    BROWSER_AGENT_SKILL_NAMES,
    T3_AGENT_SKILL_NAMES,
    T3_BROWSER_AGENT_SKILL_NAMES,
)
from lib.agent_skill_metadata import UNIVERSAL_SKILLS
from lib.agent_task_api import TaskAPI
from lib.agent_task_context import FOLLOW_UP_SCHEMA, validate_follow_up
from lib.agent_tasks import AgentTasks
from scripts.check_doc_links import markdown_links


class AgentSkillContractTest(unittest.TestCase):
    def test_fenced_managed_commands_parse_without_executing_operations(self) -> None:
        parsers = {"basaltw": create_basaltwater_parser()[0], "basaltwater-web": gateway_parser()}
        checked: set[str] = set()
        checked_shells: set[str] = set()
        with patch("subprocess.run", side_effect=AssertionError("Examples must not execute")), patch(
            "subprocess.Popen", side_effect=AssertionError("Examples must not launch processes"),
        ):
            for path in sorted(Path(AGENT_SKILLS_ROOT).rglob("*.md")):
                blocks = re.findall(r"(?m)^\s*```(bash|sh|fish)\n(.*?)^\s*```", path.read_text(encoding="utf-8"), re.S)
                for shell, block in blocks:
                    for line in block.replace("\\\n", " ").splitlines():
                        tokens = shlex.split(line.strip())
                        if not tokens or tokens[0] not in parsers:
                            continue
                        # Example observation tokens stand in for integer arguments.
                        argv = [{"PID": "1234", "PORT": "8765"}.get(token, token) for token in tokens[1:]]
                        # The gateway dispatcher separates custom preview argv itself.
                        if tokens[0] == "basaltwater-web" and "--" in argv:
                            argv = argv[:argv.index("--")]
                        with self.subTest(path=path, command=line):
                            parsers[tokens[0]].parse_args(argv)
                        checked.add(tokens[0])
                        checked_shells.add(shell)
        self.assertEqual(checked, set(parsers))
        self.assertTrue({"bash", "fish"}.issubset(checked_shells))

    def test_inline_discovery_and_gateway_examples_match_the_cli(self) -> None:
        # The short routes live in tables and prose, outside shell examples.
        root = Path(AGENT_SKILLS_ROOT).resolve()
        parsers = {"basaltw": create_basaltwater_parser()[0], "basaltwater-web": gateway_parser()}
        commands = set()
        for directory in (root, root.parents[1] / "docs/agents"):
            for path in directory.rglob("*.md"):
                text = path.read_text(encoding="utf-8")
                commands.update(re.findall(
                    r"(?<!`)`(basaltw agent (?:manifest|doctor|browser doctor)\b[^`]*?--[^`]+"
                    r"|basaltwater-web [^`]*?--json\b[^`]*)`", text,
                ))
        self.assertEqual({command.split()[0] for command in commands}, set(parsers))
        with patch("subprocess.Popen", side_effect=AssertionError("Examples must not run")):
            for command in sorted(commands):
                with self.subTest(command=command):
                    binary, *argv = shlex.split(command)
                    parsers[binary].parse_args(argv)

    def test_scheduling_recipes_create_with_the_documented_access(self) -> None:
        path = Path(AGENT_SKILLS_ROOT) / "basaltwater-agent-tasks/references/recipes.md"
        blocks = re.findall(r"(?ms)^```json\n(.*?)^```", path.read_text(encoding="utf-8"))
        home = self.enterContext(tempfile.TemporaryDirectory())
        (Path(home) / "repos/project").mkdir(parents=True)
        self.enterContext(patch("lib.agent_tasks._tool_path", return_value="/test/codex"))
        self.enterContext(patch("lib.agent_task_api.worker_status", return_value={"running": False}))
        manager = AgentTasks(home)
        # CI runs as root. Model an eligible panel account and keep real file ownership checks.
        self.enterContext(patch.object(manager, "available", return_value=True))
        api = TaskAPI(manager)
        modes = set()
        for settings in map(json.loads, blocks):
            with self.subTest(title=settings["title"]):
                draft = settings["mode"] == "workspace"
                request = {"task": settings, "draft": draft, "request_key": settings["mode"]}
                identifier = api.call("create", request)["id"]
                self.assertEqual(api.call("create", request)["id"], identifier)
                task = api.call("show", {"id": identifier})["task"]
                self.assertEqual(task["draft"], draft)
                self.assertFalse(task["queued"])
                modes.add(task["mode"])
                self.assertEqual(settings["web_search"], "disabled")
                self.assertFalse(task["network"])
                self.assertEqual(task["writable_directories"], [])
                self.assertGreater(task["max_runs"], 0)
                if task["mode"] == "workspace":
                    self.assertEqual(task["workspace"], "worktree")
                    self.assertEqual(task["persistence"], "checkpoint")
                    self.assertTrue(task["temporary_files"])
                    self.assertTrue(task["continue_until_done"])
                else:
                    self.assertTrue(task["enabled"])
                    self.assertGreater(task["start_at"], 0)
                    self.assertEqual(task["next_run"], task["start_at"])
        self.assertEqual(modes, {"inspect", "workspace"})

    def test_follow_up_examples_match_the_current_report_schema(self) -> None:
        root = Path(AGENT_SKILLS_ROOT).resolve()
        for path in (
            root / "basaltwater-agent-operations/references/unattended-tasks.md",
            root.parents[1] / "docs/agents/agent-task-handoffs.md",
        ):
            with self.subTest(path=path):
                blocks = re.findall(r"(?ms)^```json\n(.*?)^```", path.read_text(encoding="utf-8"))
                proposals = [value for value in map(json.loads, blocks) if "prompt" in value]
                self.assertTrue(proposals)
                for proposal in proposals:
                    # The reader also accepts older receipts with fewer fields.
                    self.assertEqual(set(proposal), set(FOLLOW_UP_SCHEMA["required"]))
                    self.assertEqual(validate_follow_up(proposal), proposal)

    def test_catalog_links_each_installed_skill_on_the_right_platforms(self) -> None:
        root = Path(AGENT_SKILLS_ROOT).resolve()
        repo = root.parents[1]
        windows = json.loads((repo / "windows/agent-skills.json").read_text(encoding="utf-8"))
        platforms = [
            {*T3_AGENT_SKILL_NAMES, *GODOT_AGENT_SKILLS, *BROWSER_AGENT_SKILL_NAMES, "basaltwater-desktop"},
            {*CACHYOS_SKILLS, CACHYOS_T3_SKILL, "basaltwater-t3-preview-testing"},
            set(WSL_SKILL_NAMES),
            set(windows["skills"]),
        ]
        self.assertEqual(set.intersection(*platforms), set(UNIVERSAL_SKILLS))
        for skill in UNIVERSAL_SKILLS:
            self.assertTrue((root / skill / "agents/openai.yaml").is_file(), skill)
        catalog = repo / "docs/agents/agent-skill-catalog.md"
        text = catalog.read_text(encoding="utf-8")
        lines = text.splitlines()
        documented = [set() for _ in platforms]
        for line, link in markdown_links(text):
            if link.endswith("/SKILL.md"):
                entry = (catalog.parent / link).resolve()
                self.assertEqual(entry.parent.parent, root)
                cells = lines[line - 1].strip("|").split("|")[2:]
                for cell, names in zip(cells, documented, strict=True):
                    if cell.strip():
                        names.add(entry.parent.name)
        self.assertEqual(documented, platforms)

    def test_relative_links_work_in_every_installing_catalog(self) -> None:
        root = Path(AGENT_SKILLS_ROOT).resolve()
        windows = root.parents[1] / "windows/agent-skills.json"
        catalogs = [
            set(BASE_AGENT_SKILL_NAMES),
            *({*BASE_AGENT_SKILL_NAMES, name} for name in BROWSER_AGENT_SKILL_NAMES),
            *({*T3_AGENT_SKILL_NAMES, name} for name in T3_BROWSER_AGENT_SKILL_NAMES),
            set(GODOT_AGENT_SKILLS),
            {"basaltwater-desktop"},  # Standalone desktop step.
            set(CACHYOS_SKILLS),
            {*CACHYOS_SKILLS, CACHYOS_T3_SKILL, "basaltwater-t3-preview-testing"},
            set(WSL_SKILL_NAMES),
            set(json.loads(windows.read_text(encoding="utf-8"))["skills"]),
        ]
        for source in sorted(root.rglob("*")):
            if not source.is_file() or source.suffix.lower() != ".md":
                continue
            skill = source.relative_to(root).parts[0]
            installations = [catalog for catalog in catalogs if skill in catalog]
            self.assertTrue(installations, f"No catalog covers {skill}")
            shared = set.intersection(*installations)
            for line, target in markdown_links(source.read_text(encoding="utf-8")):
                parsed = urlsplit(target)
                if parsed.scheme or parsed.netloc or not parsed.path or parsed.path.startswith("/"):
                    continue  # Repository URLs and anchors are verified by docs-check.
                destination = (source.parent / unquote(parsed.path)).resolve()
                with self.subTest(source=source, line=line, target=target):
                    self.assertTrue(destination.is_file() and destination.is_relative_to(root))
                    self.assertIn(destination.relative_to(root).parts[0], shared,
                                  "Target bundle missing from at least one installation")


if __name__ == "__main__":
    unittest.main()
