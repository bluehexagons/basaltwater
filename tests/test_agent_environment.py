"""Tests for read-only project environment discovery."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from desktop.browser_session import BROWSERS
from lib import user_paths
from lib.agent import cli as agent_cli, environment as agent_environment, workspace as agent_workspace
from lib.installation_info import inspect_installation_provenance
from lib.agent.probe import ProbeResult


class TestAgentEnvironment(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.file = Path(self.directory, agent_environment.PROJECT_FILE)
        self.git = self.enterContext(patch.object(
            agent_workspace, "_git", return_value=subprocess.CompletedProcess([], 0, "", ""),
        ))
        self.cachyos = self.enterContext(patch.object(agent_environment, "is_cachyos", return_value=False))
        self.kernel = self.enterContext(patch.object(agent_environment.platform, "release", return_value="6.12-debian"))
        self.provenance = self.enterContext(patch.object(agent_environment, "inspect_installation_provenance",
                                                        return_value=inspect_installation_provenance(self.directory)))

    def declaration(self, **fields) -> None:
        self.file.write_text(json.dumps({"version": 1, **fields}), encoding="utf-8")

    def test_missing_declarations_do_not_invent_deployments(self) -> None:
        with (
            patch.object(agent_workspace, "_repository_root", return_value=self.directory),
            patch.object(user_paths, "effective_home", return_value=self.directory),
            patch.object(agent_workspace, "_worktree_record", return_value={"branch": "dev", "head": "a" * 40, "dirty": False}),
            patch.object(agent_environment.shutil, "which", side_effect=lambda name: "/bin/agy" if name == "agy" else None),
            patch.object(agent_environment.subprocess, "run") as execute,
        ):
            result = agent_environment.inspect_environment(self.directory)
        self.assertIsNone(result["current_deployment"])
        self.assertEqual(result["undeclared_branches"], ["dev", "staging"])
        self.assertEqual(result["deployments"], {})
        self.assertIsNone(result["tools"]["yarn"])
        self.assertEqual(result["tools"]["agy"], "/bin/agy")
        self.assertEqual(result["desktop_applications"], {})
        self.assertEqual(result["desktop_skills"], [])
        self.assertEqual(result["publishing"]["tools"], {"butler": None, "steamcmd": None})
        self.assertEqual(result["publishing"]["readiness"], "unverified")
        execute.assert_not_called()

    def test_development_scope_discovers_ci_without_exposing_or_executing_steps(self):
        manifest = Path(self.directory, "basaltwater.json")

        def discover():
            result = agent_environment.inspect_environment(self.directory, capabilities=["development"])
            return agent_environment.scoped_environment(result, ["development"])["project_build"]

        with (
            patch.object(agent_workspace, "_repository_root", return_value=self.directory),
            patch.object(agent_environment.subprocess, "run", side_effect=AssertionError("Unexpected process")),
        ):
            self.assertEqual(discover(), {"status": "absent"})
            manifest.write_text(json.dumps({"version": 1, "components": [], "build_runtimes": ["go"],
                                            "ci": {"test": [{"argv": ["private-tool"], "env": {"KEY": "private-value"}}]}}))
            result = discover()
            self.assertEqual(result["status"], "configured")
            self.assertEqual(result["ci_stages"], {"test": 1})
            self.assertEqual(result["declared_runtimes"], ["go"])
            self.assertEqual(result["ci_preview_argv"],
                             ["basaltw", "manifest", "ci", self.directory, "--dry-run", "--json"])
            self.assertNotIn("private-", json.dumps(result))
            manifest.write_text("bad JSON")
            self.assertEqual(discover()["status"], "invalid")
            with patch("lib.project_manifest.load_manifest", side_effect=AssertionError("Unrelated scope")):
                agent_environment.inspect_environment(self.directory, capabilities=["publishing"])

    def test_publishing_scope_reports_only_validated_project_policy(self) -> None:
        plan = Path(self.directory, ".basaltwater", "publishing.json")
        plan.parent.mkdir()

        def discover():
            result = agent_environment.inspect_environment(self.directory, capabilities=["publishing"])
            return result["publishing"]["plan"]

        with (
            patch.object(agent_workspace, "_repository_root", return_value=self.directory),
            patch.object(user_paths, "effective_home", return_value=self.directory),
            patch.object(agent_environment.subprocess, "run", side_effect=AssertionError("Unexpected process")),
            patch("lib.publishing.auth.credential_paths", side_effect=AssertionError("Authentication inspection")),
        ):
            self.assertEqual(discover(), {"status": "absent"})
            plan.write_text(json.dumps({"version": 2, "builds": {"linux": {"archive": "private-file.zip"}},
                                        "steam": {"full": {"app": "1000", "depots": {"1001": "linux"},
                                                           "version_branch": "v{major}.{minor}.x", "stable_line": "1.10",
                                                           "testing_branch": "private-beta"}}}))
            summary = discover()
            self.assertEqual(summary["status"], "configured")
            self.assertNotIn("private-", json.dumps(summary))
            self.assertEqual(summary["check_argv"], ["basaltw", "manifest", "check", self.directory, "--json"])
            tracks = {row["stage"]: row for row in summary["tracks"]}
            self.assertEqual(tracks["live"]["stable_line"], "1.10")
            self.assertEqual(tracks["testing"]["depot_count"], 1)
            self.assertEqual(tracks["testing"]["providers"], ["steam"])
            self.assertNotIn("stable_line", tracks["testing"])
            plan.write_text("private-invalid")
            self.assertEqual(discover(), {"status": "invalid", "check_argv": summary["check_argv"]})
            plan.unlink()
            plan.symlink_to(self.file)
            self.assertEqual(discover()["status"], "invalid")
            with patch("lib.manifest_publishing.discover_plan", side_effect=AssertionError("Unrelated scope")):
                agent_environment.inspect_environment(self.directory, capabilities=["installation"])

    def test_publishing_discovery_and_guidance_never_inspect_authentication(self) -> None:
        with (
            patch.object(agent_workspace, "_repository_root", return_value=self.directory),
            patch.object(user_paths, "effective_home", return_value=self.directory),
            patch.object(agent_workspace, "_worktree_record", return_value={"branch": "main", "head": "a" * 40, "dirty": False}),
            patch.object(agent_environment.shutil, "which", side_effect=lambda name: "/bin/" + name if name in ("butler", "steamcmd") else None),
            patch.object(agent_environment.subprocess, "run") as execute,
            patch("lib.publishing.auth.credential_paths", side_effect=AssertionError("Authentication inspection")),
            patch("http.client.HTTPSConnection", side_effect=AssertionError("Provider request")),
            redirect_stdout(output := StringIO()),
        ):
            result = agent_environment.inspect_environment(self.directory)
            self.assertEqual(agent_environment.run_manifest_command(argparse.Namespace(repository=self.directory, json=False)), 0)
        self.assertEqual(result["publishing"]["tools"], {"butler": "/bin/butler", "steamcmd": "/bin/steamcmd"})
        self.assertEqual(result["publishing"]["readiness"], "unverified")
        self.assertIn("Publishing tools: butler, steamcmd", output.getvalue())
        self.assertIn("human review", output.getvalue())
        self.assertIn("manual on Steamworks", output.getvalue())
        execute.assert_not_called()

    def test_cachyos_uses_native_launches_and_skills_without_xrdp_instructions(self) -> None:
        self.cachyos.return_value = True
        names = ("basaltwater-cachyos-desktop", "basaltwater-cachyos-workstation", "basaltwater-desktop")
        for name in names:
            skill = Path(self.directory, ".agents/skills", name, "SKILL.md")
            skill.parent.mkdir(parents=True)
            skill.write_text("Local guidance")
            skill.chmod(0o644)
        with (
            patch.object(agent_workspace, "_repository_root", return_value=self.directory),
            patch.object(user_paths, "effective_home", return_value=self.directory),
            patch.object(agent_workspace, "_worktree_record", return_value={"branch": "main", "head": "a" * 40, "dirty": False}),
            patch.object(agent_environment.shutil, "which", side_effect=lambda name: "/usr/bin/" + name),
            patch.object(agent_environment.subprocess, "run") as execute,
        ):
            result = agent_environment.inspect_environment(self.directory)
        self.assertEqual(result["desktop_skills"], [
            str(Path(self.directory, ".agents/skills", name, "SKILL.md")) for name in names[:2]
        ])
        for name, application in result["desktop_applications"].items():
            with self.subTest(application=name):
                expected = [application["executable"]]
                if name in BROWSERS:
                    expected = ["basaltw", "desktop", "--native", "develop", "browser",
                                "--browser", name, "--project", self.directory]
                self.assertEqual(application["launch_argv"], expected)
                self.assertEqual(application["desktop_backend"], "native-session")
                self.assertEqual(application["readiness"], "unverified")
                self.assertTrue(application["instructions"])
                self.assertNotIn("basaltw desktop", " ".join(application["instructions"]))
        self.assertEqual(result["host_profile"], "cachyos-workstation")
        self.assertEqual(result["health_command"], "basaltw local cachyos-doctor --json")
        self.assertIn("native CachyOS workstation", result["publishing"]["instructions"][0])
        self.assertEqual(result["publishing"]["readiness"], "outside-host-role")
        self.assertIsNone(result["publishing"]["management_command"])
        self.assertEqual(result["development"]["intended_use"], "development-and-testing")
        self.assertEqual(result["development"]["final_build_host"], "debian")
        for command in ("butler login", "steamcmd +login", "publish upload", "publish auth"):
            self.assertNotIn(command, " ".join(result["publishing"]["instructions"]))
        self.assertNotIn("on this VM", " ".join(result["publishing"]["instructions"]))
        self.assertEqual(result["browser"]["preferred_provider"], "active-session")
        execute.assert_not_called()

    def test_legacy_browser_directory_does_not_claim_browser_availability(self) -> None:
        legacy = Path(self.directory, ".local/state/basaltwater/playwright-mcp")
        legacy.mkdir(parents=True)
        with (
            patch.object(agent_workspace, "_repository_root", return_value=self.directory),
            patch.object(user_paths, "effective_home", return_value=self.directory),
            patch.object(agent_workspace, "_worktree_record", return_value={"branch": "main", "head": "a" * 40, "dirty": False}),
            patch.object(agent_environment.shutil, "which", return_value=None),
            redirect_stdout(output := StringIO()),
        ):
            self.assertEqual(agent_environment.run_manifest_command(argparse.Namespace(repository=self.directory, json=False)), 0)
            result = agent_environment.inspect_environment(self.directory)
        self.assertEqual(result["browser"]["managed_playwright"]["readiness"], "not-on-path")
        self.assertIn("preview_status and preview_open", output.getvalue())
        self.assertIn("Legacy browser artifacts:", output.getvalue())
        self.assertNotIn("Browser evidence:", output.getvalue())

    def test_browser_manifest_labels_the_managed_mcp_launcher_context(self) -> None:
        launcher = "/usr/local/bin/basaltwater-playwright-mcp"
        parser = argparse.ArgumentParser()
        agent_environment.add_manifest_parser(parser.add_subparsers())
        args = parser.parse_args(["manifest", self.directory, "--capability", "browser", "--json"])
        with (
            patch.object(agent_workspace, "_repository_root", return_value=self.directory),
            patch.object(agent_environment.shutil, "which",
                         side_effect=lambda name: launcher if name == "basaltwater-playwright-mcp" else None),
            patch("lib.agent.browser._runtime", return_value=None),
            patch("lib.agent.browser.browser_registrations", return_value={}),
            redirect_stdout(output := StringIO()),
        ):
            self.assertEqual(agent_environment.run_manifest_command(args), 0)
        browser = json.loads(output.getvalue())["browser"]
        summary = browser["managed_playwright"]
        self.assertEqual(summary["executable"], launcher)
        self.assertEqual(summary["context"], "managed-mcp")
        context = next(item for item in browser["contexts"]
                       if (item["engine"], item["context"]) == (summary["engine"], summary["context"]))
        self.assertIn("managed-mcp", context["verification_argv"])

    def test_wsl_does_not_advertise_xrdp_or_debian_management(self) -> None:
        self.kernel.return_value = "6.6.87.2-microsoft-standard-WSL2"
        with (
            patch.object(agent_workspace, "_repository_root", return_value=self.directory),
            patch.object(user_paths, "effective_home", return_value=self.directory),
            patch.object(agent_workspace, "_worktree_record", return_value={"branch": "main", "head": "a" * 40, "dirty": False}),
            patch.object(agent_environment.shutil, "which", side_effect=lambda name: "/usr/bin/" + name),
            patch.object(agent_environment.subprocess, "run") as execute,
        ):
            result = agent_environment.inspect_environment(self.directory)
        self.assertEqual(result["host_profile"], "ubuntu-wsl")
        self.assertIsNone(result["health_command"])
        self.assertIsNone(result["development"])
        self.assertIsNone(result["publishing"]["management_command"])
        self.assertEqual(result["publishing"]["readiness"], "outside-host-role")
        for application in result["desktop_applications"].values():
            self.assertEqual(application["launch_argv"], [application["executable"]])
            self.assertEqual(application["desktop_backend"], "wslg-unverified")
            self.assertIsNone(application["automation_command"])
            self.assertNotIn("basaltw desktop", " ".join(application["instructions"]))
        execute.assert_not_called()

    def test_desktop_discovery_provides_workflows_without_claiming_readiness(self) -> None:
        skill = Path(self.directory, ".agents/skills/basaltwater-desktop/SKILL.md")
        skill.parent.mkdir(parents=True)
        skill.write_text("Desktop guidance")
        skill.chmod(0o644)
        with (
            patch.object(agent_workspace, "_repository_root", return_value=self.directory),
            patch.object(user_paths, "effective_home", return_value=self.directory),
            patch.object(agent_workspace, "_worktree_record", return_value={"branch": "main", "head": "a" * 40, "dirty": False}),
            patch.object(agent_environment.shutil, "which", side_effect=lambda name: "/bin/" + name if name in (
                "blender", "krita", "gimp", "inkscape", "audacity", "shotcut",
                "ffprobe", "convert", "identify", "exiftool",
            ) else None),
            patch.object(agent_environment.subprocess, "run") as execute,
        ):
            result = agent_environment.inspect_environment(self.directory)
        self.assertEqual(set(result["desktop_applications"]), {
            "blender", "krita", "gimp", "inkscape", "audacity", "shotcut",
        })
        blender = result["desktop_applications"]["blender"]
        self.assertEqual(blender["executable"], "/bin/blender")
        self.assertEqual(blender["readiness"], "unverified")
        self.assertEqual(blender["launch_argv"], ["basaltw", "desktop", "exec", "--", "/bin/blender"])
        self.assertEqual(blender["desktop_backend"], "shared-xrdp")
        self.assertIn("background rendering", blender["workflows"])
        self.assertTrue(any("--background" in instruction for instruction in blender["instructions"]))
        for name in ("krita", "gimp", "inkscape", "audacity", "shotcut"):
            with self.subTest(application=name):
                application = result["desktop_applications"][name]
                self.assertEqual(application["readiness"], "unverified")
                self.assertTrue(any("export" in instruction for instruction in application["instructions"]))
        for name in ("ffprobe", "convert", "identify", "exiftool"):
            self.assertEqual(result["tools"][name], "/bin/" + name)
        self.assertEqual(result["desktop_skills"], [str(skill)])
        execute.assert_not_called()

    def test_claude_only_desktop_guidance_is_discoverable_on_both_platforms(self) -> None:
        for native, name in ((False, "basaltwater-desktop"), (True, "basaltwater-cachyos-desktop")):
            with self.subTest(native=native):
                self.cachyos.return_value = native
                skill = Path(self.directory, ".claude/skills", name, "SKILL.md")
                skill.parent.mkdir(parents=True)
                skill.write_text("Personal guidance")
                skill.chmod(0o644)
                with (
                    patch.object(agent_workspace, "_repository_root", return_value=self.directory),
                    patch.object(user_paths, "effective_home", return_value=self.directory),
                    patch.object(agent_workspace, "_worktree_record", return_value={"branch": "main", "head": "a" * 40, "dirty": False}),
                    patch.object(agent_environment.shutil, "which", return_value="/bin/tool"),
                    patch.object(agent_environment.subprocess, "run") as execute,
                ):
                    result = agent_environment.inspect_environment(self.directory)
                self.assertEqual(result["desktop_skills"], [str(skill)])
                self.assertEqual(result["skills"]["session_access"], "unverified")
                execute.assert_not_called()

    def test_summary_includes_application_specific_instructions(self) -> None:
        result = {
            "tools": {"blender": "/bin/blender"},
            "publishing": {"tools": {"butler": None, "steamcmd": None}, "readiness": "unverified"},
            "desktop_applications": {"blender": {**agent_environment.DESKTOP_APPLICATIONS["blender"], "readiness": "unverified"}},
            "desktop_skills": [],
            "skills": {"catalogs": []},
            "workspace": {"repository": self.directory, "branch": "main", "commit": "a" * 40, "worktree_root": self.directory, "legacy_browser_artifacts": self.directory, "artifact_directories": []},
            "browser": {"instructions": "Use session browser", "managed_playwright": {"readiness": "not-on-path"}},
            "deployments": {}, "undeclared_branches": ["dev", "staging"],
            "required_tools": {}, "recipes": {},
            "health_command": "basaltw agent doctor --all-capabilities --json",
        }
        output = StringIO()
        with patch.object(agent_environment, "inspect_environment", return_value=result), redirect_stdout(output):
            status = agent_environment.run_manifest_command(argparse.Namespace(repository=self.directory, json=False))
        self.assertEqual(status, 0)
        self.assertIn("Desktop: blender", output.getvalue())
        self.assertIn("--render-frame 1", output.getvalue())
        self.assertIn("readiness unverified", output.getvalue())

    def test_explicit_mappings_artifacts_and_current_branch(self) -> None:
        mapping = {"environment": "preproduction", "provider": "aws", "region": "us-east-1", "url": "https://staging.example.com/"}
        self.declaration(deployments={"staging": mapping}, artifact_directories=[".artifacts", ".artifacts"])
        with (
            patch.object(agent_workspace, "_repository_root", return_value=self.directory),
            patch.object(user_paths, "effective_home", return_value=self.directory),
            patch.object(agent_workspace, "_worktree_record", return_value={"branch": "staging", "head": "b" * 40, "dirty": True}),
            patch.object(agent_environment.shutil, "which", side_effect=lambda name: "/bin/git" if name == "git" else None),
        ):
            result = agent_environment.inspect_environment(self.directory)
        self.assertEqual(result["current_deployment"], mapping)
        self.assertEqual(result["undeclared_branches"], ["dev"])
        self.assertEqual(result["project_source"], str(self.file))
        self.assertTrue(result["workspace"]["dirty"])
        self.assertEqual(result["workspace"]["artifact_directories"], [{"path": ".artifacts", "ignored": True}])
        self.assertEqual(result["tools"]["git"], "/bin/git")

    def test_project_requirements_and_recipes_are_discovered_without_execution(self) -> None:
        self.declaration(
            required_tools=["blender", "scene_tool", "blender"],
            recipes={"render": {
                "description": "Render the shared validation scene",
                "argv": ["blender", "--background", "scene with spaces.blend", "--render-frame", "1"],
                "requires": ["blender", "scene_tool"],
                "version_check": {"executable": "./tools/blender", "expected": "Blender 4.5.2"},
            }},
        )
        with (
            patch.object(agent_workspace, "_repository_root", return_value=self.directory),
            patch.object(user_paths, "effective_home", return_value=self.directory),
            patch.object(agent_workspace, "_worktree_record", return_value={"branch": "main", "head": "a" * 40, "dirty": False}),
            patch.object(agent_environment.shutil, "which", side_effect=lambda name: "/bin/blender" if name == "blender" else None),
            patch.object(agent_environment.subprocess, "run") as execute,
            redirect_stdout(output := StringIO()),
        ):
            result = agent_environment.inspect_environment(self.directory)
            self.assertEqual(agent_environment.run_manifest_command(argparse.Namespace(repository=self.directory, json=False)), 0)
        self.assertEqual(result["required_tools"]["blender"], {"executable": "/bin/blender", "status": "available"})
        self.assertEqual(result["required_tools"]["scene_tool"], {"executable": None, "status": "missing"})
        self.assertEqual(result["recipes"]["render"]["missing_tools"], ["scene_tool"])
        self.assertEqual(result["recipes"]["render"]["directory"], ".")
        self.assertEqual(result["recipes"]["render"]["version_check"],
                         {"executable": "./tools/blender", "expected": "Blender 4.5.2"})
        self.assertIn("Required tool: scene_tool (missing)", output.getvalue())
        self.assertIn("Declared version: Blender 4.5.2 (./tools/blender, unverified)", output.getvalue())
        self.assertIn("'scene with spaces.blend'", output.getvalue())
        execute.assert_not_called()

    def test_invalid_requirements_and_recipes_are_rejected(self) -> None:
        recipe = {"description": "Run tests", "argv": ["python3", "tests.py"]}
        for fields in (
            {"required_tools": "blender"}, {"required_tools": ["../bin/blender"]},
            {"required_tools": ["blender\nother"]}, {"required_tools": ["tool --flag"]},
            {"required_tools": [None]}, {"required_tools": ["tool"] * 101},
            {"recipes": []}, {"recipes": {"test": {"argv": ["python3"]}}},
            {"recipes": {"test": {**recipe, "argv": []}}},
            {"recipes": {"test": {**recipe, "argv": ["python3", "bad\nargument"]}}},
            {"recipes": {"test": {**recipe, "environment": {"TOKEN": "secret"}}}},
            {"recipes": {"test": {**recipe, "directory": "../outside"}}},
            {"recipes": {"test": {**recipe, "directory": "/tmp"}}},
            {"recipes": {"test": {**recipe, "requires": ["/bin/python3"]}}},
        ):
            with self.subTest(fields=fields):
                self.declaration(**fields)
                with self.assertRaises(ValueError):
                    agent_environment.load_project_environment(self.directory)

    def test_recipe_directory_cannot_escape_through_a_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as outside:
            Path(self.directory, "outside").symlink_to(outside, target_is_directory=True)
            self.declaration(recipes={"test": {
                "description": "Run tests", "argv": ["python3", "tests.py"], "directory": "outside",
            }})
            with self.assertRaisesRegex(ValueError, "remain below"):
                agent_environment.load_project_environment(self.directory)

    def test_invalid_version_check_declarations_are_rejected(self) -> None:
        selection = {"executable": "blender", "expected": "Blender 4.5.2"}
        for invalid in (
            None, {"executable": "blender"}, {**selection, "args": ["--help"]},
            {**selection, "executable": "--version"}, {**selection, "executable": "blender --version"},
            {**selection, "executable": "../blender"}, {**selection, "executable": "./"},
            {**selection, "expected": "Version\nOK"}, {**selection, "expected": " Blender 4.5.2"},
            {**selection, "expected": ""},
        ):
            with self.subTest(version_check=invalid):
                self.declaration(recipes={"render": {
                    "description": "Check rendering", "argv": ["./render"], "version_check": invalid,
                }})
                with self.assertRaises(ValueError):
                    agent_environment.load_project_environment(self.directory)

    def test_invalid_schema_and_mapping_are_rejected(self) -> None:
        for data in (
            {"version": True}, {"version": 2}, {"version": 1, "secrets": {}},
            {"version": 1, "deployments": []},
            {"version": 1, "deployments": {"dev": {"provider": "aws"}}},
            {"version": 1, "deployments": {"dev": {"environment": "dev", "token": "secret"}}},
            {"version": 1, "deployments": {"--unsafe": {"environment": "dev"}}},
        ):
            with self.subTest(data=data):
                self.file.write_text(json.dumps(data), encoding="utf-8")
                with self.assertRaises(ValueError):
                    agent_environment.load_project_environment(self.directory)

    def test_git_rejects_invalid_branch(self) -> None:
        self.declaration(deployments={"dev..other": {"environment": "dev"}})
        self.git.return_value.returncode = 1
        with self.assertRaisesRegex(ValueError, "branch"):
            agent_environment.load_project_environment(self.directory)

    def test_urls_cannot_include_authentication_or_untrusted_schemes(self) -> None:
        for url in ("http://dev.example.com", "https://u:p@dev.example.com", "https://dev.example.com/?token=secret", "https://dev.example.com/#token", "https://dev.example.com:bad"):
            with self.subTest(url=url):
                self.declaration(deployments={"dev": {"environment": "dev", "url": url}})
                with self.assertRaises(ValueError):
                    agent_environment.load_project_environment(self.directory)

    def test_artifacts_must_be_relative_bounded_paths(self) -> None:
        for path in ("/tmp", "../other", "a/../../other", ".", "a\nother"):
            with self.subTest(path=path):
                self.declaration(artifact_directories=[path])
                with self.assertRaises(ValueError):
                    agent_environment.load_project_environment(self.directory)

    def test_unsafe_or_oversized_declaration_is_not_read(self) -> None:
        self.file.write_bytes(b" " * (64 * 1024 + 1))
        with self.assertRaises(ValueError):
            agent_environment.load_project_environment(self.directory)
        self.file.unlink()
        target = Path(self.directory, "other.json")
        target.write_text('{"version":1}')
        self.file.symlink_to(target)
        with self.assertRaises(OSError):
            agent_environment.load_project_environment(self.directory)
        self.file.unlink()
        os.mkfifo(self.file)
        with self.assertRaises(ValueError):
            agent_environment.load_project_environment(self.directory)

    def test_command_dispatches_and_emits_machine_readable_errors(self) -> None:
        parser = argparse.ArgumentParser()
        agent_cli.add_agent_subparser(parser.add_subparsers(dest="command"))
        args = parser.parse_args(["agent", "manifest", self.directory, "--json"])
        output = StringIO()
        with patch.object(agent_environment, "inspect_environment", side_effect=ValueError("invalid declaration")), redirect_stdout(output):
            self.assertEqual(agent_cli.run_agent_command(args), 2)
        self.assertEqual(json.loads(output.getvalue()),
                         {"schema_version": 1, "ok": False, "issue": "invalid_input", "error": "invalid declaration"})

    def test_scoped_web_summary_omits_desktop_and_storefront_workflows(self) -> None:
        self.declaration(required_tools=["project-tool"], recipes={"test": {
            "description": "Run project checks", "argv": ["recipe-tool"], "requires": ["recipe-tool"],
        }})
        with (
            patch.object(agent_workspace, "_repository_root", return_value=self.directory),
            patch.object(user_paths, "effective_home", return_value=self.directory),
            patch.object(agent_workspace, "_worktree_record", return_value={"branch": "main", "head": "b" * 40, "dirty": False}),
            patch.object(agent_environment.shutil, "which", side_effect=lambda name: "/bin/" + name),
            patch.object(agent_environment.subprocess, "run") as execute,
        ):
            full = agent_environment.inspect_environment(self.directory)
            scoped = agent_environment.scoped_environment(full, ["web"])
        self.assertIn("browser", scoped)
        self.assertIn("web_gateway", scoped)
        self.assertEqual(
            scoped["web_gateway"]["routes_argv"],
            ["basaltwater-web", "routes", "--project", self.directory, "--json"],
        )
        self.assertIn("workspace", scoped)
        self.assertIn("project-tool", scoped["tools"])
        self.assertIn("recipe-tool", scoped["tools"])
        for command in ("clang-format", "clang-tidy", "glslangValidator", "llvm-symbolizer", "strace", "valgrind"):
            self.assertEqual(scoped["tools"][command], "/bin/" + command)
        self.assertNotIn("blender", scoped["tools"])
        self.assertNotIn("publishing", scoped)
        self.assertNotIn("desktop_applications", scoped)
        self.assertNotIn("skills", scoped)
        self.assertLess(len(json.dumps(scoped)), len(json.dumps(full)) / 2)
        self.assertIn("skills", agent_environment.scoped_environment(full, ["web", "skills"]))
        execute.assert_not_called()

    def test_installation_only_summary_returns_recorded_basaltwater_revision(self) -> None:
        metadata = Path(self.directory, ".basaltwater-installation.json")
        metadata.write_text(json.dumps({"schema_version": 1, "installation_type": "setup-snapshot",
                                        "version": "2.0.0rc1", "commit": "a" * 40, "branch": "main", "dirty": True}))
        parser = argparse.ArgumentParser()
        agent_cli.add_agent_subparser(parser.add_subparsers(dest="command"))
        args = parser.parse_args(["agent", "manifest", self.directory, "--capability", "installation", "--json"])
        with (
            patch.object(agent_environment, "inspect_installation_provenance", wraps=inspect_installation_provenance),
            patch.object(agent_workspace, "_repository_root", return_value=self.directory),
            patch.object(user_paths, "effective_home", return_value=self.directory),
            patch.object(agent_workspace, "_worktree_record", return_value={"branch": "main", "head": "b" * 40, "dirty": False}),
            patch.object(agent_environment, "__file__", str(Path(self.directory, "lib/agent/environment.py"))),
            patch.object(agent_environment.shutil, "which", return_value=None),
            patch.object(agent_environment.subprocess, "run") as execute,
            redirect_stdout(output := StringIO()),
        ):
            self.assertEqual(agent_cli.run_agent_command(args), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["basaltwater"], inspect_installation_provenance(self.directory))
        self.assertEqual(result["basaltwater"]["evidence_source"], "setup-receipt")
        self.assertNotIn("workspace", result)
        self.assertNotIn("tools", result)
        execute.assert_not_called()

    def test_unrecorded_source_does_not_confuse_project_commit_with_installation(self) -> None:
        with (
            patch.object(agent_workspace, "_repository_root", return_value=self.directory),
            patch.object(user_paths, "effective_home", return_value=self.directory),
            patch.object(agent_workspace, "_worktree_record", return_value={"branch": "main", "head": "b" * 40, "dirty": False}),
            patch.object(agent_environment.shutil, "which", return_value=None),
        ):
            result = agent_environment.inspect_environment(self.directory)
        self.assertIsNone(result["basaltwater"]["commit"])
        self.assertIsNone(result["basaltwater"]["dirty"])
        self.assertEqual(result["workspace"]["commit"], "b" * 40)

    def test_opt_in_runtime_selection_keeps_path_inventory_and_project_versions_separate(self) -> None:
        root = Path(self.directory)
        (root / ".git").mkdir()
        (root / ".nvmrc").write_text("26")
        (root / "package.json").write_text('{"engines":{"node":">=26.4.0","npm":">=12"}}')
        nvm = root / "nvm"
        node = nvm / "versions/node/v26.12.1/bin/node"
        node.parent.mkdir(parents=True)
        node.write_text("never executed")
        node.chmod(0o700)
        with (
            patch.object(agent_workspace, "_repository_root", return_value=self.directory),
            patch.object(user_paths, "effective_home", return_value=self.directory),
            patch.object(agent_workspace, "_worktree_record", return_value={"branch": "main", "head": "b" * 40, "dirty": False}),
            patch.object(agent_environment.shutil, "which", side_effect=lambda name: "/usr/bin/" + name if name in ("node", "npm") else None),
            patch.dict(os.environ, {"NVM_DIR": str(nvm)}),
            patch("lib.node_toolchain.run_probe", side_effect=lambda argv, **kwargs:
                  ProbeResult("v26.12.1" if Path(argv[0]).name == "node" else "12.1.0")) as probe,
            patch("lib.node_toolchain.subprocess.run") as execute,
        ):
            passive = agent_environment.inspect_environment(self.directory)
            self.assertIsNone(passive["project_runtime"])
            probe.assert_not_called()
            result = agent_environment.inspect_environment(self.directory, project_runtime=True)
        self.assertEqual(result["tools"]["node"], "/usr/bin/node")
        self.assertEqual(result["tools"]["npm"], "/usr/bin/npm")
        runtime = result["project_runtime"]
        self.assertTrue(runtime["healthy"])
        self.assertEqual(runtime["selection"]["executable"], str(node))
        self.assertEqual(runtime["tools"], {"node": "26.12.1", "npm": "12.1.0"})
        self.assertEqual(runtime["metadata"]["pin_source"], str(root / ".nvmrc"))
        self.assertEqual(agent_environment.scoped_environment(result, ["development"])["project_runtime"], runtime)
        self.assertEqual([call.args[0] for call in probe.call_args_list], [
            [str(node), "--version"],
            [str(node), "--version"],
            [str(node.with_name("npm")), "--version"],
        ])
        execute.assert_not_called()

    def test_cli_missing_project_runtime_is_reported_without_losing_manifest(self) -> None:
        root = Path(self.directory)
        (root / ".git").mkdir()
        for pin in ("99", "22", "27"):
            with self.subTest(pin=pin):
                (root / ".nvmrc").write_text(pin)
                parser = argparse.ArgumentParser()
                agent_cli.add_agent_subparser(parser.add_subparsers(dest="command"))
                args = parser.parse_args(["agent", "manifest", self.directory, "--project-runtime",
                                          "--capability", "development", "--json"])
                with (
                    patch.object(agent_workspace, "_repository_root", return_value=self.directory),
                    patch.object(user_paths, "effective_home", return_value=self.directory),
                    patch.object(agent_workspace, "_worktree_record", return_value={"branch": "main", "head": "b" * 40, "dirty": False}),
                    patch.object(agent_environment.shutil, "which", return_value=None),
                    patch.dict(os.environ, {"NVM_DIR": str(root / "missing-nvm")}),
                    patch("lib.node_toolchain.run_probe") as probe,
                    redirect_stdout(output := StringIO()),
                ):
                    self.assertEqual(agent_cli.run_agent_command(args), 0)
                result = json.loads(output.getvalue())
                runtime = result["project_runtime"]
                self.assertEqual(runtime["issues"], ["project_node_unavailable"])
                self.assertIsNone(runtime["selection"])
                self.assertEqual(runtime["metadata"]["pin"], pin)
                self.assertIn("basaltwater", result)
                probe.assert_not_called()

    def test_explicit_managed_source_implies_context_without_replacing_invoked_identity(self) -> None:
        parser = argparse.ArgumentParser()
        agent_cli.add_agent_subparser(parser.add_subparsers(dest="command"))
        args = parser.parse_args(["agent", "manifest", self.directory, "--managed-source", self.directory,
                                  "--capability", "installation", "--json"])
        context = {"invoked": {"version": "2.0.0", "commit": "a" * 40},
                   "managed": {"version": "2.0.0", "commit": "b" * 40},
                   "same_revision": {"invoked_managed": False, "managed_service": None}}
        with (
            patch.object(agent_workspace, "_repository_root", return_value=self.directory),
            patch.object(user_paths, "effective_home", return_value=self.directory),
            patch.object(agent_workspace, "_worktree_record", return_value={"branch": "main", "head": "b" * 40, "dirty": False}),
            patch.object(agent_environment.shutil, "which", return_value=None),
            patch.object(agent_environment, "inspect_installation_context", return_value=context) as inspect,
            redirect_stdout(output := StringIO()),
        ):
            passive = agent_environment.inspect_environment(self.directory)
            self.assertIsNone(passive["installation_context"])
            inspect.assert_not_called()
            self.assertEqual(agent_cli.run_agent_command(args), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["basaltwater"], context["invoked"])
        self.assertEqual(result["installation_context"], context)
        self.assertEqual(inspect.call_args.kwargs["managed_root"], self.directory)


if __name__ == "__main__":
    unittest.main()
