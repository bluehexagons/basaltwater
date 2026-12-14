from __future__ import annotations

import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from common import agent_steps, t3code_steps, wsl_steps
from lib.agent_cli import _t3_agent_skills_ready
from lib.agent_skill_bundles import skill_catalogs
from lib.antigravity import parse_version
from lib.config import SetupConfig
from lib.system_types import get_steps_for_system_type


class AntigravitySkillSetupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config_dir = self.home / ".gemini/config"
        self.skills = self.config_dir / "skills"
        account = SimpleNamespace(pw_dir=str(self.home), pw_uid=os.getuid(), pw_gid=os.getgid())
        self.enterContext(patch("common.agent_steps.pwd.getpwnam", return_value=account))
        self.enterContext(patch("lib.agent_skill_bundles.os.chown"))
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


if __name__ == "__main__":
    unittest.main()
