"""Preserve sibling checkouts across equivalent HTTPS clone URL spellings."""

from __future__ import annotations

from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
import os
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
            stack.enter_context(patch.object(agent_steps, "_give_agent_workspace"))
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
                self.assertTrue(call.kwargs.get("login_shell", True))

    def prepare_workspace(self, config, *, writable=True, clone=False):
        """Run one setup step as a stand-in for root, and return the new owners and the output."""
        given = []
        login = SimpleNamespace(pw_name="human", pw_uid=os.getuid() + 1, pw_gid=os.getgid() + 1)
        step = agent_steps.clone_agent_repositories if clone else agent_steps.prepare_agent_workspace
        with (
            patch.object(agent_steps.pwd, "getpwnam", return_value=login),
            patch.object(agent_steps.os, "fchown", side_effect=lambda descriptor, uid, gid: given.append(
                (os.readlink(f"/proc/self/fd/{descriptor}"), uid, gid))),
            patch.object(agent_steps, "_run_as_login_user", return_value=SimpleNamespace(
                returncode=0 if writable else 1, stdout="", stderr="")),
            redirect_stdout(io.StringIO()) as output,
        ):
            step(config)
        self.assertLessEqual({owner[1:] for owner in given}, {(login.pw_uid, login.pw_gid)})
        return [path for path, *_owner in given], output.getvalue()

    def workspace_fixture(self):
        root = Path(os.path.realpath(self.enterContext(tempfile.TemporaryDirectory())))
        root.chmod(0o755)
        home = root / "home/human"
        home.mkdir(parents=True)
        self.enterContext(patch.object(agent_steps, "get_user_home", return_value=str(home)))
        checked = self.enterContext(patch("common.storage_steps.assert_declared_storage_mount"))
        config = SetupConfig(host="localhost", username="human", system_type="agent_vm", machine_type="vm")
        return root, home, config, checked

    def test_agent_profiles_create_the_repository_directory_without_a_repository(self):
        _root, home, config, checked = self.workspace_fixture()
        steps = [step for _, step in get_steps_for_system_type(config)]
        self.assertIn(agent_steps.prepare_agent_workspace, steps)
        self.assertNotIn(agent_steps.clone_agent_repositories, steps)

        with patch.object(agent_steps, "is_dry_run", return_value=True):
            self.prepare_workspace(config)
        self.assertFalse((home / "repos").exists())
        self.assertEqual(self.prepare_workspace(config), ([str(home / "repos")], ""))
        self.assertEqual((home / "repos").stat().st_mode & 0o777, 0o700)
        checked.assert_called_once_with(config, str(home / "repos"))

        # A network share is not attached yet, so nothing may land below its mount point.
        config.smb_mounts = [[str(home / "share"), "192.168.20.60", "example:example", "data", "/"]]
        config.agent_workspace = str(home / "share" / "repos")
        self.assertEqual(self.prepare_workspace(config), ([], ""))
        self.assertFalse((home / "share").exists())

    def test_login_user_owns_the_way_to_its_repositories(self):
        root, home, config, _checked = self.workspace_fixture()
        for clone in (False, True):
            with self.subTest(clone=clone):
                work = home / f"work-{clone}"
                config.agent_workspace = str(work / "client/repos")
                config.agent_repos = [GITHUB_REPOSITORY] if clone else None
                expected = [str(work), str(work / "client"), config.agent_workspace]
                self.assertEqual(self.prepare_workspace(config, clone=clone)[0], expected)
                # Directories that an earlier setup left to root are repaired.
                # Files keep their owner.
                (work / "client/repos/checkout").mkdir()
                given, output = self.prepare_workspace(config, clone=clone)
                self.assertEqual(given, expected)
                self.assertIn(f"{work / 'client'} now belongs to human\n", output)

        disk, config.agent_repos = root / "disk", None
        closed, shared, repositories = disk / "closed", disk / "closed/shared", disk / "closed/shared/repos"
        repositories.mkdir(parents=True)
        config.agent_workspace = str(repositories)
        (shared / "other").mkdir()
        for mode, extra, expected in (
            (0o700, None, [closed, repositories]),
            (0o700, "other", [repositories]),
            (0o755, None, [repositories]),
        ):
            with self.subTest(mode=mode, extra=extra):
                closed.chmod(mode)
                if extra:
                    (closed / extra).mkdir()
                self.assertEqual(self.prepare_workspace(config)[0], [str(path) for path in expected])
                if extra:
                    (closed / extra).rmdir()

    def test_directories_of_other_accounts_stay_and_are_reported(self):
        _root, home, config, _checked = self.workspace_fixture()
        repositories = home / "repos"
        repositories.mkdir()
        with patch.object(agent_steps.os, "geteuid", return_value=os.getuid() + 7):
            self.assertEqual(self.prepare_workspace(config), ([], ""))
            given, output = self.prepare_workspace(config, writable=False)
        self.assertEqual(given, [])
        self.assertIn(f"! human cannot create repositories in {repositories}", output)

        # A link or file that the user already chose stays as it is.
        repositories.rmdir()
        repositories.symlink_to(home / "elsewhere")
        self.assertEqual(self.prepare_workspace(config), ([], ""))
        self.assertTrue(repositories.is_symlink())
        repositories.unlink()
        repositories.write_text("notes")
        self.assertEqual(self.prepare_workspace(config, writable=False)[0], [])
        self.assertEqual(repositories.read_text(), "notes")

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
                stack.enter_context(patch.object(agent_steps, "_give_agent_workspace"))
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
