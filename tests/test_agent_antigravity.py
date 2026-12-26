from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from common import agent_steps, t3code_steps, wsl_steps
from lib.t3code_readiness import _t3_agent_skills_ready
from lib.agent.skill_bundles import legacy_antigravity_manifest, skill_catalogs
from lib.antigravity import parse_version, version_tuple
from lib.config import SetupConfig
from lib.system_types import get_steps_for_system_type


class AntigravitySkillSetupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config_dir = self.home / ".gemini/config"
        self.skills = self.config_dir / "skills"
        account = SimpleNamespace(pw_dir=str(self.home), pw_uid=os.getuid(), pw_gid=os.getgid())
        self.enterContext(patch("common.agent_steps.pwd.getpwnam", return_value=account))
        self.enterContext(patch("lib.agent.skill_bundles.os.chown"))
        self.enterContext(patch("common.agent_steps.is_dry_run", return_value=False))

    def test_debian_antigravity_only_replays_before_t3_and_refreshes_resources(self) -> None:
        config = SetupConfig(host="192.0.2.10", username="agent", system_type="agent_vm_lite",
                             agent_tools=["antigravity"], web_interfaces=["t3code"])
        saved = SetupConfig.from_dict(config.host, config.system_type, config.to_dict())
        plan = [step for _, step in get_steps_for_system_type(saved)]
        install = plan.index(agent_steps.install_agent_workflow_skills)
        self.assertLess(plan.index(agent_steps.install_antigravity), install)
        self.assertLess(install, plan.index(t3code_steps.install_t3code_web))
        with patch("common.agent_steps.is_dry_run", return_value=True):
            plan[install](saved)
        self.assertFalse(self.config_dir.parent.exists())
        plan[install](saved)
        self.assertTrue(t3code_steps._ensure_t3_agent_skill(saved))
        self.assertFalse(t3code_steps._ensure_t3_agent_skill(saved))
        self.assertFalse((self.home / ".agents").exists())
        self.assertFalse((self.home / ".claude").exists())
        self.assertFalse((self.config_dir / "skills.json").exists())
        for directory in (self.config_dir.parent, self.config_dir):
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        catalogs = skill_catalogs(saved.selected_agent_tools())
        self.assertEqual(catalogs, (".gemini/config",))
        self.assertTrue(_t3_agent_skills_ready(str(self.home), catalogs))
        reference = self.skills / "basaltwater-t3code/references/operations.md"
        reference.unlink()
        self.assertFalse(_t3_agent_skills_ready(str(self.home), catalogs))
        self.assertTrue(t3code_steps._ensure_t3_agent_skill(saved))
        self.assertTrue(reference.is_file())

    def test_mixed_setup_preserves_personal_manifest_and_catalog_entries(self) -> None:
        personal = self.skills / "personal/SKILL.md"
        personal.parent.mkdir(parents=True)
        personal.write_text("Personal guidance")
        manifest = self.config_dir / "skills.json"
        manifest.write_text('{"entries": [{"path": "/example/other"}]}')
        config = SetupConfig(host="localhost", username="agent", system_type="server_wsl",
                             machine_type="wsl", agent_tools=["codex", "antigravity"])
        with patch("common.wsl_steps.is_dry_run", return_value=False):
            wsl_steps.install_wsl_agent_skills(config)
            wsl_steps.install_wsl_agent_skills(config)
        self.assertEqual(manifest.read_text(), '{"entries": [{"path": "/example/other"}]}')
        self.assertEqual(personal.read_text(), "Personal guidance")
        for root in (self.skills, self.home / ".agents/skills"):
            for name in wsl_steps.WSL_SKILL_NAMES:
                self.assertTrue((root / name / "SKILL.md").is_file())
            self.assertFalse((root / "basaltwater-t3code").exists())

    def _write_generated_manifest(self, *names: str) -> Path:
        manifest = self.config_dir / "skills.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps({"entries": [
            {"path": str(self.home / ".agents/skills"), "include_only": list(names)},
        ]}, indent=2) + "\n")
        return manifest

    def test_setup_retires_the_manifest_an_earlier_basaltwater_generated(self) -> None:
        names = ("basaltwater-project-development", "basaltwater-docs")
        manifest = self._write_generated_manifest(*names, "basaltwater-retired-guide")
        install = agent_steps.install_managed_agent_skills
        with patch("builtins.print") as messages:
            install("agent", ["codex"], names)
            self.assertTrue(manifest.exists())
            install("agent", ["antigravity"], names[:1])
            self.assertTrue(manifest.exists(), "a listed skill is not installed directly yet")
            self.assertTrue(install("agent", ["antigravity"], names))
            self.assertFalse(manifest.exists())
            self.assertFalse(install("agent", ["antigravity"], names))
        self.assertEqual(messages.call_count, 1)

    def test_only_the_exact_generated_manifest_is_recognized(self) -> None:
        uid = os.getuid()
        manifest = self._write_generated_manifest("basaltwater-docs")
        self.assertEqual(legacy_antigravity_manifest(self.home, uid), manifest)
        generated = json.loads(manifest.read_text())
        entry = generated["entries"][0]
        for value in (
            {**generated, "inherits": []},
            {"entries": [entry, {"path": "/example/other"}]},
            {"entries": [{**entry, "path": "/example/other"}]},
            {"entries": [{**entry, "exclude": ["basaltwater-docs"]}]},
            {"entries": [{**entry, "include_only": ["basaltwater-docs", "personal"]}]},
            {"entries": [{**entry, "include_only": []}]},
            {"entries": [{"path": entry["path"]}]},
            {"entries": []}, {"entries": [None]}, [], None,
        ):
            with self.subTest(value=value):
                manifest.write_text(json.dumps(value))
                self.assertIsNone(legacy_antigravity_manifest(self.home, uid))
        manifest.write_text("{")
        self.assertIsNone(legacy_antigravity_manifest(self.home, uid))
        outside = self.home / "outside.json"
        outside.write_text(json.dumps(generated))
        manifest.unlink()
        self.assertIsNone(legacy_antigravity_manifest(self.home, uid))
        manifest.symlink_to(outside)
        self.assertIsNone(legacy_antigravity_manifest(self.home, uid))

    def test_unselected_provider_and_linked_config_are_untouched(self) -> None:
        install = agent_steps.install_managed_agent_skills
        names = ("basaltwater-project-development",)
        install("agent", ["codex"], names)
        self.assertFalse(self.config_dir.parent.exists())
        self.config_dir.parent.mkdir()
        outside = self.home / "outside"
        outside.mkdir()
        self.config_dir.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "unsafe agent skill path"):
            install("agent", ["antigravity"], names)
        self.assertEqual(list(outside.iterdir()), [])


