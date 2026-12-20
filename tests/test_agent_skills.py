"""Tests for base workflow skills installed on agent VMs."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from common.agent_steps import (
    AGENT_SKILLS_ROOT,
    BASE_AGENT_SKILL_NAMES,
    BROWSER_AGENT_SKILL_NAMES,
    agent_workflow_skill_names,
    browser_agent_skill_name,
    install_managed_agent_skills,
)
from common.godot_web_steps import GODOT_AGENT_SKILLS
from common.cachyos_steps import CACHYOS_SKILLS, CACHYOS_T3_SKILL, install_cachyos_skills
from common.t3code_steps import T3_AGENT_SKILL_NAMES
from common.wsl_steps import WSL_SKILL_NAMES, install_wsl_agent_skills
from lib.config import SetupConfig
from lib.types import StepFunc
from plugins.common import extend_agent_steps


class ManagedAgentSkillTests(unittest.TestCase):
    def _account(self, home: str) -> SimpleNamespace:
        return SimpleNamespace(
            pw_dir=home,
            pw_uid=os.getuid(),
            pw_gid=os.getgid(),
        )

    def test_installs_and_refreshes_the_base_managed_skill_set(self) -> None:
        expected = {
            "basaltwater-project-development",
            "basaltwater-pull-requests",
            "basaltwater-code-review",
            "basaltwater-catch-up",
            "basaltwater-docs",
            "basaltwater-project-adoption",
            "basaltwater-frontend-design",
            "basaltwater-agent-operations",
            "basaltwater-agent-tasks",
            "basaltwater-agent-workspace",
            "basaltwater-subagents",
            "basaltwater-deploy-smoke",
            "basaltwater-shared-assets",
            "basaltwater-vm-triage",
        }
        self.assertEqual(set(BASE_AGENT_SKILL_NAMES), expected)

        with tempfile.TemporaryDirectory() as home:
            with (
                patch(
                    "common.agent_steps.pwd.getpwnam",
                    return_value=self._account(home),
                ),
                patch("common.agent_steps.os.chown"),
            ):
                self.assertTrue(
                    install_managed_agent_skills(
                        "agent",
                        ["codex"],
                        source_root=AGENT_SKILLS_ROOT,
                    )
                )
                self.assertFalse(
                    install_managed_agent_skills(
                        "agent",
                        ["codex"],
                        source_root=AGENT_SKILLS_ROOT,
                    )
                )

            for skill_name in BASE_AGENT_SKILL_NAMES:
                path = os.path.join(
                    home,
                    ".agents",
                    "skills",
                    skill_name,
                    "SKILL.md",
                )
                with open(path, encoding="utf-8") as file_obj:
                    content = file_obj.read()
                self.assertIn(f"name: {skill_name}", content)
                self.assertIn("managed-by: basaltwater", content)
                for source in (Path(AGENT_SKILLS_ROOT) / skill_name).rglob("*"):
                    if not source.is_file() or "__pycache__" in source.parts or source.suffix in {".pyc", ".pyo"}:
                        continue
                    relative = source.relative_to(Path(AGENT_SKILLS_ROOT) / skill_name)
                    installed = Path(path).parent / relative
                    self.assertEqual(installed.read_bytes(), source.read_bytes())
                    self.assertEqual(installed.stat().st_mode & 0o777, 0o644)

    def test_shared_subagent_bundle_survives_cachyos_catalog_reconciliation(self) -> None:
        shared = "basaltwater-subagents"
        source = Path(AGENT_SKILLS_ROOT) / shared
        for tools in (["codex"], ["opencode"], ["claude"], ["codex", "claude"]):
            with self.subTest(tools=tools), tempfile.TemporaryDirectory() as home:
                config = SetupConfig(host="localhost", username="agent",
                                     system_type="agent_cachyos", agent_tools=tools)
                with (
                    patch("common.agent_steps.pwd.getpwnam", return_value=self._account(home)),
                    patch("common.agent_steps.os.chown"),
                    patch("subprocess.run", side_effect=AssertionError("Skill delivery must be local")),
                ):
                    install_managed_agent_skills("agent", tools)
                    install_cachyos_skills(config)
                    install_cachyos_skills(config)
                catalogs = (".agents", ".claude") if len(tools) == 2 else (
                    ".claude" if tools == ["claude"] else ".agents",
                )
                for catalog in catalogs:
                    root = Path(home) / catalog / "skills"
                    self.assertTrue((root / "basaltwater-cachyos-workspace/SKILL.md").is_file())
                    self.assertFalse((root / "basaltwater-agent-workspace/SKILL.md").exists())
                    for resource in source.rglob("*"):
                        if resource.is_file():
                            installed = root / shared / resource.relative_to(source)
                            self.assertEqual(installed.read_bytes(), resource.read_bytes())
                            self.assertEqual(installed.stat().st_mode & 0o777, 0o644)
                    inventory = root / shared / ".basaltwater-files.json"
                    self.assertTrue(inventory.is_file())
                if tools == ["claude"]:
                    self.assertFalse((Path(home) / ".agents").exists())

    def test_every_managed_skill_belongs_to_an_installer_catalog(self) -> None:
        windows_catalog_path = Path(__file__).resolve().parents[1] / "windows/agent-skills.json"
        windows_catalog = json.loads(windows_catalog_path.read_text(encoding="utf-8"))
        self.assertEqual(windows_catalog["version"], 1)
        source_names = {
            entry.name
            for entry in os.scandir(AGENT_SKILLS_ROOT)
            if entry.is_dir(follow_symlinks=False)
        }
        installed_names = {
            *CACHYOS_SKILLS,
            CACHYOS_T3_SKILL,
            *BASE_AGENT_SKILL_NAMES,
            *BROWSER_AGENT_SKILL_NAMES,
            *T3_AGENT_SKILL_NAMES,
            *GODOT_AGENT_SKILLS,
            *WSL_SKILL_NAMES,
            *windows_catalog["skills"],
            "basaltwater-desktop",
        }

        self.assertEqual(source_names, installed_names)

    def test_cachyos_reconciles_browser_guidance_for_selected_and_existing_t3(self) -> None:
        preview = "basaltwater-t3-preview-testing"
        cases = (
            (["codex"], {"t3code_desktop": True}, False),
            (["opencode"], {"web_interfaces": ["t3code"]}, False),
            (["claude"], {}, True),
            (["codex", "claude"], {"t3code_desktop": True}, False),
            (["codex"], {}, False),
        )
        for tools, selection, existing_desktop in cases:
            with self.subTest(tools=tools, selection=selection), tempfile.TemporaryDirectory() as home:
                config = SetupConfig(host="localhost", username="agent", system_type="agent_cachyos",
                                     agent_tools=tools, **selection)
                if existing_desktop:
                    marker = Path(home) / ".local/share/basaltwater/cachyos-t3/desktop-mode"
                    marker.parent.mkdir(parents=True)
                    marker.write_text("# Managed by basaltwater CachyOS setup\n")
                with patch("common.agent_steps.pwd.getpwnam", return_value=self._account(home)), \
                        patch("common.agent_steps.os.chown"), \
                        patch.dict(os.environ, {"XDG_CONFIG_HOME": ""}), \
                        patch("subprocess.run", side_effect=AssertionError("Skill delivery must be local")):
                    install_managed_agent_skills("agent", tools, BROWSER_AGENT_SKILL_NAMES)
                    install_cachyos_skills(config)
                    install_cachyos_skills(config)
                catalogs = (".agents", ".claude") if len(tools) == 2 else (
                    ".claude" if tools == ["claude"] else ".agents",
                )
                expected = {preview} if selection or existing_desktop else set()
                for catalog in catalogs:
                    root = Path(home) / catalog / "skills"
                    present = {name for name in BROWSER_AGENT_SKILL_NAMES if (root / name / "SKILL.md").exists()}
                    self.assertEqual(present, expected)
                    if expected:
                        shared = "basaltwater-project-development/references/collaborative-preview.md"
                        self.assertIn(f"](../{shared})", (root / preview / "SKILL.md").read_text())
                        self.assertEqual((root / shared).read_bytes(), (Path(AGENT_SKILLS_ROOT) / shared).read_bytes())

    def test_wsl_delivers_complete_bundles_to_each_selected_linux_user_catalog(self) -> None:
        for tools, catalogs in ((["codex"], (".agents",)), (["opencode"], (".agents",)),
                                (["claude"], (".claude",)), (["codex", "claude"], (".agents", ".claude"))):
            with self.subTest(tools=tools), tempfile.TemporaryDirectory() as home:
                config = SetupConfig(host="localhost", username="agent", system_type="server_wsl",
                                     machine_type="wsl", agent_tools=tools)
                with (
                    patch("common.wsl_steps.is_dry_run", return_value=False),
                    patch("common.agent_steps.pwd.getpwnam", return_value=self._account(home)),
                    patch("common.agent_steps.os.chown"),
                    patch("subprocess.run", side_effect=AssertionError("Skill installation must not launch tools")),
                ):
                    install_wsl_agent_skills(config)
                    install_wsl_agent_skills(config)
                for catalog in catalogs:
                    root = Path(home) / catalog / "skills"
                    self.assertEqual({entry.name for entry in root.iterdir()}, set(WSL_SKILL_NAMES))
                    for name in WSL_SKILL_NAMES:
                        source = Path(AGENT_SKILLS_ROOT) / name
                        for resource in source.rglob("*"):
                            if resource.is_file():
                                installed = root / name / resource.relative_to(source)
                                if "__pycache__" in resource.parts or resource.suffix in {".pyc", ".pyo"}:
                                    self.assertFalse(installed.exists())
                                else:
                                    self.assertEqual(installed.read_bytes(), resource.read_bytes())
                if tools == ["claude"]:
                    self.assertFalse((Path(home) / ".agents").exists())

    def test_selects_browser_skill_for_the_provisioned_capabilities(self) -> None:
        cases = (
            (False, None, None),
            (False, "playwright", "basaltwater-playwright-testing"),
            (True, None, "basaltwater-t3-preview-testing"),
            (True, "playwright", "basaltwater-browser-testing"),
        )
        for t3_preview, browser_automation, expected in cases:
            with self.subTest(
                t3_preview=t3_preview,
                browser_automation=browser_automation,
            ):
                config = SetupConfig(
                    host="host",
                    username="agent",
                    system_type="agent_vm",
                    agent_tools=["codex"],
                    web_interfaces=["t3code"] if t3_preview else None,
                    browser_automation=browser_automation,
                )

                self.assertEqual(browser_agent_skill_name(config), expected)
                expected_names = set(BASE_AGENT_SKILL_NAMES)
                if expected is not None:
                    expected_names.add(expected)
                self.assertEqual(
                    set(agent_workflow_skill_names(config)),
                    expected_names,
                )

    def test_desktop_skill_is_conditional_and_keeps_browser_selection(self) -> None:
        config = SetupConfig(host="vm", username="agent", system_type="agent_vm",
                             include_desktop=True, agent_tools=["codex"],
                             browser_automation="playwright")
        self.assertIn("basaltwater-desktop", agent_workflow_skill_names(config))
        self.assertIn("basaltwater-playwright-testing", agent_workflow_skill_names(config))
        config.include_desktop = False
        self.assertNotIn("basaltwater-desktop", agent_workflow_skill_names(config))

    def test_reconciles_obsolete_managed_browser_skill_variants(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            account = self._account(home)
            combined = "basaltwater-browser-testing"
            playwright = "basaltwater-playwright-testing"
            with (
                patch("common.agent_steps.pwd.getpwnam", return_value=account),
                patch("common.agent_steps.os.chown"),
            ):
                install_managed_agent_skills(
                    "agent",
                    ["codex"],
                    (*BASE_AGENT_SKILL_NAMES, combined),
                    source_root=AGENT_SKILLS_ROOT,
                    reconcile_skill_names=BROWSER_AGENT_SKILL_NAMES,
                )
                self.assertTrue(
                    install_managed_agent_skills(
                        "agent",
                        ["codex"],
                        (*BASE_AGENT_SKILL_NAMES, playwright),
                        source_root=AGENT_SKILLS_ROOT,
                        reconcile_skill_names=BROWSER_AGENT_SKILL_NAMES,
                    )
                )

            skill_root = os.path.join(home, ".agents", "skills")
            self.assertFalse(
                os.path.exists(os.path.join(skill_root, combined, "SKILL.md"))
            )
            self.assertTrue(
                os.path.isfile(os.path.join(skill_root, playwright, "SKILL.md"))
            )

    def test_reconciliation_preserves_an_unmanaged_browser_skill(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            combined = "basaltwater-browser-testing"
            skill_dir = os.path.join(home, ".agents", "skills", combined)
            os.makedirs(skill_dir)
            destination = os.path.join(skill_dir, "SKILL.md")
            with open(destination, "w", encoding="utf-8") as file_obj:
                file_obj.write("name: user-owned\n")

            with (
                patch(
                    "common.agent_steps.pwd.getpwnam",
                    return_value=self._account(home),
                ),
                patch("common.agent_steps.os.chown"),
            ):
                install_managed_agent_skills(
                    "agent",
                    ["codex"],
                    (*BASE_AGENT_SKILL_NAMES, "basaltwater-playwright-testing"),
                    source_root=AGENT_SKILLS_ROOT,
                    reconcile_skill_names=BROWSER_AGENT_SKILL_NAMES,
                )

            with open(destination, encoding="utf-8") as file_obj:
                self.assertEqual(file_obj.read(), "name: user-owned\n")

    def test_skips_shared_skills_for_an_unsupported_agent(self) -> None:
        with patch("common.agent_steps.pwd.getpwnam") as getpwnam:
            self.assertFalse(install_managed_agent_skills("agent", ["gh"]))

        getpwnam.assert_not_called()

    def test_refuses_to_replace_an_unmanaged_skill(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            skill_name = BASE_AGENT_SKILL_NAMES[0]
            skill_dir = os.path.join(home, ".agents", "skills", skill_name)
            os.makedirs(skill_dir)
            with open(
                os.path.join(skill_dir, "SKILL.md"),
                "w",
                encoding="utf-8",
            ) as file_obj:
                file_obj.write("name: user-owned\n")

            with (
                patch(
                    "common.agent_steps.pwd.getpwnam",
                    return_value=self._account(home),
                ),
                patch("common.agent_steps.os.chown"),
            ):
                with self.assertRaisesRegex(RuntimeError, "unmanaged agent skill"):
                    install_managed_agent_skills(
                        "agent",
                        ["opencode"],
                        (skill_name,),
                        source_root=AGENT_SKILLS_ROOT,
                    )

    def test_standard_agent_steps_install_base_skills_for_compatible_tools(
        self,
    ) -> None:
        config = SetupConfig(
            host="host",
            username="agent",
            system_type="agent_vm",
            agent_tools=["codex"],
            install_codex=True,
        )
        steps: list[tuple[str, StepFunc]] = []

        extend_agent_steps(config, steps)

        names = [name for name, _step in steps]
        self.assertLess(
            names.index("Installing agent VM management command"),
            names.index("Installing managed agent workflow skills"),
        )

    def test_standard_agent_steps_install_skills_for_claude_only(self) -> None:
        config = SetupConfig(
            host="host",
            username="agent",
            system_type="agent_vm",
            agent_tools=["claude"],
            install_claude=True,
        )
        steps: list[tuple[str, StepFunc]] = []

        extend_agent_steps(config, steps)

        names = [name for name, _step in steps]
        self.assertIn("Installing agent VM management command", names)
        self.assertIn("Installing managed agent workflow skills", names)

    def test_skill_refresh_follows_provider_config_that_can_include_older_skills(self) -> None:
        config = SetupConfig(
            host="host", username="agent", system_type="agent_vm",
            agent_tools=["claude"], install_claude=True, agent_payload=True,
            web_interfaces=["t3code"],
        )
        steps: list[tuple[str, StepFunc]] = []
        extend_agent_steps(config, steps)
        names = [name for name, _step in steps]
        self.assertLess(names.index("Copying agent tool configuration"),
                        names.index("Installing managed agent workflow skills"))
        self.assertLess(names.index("Installing managed agent workflow skills"),
                        names.index("Installing T3 Code web interface"))


if __name__ == "__main__":
    unittest.main()
