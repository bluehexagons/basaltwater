"""Host discovery stays read-only and separate from project/session readiness."""

from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from lib.agent.discovery import inspect_context
from lib.agent.storage_inventory import large_file_directories


class AgentDiscoveryTests(unittest.TestCase):
    def inspect(self, *, distro="cachyos", release="linux", system="Linux"):
        installed = {"codex", "agy", "t3code", "vim", "rg", "blender", "shotcut", "lmms", "obs", "musescore4"}
        catalog = {"catalogs": [{"skills": [
            {"name": "basaltwater-subagents", "path": "/skills/subagents/SKILL.md", "status": "current"},
            {"name": "broken", "path": "/skills/broken/SKILL.md", "status": "unsafe"},
            {"name": "missing-reference", "path": "/skills/missing/SKILL.md", "status": "incomplete"},
        ]}]}
        with (patch("lib.agent.discovery.platform.system", return_value=system),
              patch("lib.agent.discovery.platform.release", return_value=release),
              patch("lib.agent.discovery.platform.freedesktop_os_release", return_value={"ID": distro}),
              patch("lib.agent.discovery.is_cachyos", return_value=distro == "cachyos"),
              patch("lib.agent.discovery.inspect_skill_catalogs", return_value=catalog) as inventory,
              patch("lib.user_paths.effective_home", return_value="/home/example"),
              patch("lib.agent.discovery.shutil.which", side_effect=lambda name: "/usr/bin/" + name if name in installed else None),
              patch("subprocess.Popen", side_effect=AssertionError("Discovery must not execute tools"))):
            result = inspect_context()
            inventory.assert_called_once_with("/home/example")
            return result

    def test_large_file_directories_come_from_placed_local_data_disks(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ("placed", "shared", "remote"):
            (base / name / "agent").mkdir(parents=True)
        for name in ("placed", "remote"):
            (base / name / ".basaltwater/home/agent").mkdir(parents=True)
        mounts = {str(base / "placed"): "ext4", str(base / "shared"): "ext4", str(base / "remote"): "nfs4"}
        with patch("lib.agent.storage_inventory._mounts", return_value=mounts):
            self.assertEqual(large_file_directories("agent"), [str(base / "placed/agent")])
            self.assertEqual(large_file_directories("other"), [])
        with patch("lib.agent.storage_inventory._mounts", side_effect=OSError):
            self.assertEqual(large_file_directories("agent"), [])

    def test_guidance_uses_effective_account_home_when_home_is_overridden(self):
        with patch.dict("os.environ", {"HOME": "/home/other-account"}):
            self.inspect()

    def test_presence_never_promotes_readiness_and_bad_guidance_is_omitted(self):
        result = self.inspect()
        self.assertEqual(result["readiness"], "unverified")
        self.assertEqual(result["tools_on_path"]["agents"], ["codex", "agy", "t3code"])
        self.assertEqual(result["tools_on_path"]["development"], ["vim", "rg"])
        self.assertEqual(result["tools_on_path"]["assets"], ["blender", "shotcut", "lmms", "obs", "musescore4"])
        self.assertEqual(result["tools_on_path"]["containers"], [])
        self.assertEqual(set(result["installed_guidance"]), {"basaltwater-subagents"})
        self.assertEqual(result["unusable_guidance_count"], 2)

    def test_service_routes_follow_platform_without_assuming_debian(self):
        for distro, release, system, host, expected, absent in (
            ("cachyos", "linux", "Linux", "cachyos-workstation", "basaltw local cachyos-doctor --help", "basaltw agent doctor --help"),
            ("debian", "linux", "Linux", "debian", "basaltw agent doctor --help", "basaltw local cachyos-doctor --help"),
            ("fedora", "linux", "Linux", "fedora", "basaltw agent memory --help", "basaltw agent doctor --help"),
            ("debian", "microsoft-wsl2", "Linux", "debian-wsl", "basaltw agent memory --help", "basaltw agent doctor --help"),
            ("unused", "windows", "Windows", "windows", "basaltw agent memory --help", "basaltw desktop --help"),
        ):
            with self.subTest(host=host):
                result = self.inspect(distro=distro, release=release, system=system)
                self.assertEqual(result["host_profile"], host)
                self.assertIn(expected, result["help_routes"].values())
                self.assertNotIn(absent, result["help_routes"].values())

    def test_cli_dispatch_works_without_git_or_project_inspection(self):
        from basaltwater import create_basaltwater_parser
        from lib.agent.cli import run_agent_command

        parser, _, _ = create_basaltwater_parser()
        context = self.inspect()
        with (patch("lib.agent.discovery.inspect_context", return_value=context) as inspect,
              patch("lib.agent.workspace._repository_root", side_effect=AssertionError("No Git required")),
              patch("sys.stdout", new_callable=io.StringIO) as output):
            self.assertEqual(run_agent_command(parser.parse_args(["agent", "context", "--json"])), 0)
            self.assertEqual(json.loads(output.getvalue()), {**context, "schema_version": 1, "ok": True})
            inspect.assert_called_once_with(detailed=True)

    def test_discovery_errors_remain_failures_in_json(self):
        from lib.agent.discovery import run_context_command
        from argparse import Namespace

        with (patch("lib.agent.discovery.inspect_context", side_effect=OSError("unreadable catalog")),
              patch("sys.stdout", new_callable=io.StringIO) as output):
            self.assertEqual(run_context_command(Namespace(json=True)), 1)
        self.assertFalse(json.loads(output.getvalue())["ok"])

    def test_text_lists_safe_known_entrypoints_without_reading_bundles(self):
        from lib.agent.discovery import run_context_command
        from argparse import Namespace

        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            names = (".agents/skills/basaltwater-subagents", ".claude/skills/basaltwater-subagents",
                     ".agents/skills/basaltwater-desktop", ".agents/skills/personal-helper")
            for name in names:
                directory = home / name
                directory.mkdir(parents=True)
                entrypoint = directory / "SKILL.md"
                entrypoint.write_text("Local guidance")
                entrypoint.chmod(0o644)
            (home / names[2] / "SKILL.md").chmod(0o666)
            (home / ".agents/skills/basaltwater-t3code").symlink_to(home / names[0])
            with (patch("lib.user_paths.effective_home", return_value=temporary),
                  patch("lib.agent.discovery.shutil.which", return_value=None),
                  patch("lib.agent.skill_catalog._read", side_effect=AssertionError("Skill file read")),
                  patch("lib.agent.skill_catalog._source_bundle", side_effect=AssertionError("Bundle loaded")),
                  patch("subprocess.Popen", side_effect=AssertionError("Discovery must not execute tools")),
                  patch("sys.stdout", new_callable=io.StringIO) as output):
                self.assertEqual(run_context_command(Namespace(json=False)), 0)
        text = output.getvalue()
        self.assertEqual(text.count("basaltwater-subagents"), 1)
        for omitted in ("basaltwater-t3code", "basaltwater-desktop", "personal-helper", "/skills/",
                        "basaltw agent storage --help"):
            self.assertNotIn(omitted, text)
        self.assertIn("Resources:", text)
        self.assertIn("basaltw agent context --json", text)

    def test_context_mentions_backups_only_where_the_service_listens(self):
        from argparse import Namespace
        from lib.agent.discovery import run_context_command

        with tempfile.TemporaryDirectory() as temporary:
            for path, expected in ((temporary, True), (f"{temporary}/absent", False)):
                with self.subTest(expected=expected), patch("lib.agent.discovery.BACKUP_SOCKET", path), \
                        patch("sys.stdout", new_callable=io.StringIO) as output:
                    self.assertEqual(run_context_command(Namespace(json=False)), 0)
                self.assertEqual("basaltw agent backups --help" in output.getvalue(), expected)

    def test_context_includes_compute_resources_summary_and_guidance(self):
        result = self.inspect()
        compute = result["compute_resources"]
        self.assertIn("recommended_parallel_jobs", compute)
        self.assertIn("parallel_tests_recommended", compute)
        self.assertIn("summary_line", compute)
        self.assertGreaterEqual(compute["recommended_parallel_jobs"], 1)

    def test_context_surfaces_basaltwater_web_when_installed(self):
        from argparse import Namespace
        from lib.agent.discovery import run_context_command

        installed = {"basaltwater-web", "git"}
        with (patch("lib.agent.discovery.platform.system", return_value="Linux"),
              patch("lib.agent.discovery.platform.release", return_value="6.12.0"),
              patch("lib.agent.discovery.platform.freedesktop_os_release", return_value={"ID": "debian"}),
              patch("lib.agent.discovery.is_cachyos", return_value=False),
              patch("lib.agent.discovery.inspect_skill_catalogs", return_value={"catalogs": []}),
              patch("lib.agent.discovery.installed_skill_names", return_value=[]),
              patch("lib.user_paths.effective_home", return_value="/home/example"),
              patch("lib.agent.discovery.shutil.which", side_effect=lambda name: "/usr/local/bin/" + name if name in installed else None),
              patch("subprocess.Popen", side_effect=AssertionError("Discovery must not execute tools"))):
            result = inspect_context()
            with patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(run_context_command(Namespace(json=False)), 0)
        self.assertEqual(result["tools_on_path"]["web"], ["basaltwater-web"])
        self.assertEqual(
            result["help_routes"]["managed LAN HTTPS sites, previews and forwards"],
            "basaltwater-web --help",
        )
        self.assertIn("Web gateway: basaltwater-web routes --project . --json", output.getvalue())


if __name__ == "__main__":
    unittest.main()