class ParseVersionTests(unittest.TestCase):
    def test_explicit_beats_later_bare_on_same_stream(self) -> None:
        stream = "Antigravity CLI v1.5.30\n2.4.6\n"
        self.assertEqual(parse_version(stream), "1.5.30")

    def test_explicit_on_later_stream_beats_bare_on_earlier_stream(self) -> None:
        stdout = "Welcome\n2.4.6\n"
        stderr = "agy 1.5.30\n"
        self.assertEqual(parse_version(stdout, stderr), "1.5.30")

    def test_explicit_order_first_stream_last_line(self) -> None:
        stdout = "agy 1.0.0\nAntigravity v1.2.3\n"
        stderr = "Antigravity CLI 2.0.0\n"
        self.assertEqual(parse_version(stdout, stderr), "1.2.3")

    def test_bare_fallback_order_first_stream_last_line(self) -> None:
        stdout = "0.9.0\nv1.0.1\n"
        stderr = "2.0.0\n"
        self.assertEqual(parse_version(stdout, stderr), "1.0.1")

    def test_strict_whole_line_and_case_and_metadata(self) -> None:
        self.assertIsNone(parse_version("banner 2.4.6", "Antigravity CLI v1.5.30 extra"))
        self.assertEqual(
            parse_version("  ANTIGRAVITY cli V1.5.30-rc.1+build.42  "),
            "1.5.30-rc.1+build.42",
        )

    def test_none_and_empty_streams(self) -> None:
        self.assertIsNone(parse_version(None, "", "no version here"))

    def test_version_tuple_parses_leading_semver(self) -> None:
        self.assertEqual(version_tuple("1.5.32"), (1, 5, 32))
        self.assertEqual(version_tuple("1.5.30-rc.1+build.42"), (1, 5, 30))
        self.assertIsNone(version_tuple("v1.5.32"))
        self.assertIsNone(version_tuple("1.5"))
        self.assertIsNone(version_tuple(None))


class AntigravityPanelTests(unittest.TestCase):
    def test_panel_discovers_and_renders_antigravity_only_host(self) -> None:
        from common.service_tools import web_panel_agent_diagnostics as readiness
        from common.service_tools import web_panel_features as features

        with (
            patch.object(features, "_tool_path", side_effect=lambda name, _home: "/bin/agy" if name == "antigravity" else None),
            patch.object(features, "unit_installed", return_value=False),
        ):
            discovered = features.discover_features(
                "/home/agent", admin=False, configured={"agent_tools": ["antigravity"]},
            )
        self.assertIn("antigravity", discovered.tools)
        self.assertTrue(discovered.agents)
        self.assertIn("agents", discovered.pages)
        self.assertNotIn("agent-tools", discovered.pages)

        collector = readiness.AgentDiagnostics("/home/agent", features=lambda: discovered)
        with (
            patch.object(readiness, "inspect_agent_tools", return_value=[
                {"tool": "antigravity", "installed": True, "version": "1.5.32", "credential": None},
            ]) as inspect_tools,
            patch.object(readiness, "inspect_agent_maintenance", return_value={"status": "inactive", "active": False}),
            patch.object(readiness, "load_agent_readiness_record", return_value=None),
        ):
            collector._collect()
        inspect_tools.assert_called_once_with(["antigravity"], home="/home/agent")
        rendered = readiness._render_diagnostics(collector.snapshot(), "fixture", maintenance=False)
        self.assertIn("Antigravity CLI", rendered)
        self.assertIn("1.5.32", rendered)
        self.assertIn("Not checked", rendered)


if __name__ == "__main__":
    unittest.main()
