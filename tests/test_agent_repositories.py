"""Preserve sibling checkouts across equivalent HTTPS clone URL spellings."""

from __future__ import annotations

from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
from pathlib import Path
import shlex
import subprocess
import tempfile
import textwrap
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from common import agent_steps, cachyos_steps
from lib.config import SetupConfig
from lib.github_api import GitHubCredential
from lib.github_clone import github_clone_command
from lib.system_types import get_steps_for_system_type


GITHUB_REPOSITORY = "https://github.com/example/project.git"
CREDENTIAL = GitHubCredential("current user's gh login", "fictional-workspace-token")


class AgentRepositoryTests(unittest.TestCase):
    def test_agent_vm_clones_through_the_target_login_and_relays_one_warning(self):
        warning = "Warning: No GitHub credential found. Trying GitHub anonymously."
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            config = SetupConfig(
                host="localhost", username="human", system_type="agent_code_vm",
                agent_repos=[GITHUB_REPOSITORY, "https://github.com/example/second.git"],
            )
            stack.enter_context(patch.object(agent_steps, "get_user_home", return_value=directory))
            stack.enter_context(patch.object(agent_steps, "_chown_path"))
            stack.enter_context(patch("common.storage_steps.assert_declared_storage_mount"))
            run = stack.enter_context(patch.object(
                agent_steps, "_run_as_login_user",
                return_value=subprocess.CompletedProcess([], 0, warning + "\n", ""),
            ))
            log = stack.enter_context(redirect_stderr(io.StringIO()))
            agent_steps.clone_agent_repositories(config)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(log.getvalue().splitlines(), [warning])
            for url, call in zip(config.agent_repos, run.call_args_list, strict=True):
                username, home, command = call.args
                self.assertEqual((username, home), ("human", directory))
                self.assertEqual(shlex.split(command)[:2], ["/usr/bin/python3", "-I"])
                self.assertEqual(shlex.split(command)[-1], str(Path(home) / "repos" / Path(url).stem))
                self.assertTrue(call.kwargs["command_stdout_only"])

    def test_agent_profiles_create_the_repository_directory_without_a_repository(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(agent_steps, "get_user_home", return_value=str(home)))
        chown = self.enterContext(patch.object(agent_steps, "_chown_path"))
        checked = self.enterContext(patch("common.storage_steps.assert_declared_storage_mount"))
        config = SetupConfig(host="localhost", username="human", system_type="agent_vm", machine_type="vm")
        steps = [step for _, step in get_steps_for_system_type(config)]
        self.assertIn(agent_steps.prepare_agent_workspace, steps)
        self.assertNotIn(agent_steps.clone_agent_repositories, steps)

        with patch.object(agent_steps, "is_dry_run", return_value=True), redirect_stdout(io.StringIO()):
            agent_steps.prepare_agent_workspace(config)
        self.assertFalse((home / "repos").exists())
        agent_steps.prepare_agent_workspace(config)
        self.assertEqual((home / "repos").stat().st_mode & 0o777, 0o700)
        checked.assert_called_once_with(config, str(home / "repos"))
        chown.assert_called_once_with(config, str(home / "repos"))

        # The login user also needs the parents that setup creates as root.
        for clone in (False, True):
            with self.subTest(clone=clone):
                chown.reset_mock()
                config.agent_workspace = str(home / f"work-{clone}" / "client" / "repos")
                config.agent_repos = [GITHUB_REPOSITORY] if clone else None
                with patch.object(agent_steps, "_run_as_login_user", return_value=SimpleNamespace(
                        returncode=0, stdout="", stderr="")), redirect_stdout(io.StringIO()):
                    (agent_steps.clone_agent_repositories if clone else agent_steps.prepare_agent_workspace)(config)
                self.assertTrue(Path(config.agent_workspace).is_dir())
                chown.assert_called_once_with(config, str(home / f"work-{clone}"))

        # A network share is not attached yet, so nothing may land below its mount point.
        config.smb_mounts = [[str(home / "share"), "192.168.20.60", "example:example", "data", "/"]]
        config.agent_workspace, config.agent_repos = str(home / "share" / "repos"), None
        agent_steps.prepare_agent_workspace(config)
        self.assertFalse((home / "share").exists())
        config.agent_workspace = None
        chown.reset_mock()

        # A directory or link that the user already chose stays as it is.
        (home / "repos").rmdir()
        (home / "repos").symlink_to(home / "elsewhere")
        agent_steps.prepare_agent_workspace(config)
        self.assertTrue((home / "repos").is_symlink())
        chown.assert_not_called()

    def test_login_user_clone_uses_proactive_header_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            gh = home / "gh"
            gh.write_text("#!/bin/sh\n"
                          'test "$*" = "auth token --hostname github.com" || exit 2\n'
                          f"printf '%s\\n' {shlex.quote(CREDENTIAL.token)}\n")
            gh.chmod(0o755)
            git = home / "git"
            record = home / "header-path"
            git.write_text(textwrap.dedent(f"""\
                #!/usr/bin/python3
                import os
                from pathlib import Path
                import stat
                import sys

                args = sys.argv[1:]
                assert "GH_TOKEN" not in os.environ
                if args[:2] == ["ls-remote", "--get-url"]:
                    print(args[-1])
                else:
                    config = Path(next(arg.split("=", 1)[1] for arg in args if arg.startswith("include.path=")))
                    assert stat.S_IMODE(config.stat().st_mode) == 0o600
                    assert {CREDENTIAL.basic()!r} not in str(args)
                    assert config.read_text().strip().endswith("Authorization: Basic " + {CREDENTIAL.basic()!r})
                    assert args[-3:] == ["--", {GITHUB_REPOSITORY!r}, "checkout"]
                    Path({str(record)!r}).write_text(str(config))
                """))
            git.chmod(0o755)
            command = shlex.split(github_clone_command(GITHUB_REPOSITORY, "checkout"))
            result = subprocess.run(
                command, cwd=home, env={"PATH": f"{directory}:/usr/bin:/bin", "HOME": directory},
                capture_output=True, text=True, timeout=10, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((result.stdout, result.stderr), ("", ""))
            self.assertFalse(Path(record.read_text()).exists())

    def test_cachyos_clone_uses_a_proactive_header(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            config = SetupConfig(host="localhost", username="human", system_type="agent_cachyos",
                                 agent_repos=[GITHUB_REPOSITORY])
            paths = []

            def run(command, home, **kwargs):
                self.assertEqual(home, workspace)
                if command[1:3] == ["ls-remote", "--get-url"]:
                    return subprocess.CompletedProcess(command, 0, GITHUB_REPOSITORY + "\n", "")
                self.assertEqual(command[-4:], ["clone", "--", GITHUB_REPOSITORY, str(workspace / "repos/project")])
                self.assertFalse(kwargs["check"])
                header_path = Path(next(arg.split("=", 1)[1] for arg in command if arg.startswith("include.path=")))
                self.assertIn(CREDENTIAL.basic(), header_path.read_text())
                paths.append(header_path)
                return subprocess.CompletedProcess(command, 0, "", "")

            with (patch.object(cachyos_steps, "_home", return_value=workspace),
                  patch.object(cachyos_steps, "_user_run", side_effect=run),
                  patch("lib.github_api.resolve_github_credential", return_value=CREDENTIAL)):
                cachyos_steps.prepare_cachyos_workspace(config)
            self.assertEqual(len(paths), 1)
            self.assertFalse(paths[0].exists())

    def check_existing(self, profile: str, requested: str, actual: str) -> list[list[str]]:
        with tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
            home = Path(temporary)
            destination = home / "workspace/project"
            (destination / ".git").mkdir(parents=True)
            marker = destination / "personal.txt"
            marker.write_text("unfinished work\n")
            config = SetupConfig(host="localhost", username="human", system_type=profile,
                                 agent_workspace=str(destination.parent), agent_repos=[requested])
            commands = []

            def run(argv, **kwargs):
                commands.append(argv)
                self.assertEqual(argv[:3], ["git", "-C", str(destination)])
                if argv[3:] == ["remote", "get-url", "origin"]:
                    output = actual
                elif argv[3:] == ["rev-parse", "--show-toplevel"]:
                    output = str(destination)
                elif argv[3:] == ["rev-parse", "--absolute-git-dir"]:
                    output = str(destination / ".git")
                else:
                    self.fail(f"Unexpected repository mutation: {argv}")
                return subprocess.CompletedProcess(argv, 0, output + "\n", "")

            if profile == "agent_cachyos":
                stack.enter_context(patch.object(cachyos_steps, "_home", return_value=home))
                stack.enter_context(patch.object(cachyos_steps, "_user_run",
                                          side_effect=lambda argv, account_home, **kwargs: run(argv, **kwargs)))
                operation = cachyos_steps.prepare_cachyos_workspace
            else:
                stack.enter_context(patch.object(agent_steps, "get_user_home", return_value=str(home)))
                stack.enter_context(patch.object(agent_steps, "_chown_path"))
                stack.enter_context(patch.object(agent_steps, "is_dry_run", return_value=False))
                stack.enter_context(patch("common.storage_steps.assert_declared_storage_mount"))
                stack.enter_context(patch.object(agent_steps, "_run_as_login_user",
                                          side_effect=lambda user, account_home, command, **kwargs:
                                          run(shlex.split(command), **kwargs)))
                operation = agent_steps.clone_agent_repositories
            try:
                operation(config)
            finally:
                self.assertEqual(marker.read_text(), "unfinished work\n")
            return commands

    def test_equivalent_https_origins_retain_existing_checkouts(self):
        base = "https://github.com/example/project"
        for profile in ("agent_cachyos", "agent_code_vm"):
            for requested, actual in ((base + ".git", base), (base, base + ".git/")):
                with self.subTest(profile=profile, requested=requested, actual=actual):
                    commands = self.check_existing(profile, requested, actual)
                    self.assertTrue(commands)

    def test_different_origins_still_fail_without_repository_changes(self):
        requested = "https://github.com/example/project.git"
        for profile in ("agent_cachyos", "agent_code_vm"):
            for actual in ("https://github.com/other/project", "https://git.example.net/example/project.git",
                           "git@github.com:example/project.git"):
                with self.subTest(profile=profile, actual=actual):
                    with self.assertRaisesRegex((ValueError, RuntimeError), "different origin"):
                        self.check_existing(profile, requested, actual)
