"""Integration tests for the curl/wget shell installer."""

from __future__ import annotations

import glob
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import unittest


PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALL_SCRIPT = os.path.join(PROJECT_ROOT, "install.sh")
CACHYOS_INSTALL_DOC = "docs/workstations/cachyos-install.md"


class TestInstallScript(unittest.TestCase):
    def _mark_managed(self, install_dir: str) -> None:
        os.makedirs(os.path.join(install_dir, '.basaltwater'), exist_ok=True)
        with open(os.path.join(install_dir, '.basaltwater', 'managed-install'), 'w') as stream:
            stream.write('basaltwater-v1\n')

    def _system_checkout(self, environment: dict[str, str]) -> list[str]:
        environment["BASALTWATER_TEST_ROOT"] = "1"
        source = environment.pop("BASALTWATER_REPOSITORY_URL")
        commit = subprocess.check_output(["git", "-C", source, "rev-parse", "HEAD"], text=True).strip()
        return ["--source-commit", commit]

    def test_interruptions_restore_old_install_at_rename_boundaries(self):
        def _restore_default_signals() -> None:
            # Non-interactive harnesses may inherit SIG_IGN for SIGHUP; POSIX sh
            # cannot trap an ignored signal, so restore default dispositions.
            for name in ("SIGHUP", "SIGINT", "SIGTERM"):
                signum = getattr(signal, name, None)
                if signum is not None:
                    signal.signal(signum, signal.SIG_DFL)

        for boundary in ('before-backup', 'after-backup', 'after-activation'):
            for signal_name in ('HUP', 'INT', 'TERM'):
                with self.subTest(boundary=boundary, signal=signal_name), tempfile.TemporaryDirectory() as directory:
                    _, _, environment = self._create_fixture(directory)
                    install_dir = os.path.join(directory, 'installed')
                    self._mark_managed(install_dir)
                    old_file = os.path.join(install_dir, 'old-version')
                    with open(old_file, 'w') as stream:
                        stream.write('old')
                    wrapper = os.path.join(directory, 'bin', 'mv')
                    with open(wrapper, 'w') as stream:
                        stream.write(textwrap.dedent('''\
                            #!/bin/sh
                            case "$2" in
                                *.backup.*)
                                    if [ "$TEST_BOUNDARY" = before-backup ]; then
                                        kill -s "$TEST_SIGNAL" "$PPID"
                                        exit 1
                                    fi
                                    /usr/bin/mv "$@" || exit 1
                                    if [ "$TEST_BOUNDARY" = after-backup ]; then
                                        kill -s "$TEST_SIGNAL" "$PPID"
                                    fi
                                    ;;
                                *)
                                    /usr/bin/mv "$@" || exit 1
                                    case "$1" in
                                        *.new.*)
                                            if [ "$TEST_BOUNDARY" = after-activation ]; then
                                                kill -s "$TEST_SIGNAL" "$PPID"
                                            fi
                                            ;;
                                    esac
                                    ;;
                            esac
                            '''))
                    os.chmod(wrapper, 0o755)
                    environment.update(TEST_BOUNDARY=boundary, TEST_SIGNAL=signal_name)
                    result = subprocess.run(
                        ['sh', INSTALL_SCRIPT, '--install-dir', install_dir],
                        env=environment, text=True, capture_output=True, timeout=20,
                        preexec_fn=_restore_default_signals if os.name != "nt" else None,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    with open(old_file) as stream:
                        self.assertEqual(stream.read(), 'old')

    def test_refuses_unmanaged_and_symlink_install_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            home, _, environment = self._create_fixture(directory)
            unmanaged = os.path.join(directory, 'unmanaged')
            os.mkdir(unmanaged)
            symlink = os.path.join(directory, 'link')
            os.symlink(unmanaged, symlink)
            for target in (home, unmanaged, symlink, '/opt'):
                with self.subTest(target=target):
                    result = subprocess.run(
                        ['sh', INSTALL_SCRIPT, '--install-dir', target],
                        env=environment, text=True, capture_output=True, timeout=20,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('refusing install directory', result.stderr)
            self.assertTrue(os.path.isdir(unmanaged))

    def test_old_migration_archive_does_not_adopt_unmarked_source(self):
        for system in (False, True):
            with self.subTest(system=system), tempfile.TemporaryDirectory() as directory:
                _, log, environment = self._create_fixture(directory)
                pin = self._system_checkout(environment) if system else []
                target = Path(directory, "basaltwater")
                target.mkdir(mode=0o755)
                launcher = target / "basaltwater.py"
                launcher.write_text("# migrated fixture\n", encoding="utf-8")
                launcher.chmod(0o644)
                archive = target.with_name(".basaltwater-migration-fixture")
                archive.mkdir(mode=0o700)
                record = archive / "record.txt"
                record.write_text("retained migration record\n", encoding="utf-8")
                record.chmod(0o600)

                result = subprocess.run(
                    ["sh", INSTALL_SCRIPT, "--install-dir", str(target), *pin],
                    env=environment, text=True, capture_output=True, timeout=20,
                )

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("unmanaged directory", result.stderr)
                self.assertIn("docs/migration-guide.md", result.stderr)
                self.assertNotIn("Cloning Basaltwater", result.stdout)
                self.assertEqual(list(target.iterdir()), [launcher])
                self.assertEqual(launcher.read_text(), "# migrated fixture\n")
                self.assertEqual(record.read_text(), "retained migration record\n")
                self.assertEqual(record.stat().st_mode & 0o777, 0o600)
                self.assertFalse(Path(log).exists())


    def test_help_uses_explicit_agent_tool_options(self):
        result = subprocess.run(
            ["sh", INSTALL_SCRIPT, "--help"],
            check=False,
            capture_output=True,
            text=True,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--agent-tool gh", result.stdout)
        self.assertNotIn("--agent-suite", result.stdout)

    def _create_fixture(
        self,
        directory: str,
    ) -> tuple[str, str, dict[str, str]]:
        fake_home = os.path.join(directory, "home")
        source_root = os.path.join(directory, "source", "basaltwater-test")
        fake_bin = os.path.join(directory, "bin")
        log_path = os.path.join(directory, "calls.jsonl")
        os.makedirs(fake_home)
        os.makedirs(source_root)
        os.makedirs(fake_bin)

        fake_cli = os.path.join(source_root, "basaltwater.py")
        with open(fake_cli, "w", encoding="utf-8") as file_obj:
            file_obj.write(textwrap.dedent(
                """\
                from __future__ import annotations
                import json
                import os
                import sys

                with open(os.environ["BASALTWATER_TEST_LOG"], "a", encoding="utf-8") as log:
                    log.write(json.dumps(sys.argv[1:]) + "\\n")
                if len(sys.argv) > 1 and sys.argv[1] == "bootstrap":
                    if os.environ.get("BASALTWATER_TEST_BOOTSTRAP_FAIL") == "1":
                        raise SystemExit(7)
                    launcher_dir = os.path.join(os.environ["BASALTWATER_TEST_HOME"], ".local", "bin")
                    os.makedirs(launcher_dir, exist_ok=True)
                    launcher = os.path.join(launcher_dir, "basaltw")
                    with open(launcher, "w", encoding="utf-8") as output:
                        output.write("#!/bin/sh\\nexit 0\\n")
                    os.chmod(launcher, 0o755)
                """
            ))

        git_environment = os.environ.copy()
        git_environment.update({
            "GIT_AUTHOR_NAME": "basaltwater tests",
            "GIT_AUTHOR_EMAIL": "tests@example.invalid",
            "GIT_COMMITTER_NAME": "basaltwater tests",
            "GIT_COMMITTER_EMAIL": "tests@example.invalid",
        })
        policy = Path(source_root, ".basaltwater", "cleanup.json")
        policy.parent.mkdir()
        policy.write_text('{"version": 1, "rules": []}\n', encoding="utf-8")
        Path(source_root, ".gitignore").write_text(
            "/.basaltwater/*\n!/.basaltwater/cleanup.json\n", encoding="utf-8",
        )
        for git_args in [
            ["git", "init", "--initial-branch=main", source_root],
            ["git", "-C", source_root, "add", "basaltwater.py", ".gitignore", ".basaltwater/cleanup.json"],
            ["git", "-C", source_root, "commit", "-m", "fixture"],
            ["git", "-C", source_root, "tag", "v1.0.0"],
        ]:
            result = subprocess.run(
                git_args,
                check=False,
                capture_output=True,
                text=True,
                env=git_environment,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

        getent_path = os.path.join(fake_bin, "getent")
        with open(getent_path, "w", encoding="utf-8") as file_obj:
            file_obj.write(
                "#!/bin/sh\n"
                f'printf "%s:x:%s:%s::%s:%s\\n" "$2" "$(id -u)" "$(id -g)" {fake_home!r} '
                '"${BASALTWATER_TEST_SHELL:-/bin/bash}"\n'
            )
        os.chmod(getent_path, 0o755)

        id_path = os.path.join(fake_bin, "id")
        with open(id_path, "w", encoding="utf-8") as file_obj:
            file_obj.write(
                "#!/bin/sh\n"
                'if [ "${BASALTWATER_TEST_ROOT:-0}" = "1" ]; then\n'
                '    case "$1" in\n'
                '        -un) printf "root\\n" ;;\n'
                '        -u) printf "0\\n" ;;\n'
                '        *) exec /usr/bin/id "$@" ;;\n'
                '    esac\n'
                '    exit 0\n'
                "fi\n"
                'if [ "${BASALTWATER_TEST_NON_ROOT:-0}" = "1" ]; then\n'
                '    case "$1" in\n'
                '        -un) printf "testuser\\n" ;;\n'
                '        -u) printf "1000\\n" ;;\n'
                '        *) exit 0 ;;\n'
                "    esac\n"
                "    exit 0\n"
                "fi\n"
                'if [ "$1" = -u ]; then printf "1000\\n"; exit 0; fi\n'
                'exec /usr/bin/id "$@"\n'
            )
        os.chmod(id_path, 0o755)

        sudo_path = os.path.join(fake_bin, "sudo")
        with open(sudo_path, "w", encoding="utf-8") as file_obj:
            file_obj.write(
                "#!/bin/sh\n"
                'if [ -n "${BASALTWATER_TEST_SUDO_LOG:-}" ]; then\n'
                '    printf "%s\\n" "$*" >> "$BASALTWATER_TEST_SUDO_LOG"\n'
                "fi\n"
                'exec "$@"\n'
            )
        os.chmod(sudo_path, 0o755)

        sed_path = os.path.join(fake_bin, "sed")
        with open(sed_path, "w", encoding="utf-8") as file_obj:
            file_obj.write(
                "#!/bin/sh\n"
                'if [ "$#" -eq 3 ] && [ "$1" = "-n" ] && [ "$2" = "s/^ID=//p" ] && [ "$3" = "/etc/os-release" ]; then\n'
                '    printf "%s\\n" "${BASALTWATER_TEST_OS_ID:-debian}"\n'
                "    exit 0\n"
                "fi\n"
                'exec /usr/bin/sed "$@"\n'
            )
        os.chmod(sed_path, 0o755)

        systemctl_path = os.path.join(fake_bin, "systemctl")
        with open(systemctl_path, "w", encoding="utf-8") as file_obj:
            file_obj.write(
                "#!/bin/sh\n"
                'if [ "$1" != --user ] || [ "$2" != show ] || [ "$3" != basaltwater-cachyos-t3.service ]; then exit 99; fi\n'
                'printf "%s\\n" "${BASALTWATER_TEST_T3_STATE:-LoadState=not-found\nActiveState=inactive\nMainPID=0}"\n'
                'exit "${BASALTWATER_TEST_T3_STATUS:-0}"\n'
            )
        os.chmod(systemctl_path, 0o755)

        command_bin = os.path.join(directory, "command-bin")
        os.makedirs(command_bin)
        for command_name in ("ssh", "rsync", "curl"):
            command_path = os.path.join(command_bin, command_name)
            with open(command_path, "w", encoding="utf-8") as file_obj:
                file_obj.write("#!/bin/sh\nexit 0\n")
            os.chmod(command_path, 0o755)
        os.symlink(sys.executable, os.path.join(command_bin, "python3"))
        git = Path(command_bin, "git")
        git.write_text(textwrap.dedent(f"""\
            #!{sys.executable}
            import os
            import sys

            arguments = [
                {source_root!r} if arg == "https://github.com/bluehexagons/basaltwater.git" else arg
                for arg in sys.argv[1:]
            ]
            executable = {shutil.which("git")!r}
            os.execv(executable, [executable, "-c", "protocol.file.allow=always", *arguments])
            """))
        git.chmod(0o755)

        environment = os.environ.copy()
        for name in (
            "BASALTWATER_CHANNEL", "BASALTWATER_REF", "BASALTWATER_REPOSITORY_URL",
        ):
            environment.pop(name, None)
        environment["PATH"] = os.pathsep.join((
            fake_bin,
            command_bin,
            environment.get("PATH", ""),
        ))
        environment["BASALTWATER_REPOSITORY_URL"] = source_root
        environment["BASALTWATER_TEST_LOG"] = log_path
        environment["BASALTWATER_TEST_HOME"] = fake_home
        return fake_home, log_path, environment

    def test_system_installer_uses_proactive_scoped_header_and_retries_401(self):
        with tempfile.TemporaryDirectory() as directory:
            _, _, environment = self._create_fixture(directory)
            root = Path(directory)
            args = self._system_checkout(environment)
            environment["GH_TOKEN"] = "fictional-bootstrap-token"
            environment["TMPDIR"] = directory
            command = root / "command-bin/git"
            driver = command.with_name("git-fixture")
            command.rename(driver)
            calls = root / "network-attempts"
            command.write_text(textwrap.dedent(f"""\
                #!{sys.executable}
                import base64, os, pathlib, stat, sys

                argv = sys.argv[1:]
                if "clone" in argv or "fetch" in argv:
                    config = pathlib.Path(os.environ["GIT_CONFIG_GLOBAL"])
                    history = pathlib.Path({str(calls)!r})
                    attempt = history.read_text().count("\\n") if history.exists() else 0
                    with history.open("a") as stream:
                        print(config, file=stream)
                    assert "GH_TOKEN" not in os.environ
                    assert "http.followRedirects=false" in argv
                    if attempt in (0, 2):
                        encoded = base64.b64encode(b"x-access-token:fictional-bootstrap-token").decode()
                        assert encoded not in str(argv)
                        assert stat.S_IMODE(config.stat().st_mode) == 0o600
                        assert config.read_text() == '[http "https://github.com/"]\\n\\textraHeader = Authorization: Basic ' + encoded + '\\n'
                    else:
                        assert config == pathlib.Path("/dev/null")
                    if not attempt:
                        print("fatal: unable to get password from user", file=sys.stderr)
                        sys.exit(128)
                os.execv({str(driver)!r}, [{str(driver)!r}, *argv])
                """))
            command.chmod(0o755)
            result = subprocess.run(["sh", INSTALL_SCRIPT, "--install-dir", str(root / "installed"), *args],
                                    env=environment, text=True, capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            first, retry, fetch = calls.read_text().splitlines()
            self.assertEqual(first, fetch)
            self.assertEqual(retry, os.devnull)
            self.assertFalse(Path(first).exists())
            self.assertIn("GitHub rejected GH_TOKEN", result.stderr)
            self.assertNotIn(environment["GH_TOKEN"], result.stdout + result.stderr)

    def test_installer_continues_if_gh_token_lookup_hangs(self):
        with tempfile.TemporaryDirectory() as directory:
            _, _, environment = self._create_fixture(directory)
            args = self._system_checkout(environment)
            environment.pop("GH_TOKEN", None)
            environment.pop("GITHUB_TOKEN", None)
            environment.pop("SUDO_USER", None)
            root = Path(directory)
            gh = root / "bin/gh"
            reached_gh = root / "gh-started"
            gh.write_text(f'#!/bin/sh\n[ "$GH_PROMPT_DISABLED" -eq 1 ] || exit 2\n'
                          f'touch "{reached_gh}"\nexec sleep 60\n')
            gh.chmod(0o755)
            timeout = root / "bin/timeout"
            timeout.write_text(
                '#!/bin/sh\n[ "$1 $2" = "--kill-after=1s 5s" ] || exit 2\n'
                'shift 2\nexec /usr/bin/timeout --kill-after=0.2s 1s "$@"\n'
            )
            timeout.chmod(0o755)
            result = subprocess.run(
                ["sh", INSTALL_SCRIPT, "--install-dir", str(root / "installed"), *args],
                env=environment, text=True, capture_output=True, timeout=20,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(reached_gh.exists())
            self.assertEqual(result.stderr.count("Trying GitHub anonymously"), 1)
            self.assertFalse(list(root.glob(".basaltwater-github-git.*")))

    def test_user_install_scopes_each_request_to_its_effective_github_origin(self):
        with tempfile.TemporaryDirectory() as directory:
            _, _, environment = self._create_fixture(directory)
            original = "https://github.com/example/source.git"
            rewritten = "https://github.com/example/mirror.git"
            source = environment["BASALTWATER_REPOSITORY_URL"]
            environment.update(BASALTWATER_REPOSITORY_URL=original, BASALTWATER_TEST_NON_ROOT="1",
                               GH_TOKEN="fictional-bootstrap-token")
            root = Path(directory)
            command = root / "command-bin/git"
            driver = command.with_name("git-fixture")
            command.rename(driver)
            calls = root / "network-attempts"
            command.write_text(textwrap.dedent(f"""\
                #!{sys.executable}
                import base64, os, pathlib, stat, sys

                argv = sys.argv[1:]
                if "--get-url" in argv:
                    assert "GH_TOKEN" not in os.environ
                    print({rewritten!r} if "-C" in argv else {original!r})
                    sys.exit(0)
                if "clone" in argv or "fetch" in argv:
                    config = pathlib.Path(next(arg.split("=", 1)[1] for arg in argv
                                               if arg.startswith("include.path=")))
                    encoded = base64.b64encode(b"x-access-token:fictional-bootstrap-token").decode()
                    expected = {original!r} if "clone" in argv else {rewritten!r}
                    assert "GH_TOKEN" not in os.environ
                    assert all(os.environ[name] == "0" for name in
                               ("GIT_TRACE2", "GIT_TRACE2_PERF", "GIT_TRACE2_EVENT"))
                    assert encoded not in str(argv)
                    assert stat.S_IMODE(config.stat().st_mode) == 0o600
                    assert config.read_text().splitlines()[0] == '[http "' + expected + '"]'
                    assert "Authorization: Basic " + encoded in config.read_text()
                    with pathlib.Path({str(calls)!r}).open("a") as stream:
                        print(expected, file=stream)
                    argv = [{source!r} if arg == {original!r} else arg for arg in argv]
                os.execv({str(driver)!r}, [{str(driver)!r}, *argv])
                """))
            command.chmod(0o755)
            result = subprocess.run(
                ["sh", INSTALL_SCRIPT, "--install-dir", str(root / "installed")],
                env=environment, text=True, capture_output=True, timeout=20,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(calls.read_text().splitlines(), [original, rewritten])
            self.assertFalse(list(root.glob(".basaltwater-github-git.*")))

    def test_installs_and_forwards_optional_setup_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            fake_home, log_path, environment = self._create_fixture(directory)
            install_dir = os.path.join(directory, "installed")
            result = subprocess.run(
                [
                    "sh",
                    INSTALL_SCRIPT,
                    "--install-dir",
                    install_dir,
                    "--shell",
                    "bash",
                    "--setup",
                    "server_dev",
                    "10.0.0.50",
                    "agent",
                    "--dry-run",
                ],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(os.path.isfile(os.path.join(install_dir, "basaltwater.py")))
            self.assertTrue(os.path.isdir(os.path.join(install_dir, ".git")))
            with open(os.path.join(install_dir, ".basaltwater", "channel.json"), encoding="utf-8") as file_obj:
                self.assertEqual(json.load(file_obj)["channel"], "dev")
            self.assertTrue(os.access(
                os.path.join(fake_home, ".local", "bin", "basaltw"),
                os.X_OK,
            ))
            with open(log_path, encoding="utf-8") as file_obj:
                calls = [json.loads(line) for line in file_obj]
            self.assertEqual(calls[0][0], "bootstrap")
            self.assertEqual(
                calls[1],
                ["setup", "server_dev", "10.0.0.50", "agent", "--dry-run"],
            )

    def test_unsupported_python_leaves_existing_install_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            home, log_path, environment = self._create_fixture(directory)
            install_dir = Path(directory, "installed")
            self._mark_managed(str(install_dir))
            previous = install_dir / "old-version"
            previous.write_text("keep the old source", encoding="utf-8")
            python = Path(directory, "bin", "python3")
            python.write_text(
                f"#!{sys.executable}\n"
                "from __future__ import annotations\n"
                "import os\nimport sys\n"
                "if sys.argv[1:3] == ['-I', '-c']:\n"
                "    sys.version_info = (3, 10, 0)\n"
                "    exec(sys.argv[3])\n"
                "else:\n"
                "    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])\n",
                encoding="utf-8",
            )
            python.chmod(0o755)

            for options in ([], ["--plan"]):
                with self.subTest(options=options):
                    result = subprocess.run(
                        ["sh", INSTALL_SCRIPT, *options, "--install-dir", str(install_dir)],
                        env=environment, text=True, capture_output=True, timeout=20,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("Python 3.11 or newer", result.stderr)
                    self.assertEqual(previous.read_text(encoding="utf-8"), "keep the old source")
                    self.assertEqual(list(Path(directory).glob("installed.*")), [])
                    self.assertFalse(Path(log_path).exists())
                    self.assertEqual(os.listdir(home), [])

    def test_cachyos_installer_bootstraps_without_retired_migration(self):
        with tempfile.TemporaryDirectory() as directory:
            _, log_path, environment = self._create_fixture(directory)
            environment.update(BASALTWATER_TEST_NON_ROOT="1", BASALTWATER_TEST_OS_ID="cachyos")
            install_dir = os.path.join(directory, "home", ".local", "share", "basaltwater")
            result = subprocess.run(
                ["sh", INSTALL_SCRIPT, "--install-dir", install_dir],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            with open(log_path, encoding="utf-8") as file_obj:
                calls = [json.loads(line) for line in file_obj]
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], "bootstrap")

    def test_installer_refuses_retired_data_without_replacing_it(self):
        with tempfile.TemporaryDirectory() as directory:
            home, log_path, environment = self._create_fixture(directory)
            environment.update(BASALTWATER_TEST_NON_ROOT="1", BASALTWATER_TEST_OS_ID="cachyos")
            old = os.path.join(home, ".config", "infra_tools")
            os.makedirs(old)
            secret = os.path.join(old, "credentials.json")
            with open(secret, "w") as stream:
                stream.write("private")
            target = os.path.join(directory, "installed")
            result = subprocess.run(
                ["sh", INSTALL_SCRIPT, "--install-dir", target],
                env=environment, text=True, capture_output=True, timeout=20,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("intermediate version", result.stderr)
            self.assertFalse(os.path.exists(target))
            self.assertFalse(os.path.exists(log_path))
            with open(secret) as stream:
                self.assertEqual(stream.read(), "private")

    def test_cachyos_installer_preserves_existing_t3_data_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            fake_home, _log_path, environment = self._create_fixture(directory)
            environment.update(BASALTWATER_TEST_NON_ROOT="1", BASALTWATER_TEST_OS_ID="cachyos")
            install_dir = os.path.join(fake_home, ".local", "share", "basaltwater")
            t3_data = os.path.join(install_dir, "cachyos-t3", "state.json")
            os.makedirs(os.path.dirname(t3_data))
            with open(t3_data, "w", encoding="utf-8") as file_obj:
                file_obj.write("preserve me")

            result = subprocess.run(
                ["sh", INSTALL_SCRIPT, "--install-dir", install_dir],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            with open(t3_data, encoding="utf-8") as file_obj:
                self.assertEqual(file_obj.read(), "preserve me")
            rerun = subprocess.run(
                ["sh", INSTALL_SCRIPT, "--install-dir", install_dir],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )
            self.assertEqual(rerun.returncode, 0, rerun.stderr)
            with open(t3_data, encoding="utf-8") as file_obj:
                self.assertEqual(file_obj.read(), "preserve me")

    def test_cachyos_reinstall_refuses_live_web_database_then_preserves_stopped_data(self):
        with tempfile.TemporaryDirectory() as directory:
            fake_home, log_path, environment = self._create_fixture(directory)
            environment.update(BASALTWATER_TEST_NON_ROOT="1", BASALTWATER_TEST_OS_ID="cachyos")
            install_dir = Path(fake_home) / ".local/share/basaltwater"
            data = install_dir / "cachyos-t3/data"
            data.mkdir(parents=True)
            database = data / "state.sqlite"
            inode = install_dir.stat().st_ino
            with sqlite3.connect(database) as connection:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("CREATE TABLE events (id INTEGER)")
                connection.execute("INSERT INTO events VALUES (1)")
                connection.commit()
                environment["BASALTWATER_TEST_T3_STATE"] = "LoadState=loaded\nActiveState=active\nMainPID=123"
                result = subprocess.run(
                    ["sh", INSTALL_SCRIPT, "--install-dir", str(install_dir)],
                    env=environment, text=True, capture_output=True, timeout=20,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("cannot safely copy T3 web data", result.stderr)
                self.assertIn("systemctl --user stop", result.stderr)
                self.assertEqual(install_dir.stat().st_ino, inode)
                self.assertFalse(glob.glob(str(install_dir) + ".backup.*"))
                self.assertFalse(os.path.exists(log_path))
                connection.execute("INSERT INTO events VALUES (2)")
                connection.commit()
            connection.close()
            environment["BASALTWATER_TEST_T3_STATE"] = "LoadState=loaded\nActiveState=inactive\nMainPID=0"
            result = subprocess.run(
                ["sh", INSTALL_SCRIPT, "--install-dir", str(install_dir)],
                env=environment, text=True, capture_output=True, timeout=20,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            with sqlite3.connect(database) as copied:
                self.assertEqual(copied.execute("SELECT id FROM events ORDER BY id").fetchall(), [(1,), (2,)])
            copied.close()

    def test_cachyos_reinstall_requires_confirmed_stopped_web_service(self):
        with tempfile.TemporaryDirectory() as directory:
            fake_home, log_path, environment = self._create_fixture(directory)
            environment.update(BASALTWATER_TEST_NON_ROOT="1", BASALTWATER_TEST_OS_ID="cachyos")
            install_dir = Path(fake_home) / ".local/share/basaltwater"
            data = install_dir / "cachyos-t3/data"
            data.mkdir(parents=True)
            (data / "personal").write_text("keep")
            for state, status in (
                ("LoadState=loaded\nActiveState=activating\nMainPID=0", "0"),
                ("LoadState=loaded\nActiveState=deactivating\nMainPID=123", "0"),
                ("LoadState=loaded\nActiveState=inactive\nMainPID=123", "0"),
                ("LoadState=loaded\nActiveState=unknown\nMainPID=0", "0"),
                ("LoadState=loaded\nActiveState=inactive", "0"),
                ("", "1"),
            ):
                environment.update(BASALTWATER_TEST_T3_STATE=state, BASALTWATER_TEST_T3_STATUS=status)
                with self.subTest(state=state, status=status):
                    result = subprocess.run(
                        ["sh", INSTALL_SCRIPT, "--install-dir", str(install_dir)],
                        env=environment, text=True, capture_output=True, timeout=20,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("cannot safely copy T3 web data", result.stderr)
                    self.assertEqual((data / "personal").read_text(), "keep")
                    self.assertFalse(glob.glob(str(install_dir) + ".backup.*"))
                    self.assertFalse(os.path.exists(log_path))

    def test_cachyos_installer_rejects_other_unmanaged_data_beside_t3(self):
        with tempfile.TemporaryDirectory() as directory:
            fake_home, _log_path, environment = self._create_fixture(directory)
            environment.update(BASALTWATER_TEST_NON_ROOT="1", BASALTWATER_TEST_OS_ID="cachyos")
            install_dir = os.path.join(fake_home, ".local", "share", "basaltwater")
            os.makedirs(os.path.join(install_dir, "cachyos-t3"))
            other_data = os.path.join(install_dir, "other.txt")
            with open(other_data, "w", encoding="utf-8") as file_obj:
                file_obj.write("keep me")

            result = subprocess.run(
                ["sh", INSTALL_SCRIPT, "--install-dir", install_dir],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("refusing install directory", result.stderr)
            with open(other_data, encoding="utf-8") as file_obj:
                self.assertEqual(file_obj.read(), "keep me")


    def test_empty_new_installer_settings_do_not_fall_back(self):
        for name in ("CHANNEL", "REPOSITORY_URL"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                _, _, environment = self._create_fixture(directory)
                environment[f"BASALTWATER_{name}"] = ""
                environment.setdefault(f"BASALTWATER_{name}", "dev")
                install_dir = os.path.join(directory, "installed")
                result = subprocess.run(
                    ["sh", INSTALL_SCRIPT, "--install-dir", install_dir],
                    env=environment, text=True, capture_output=True, timeout=20,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(os.path.exists(install_dir))

    def test_retired_ref_inputs_fail_before_installing_or_selecting_a_default(self):
        for arguments, overrides, expected in (
            (["--ref", "example"], {}, "--ref was removed"),
            (["--ref=example"], {}, "--ref was removed"),
            ([], {"BASALTWATER_REF": ""}, "BASALTWATER_REF was removed"),
            ([], {"BASALTWATER_REF": "example", "BASALTWATER_CHANNEL": "stable"}, "BASALTWATER_REF was removed"),
            (["--channel", "dev"], {"BASALTWATER_REF": "example"}, "BASALTWATER_REF was removed"),
        ):
            with self.subTest(arguments=arguments, overrides=overrides), tempfile.TemporaryDirectory() as directory:
                home, log, environment = self._create_fixture(directory)
                install_dir = os.path.join(directory, "installed")
                result = subprocess.run(
                    ["sh", INSTALL_SCRIPT, "--install-dir", install_dir, *arguments],
                    env=environment | overrides, text=True, capture_output=True, timeout=10,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)
                self.assertIn("--channel", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertFalse(os.path.exists(install_dir))
                self.assertFalse(os.path.exists(log))
                self.assertEqual(os.listdir(home), [])

    def test_root_install_uses_target_home_for_launcher(self):
        with tempfile.TemporaryDirectory() as directory:
            fake_home, _log_path, environment = self._create_fixture(directory)
            pin = self._system_checkout(environment)
            install_dir = os.path.join(directory, "new-parent", "installed")
            result = subprocess.run(
                ["sh", INSTALL_SCRIPT, "--install-dir", install_dir, "--channel", "stable", *pin],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
                umask=0o002,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(os.access(
                os.path.join(fake_home, ".local", "bin", "basaltw"),
                os.X_OK,
            ))
            self.assertEqual(Path(install_dir).stat().st_uid, os.geteuid())
            self.assertEqual(Path(install_dir).stat().st_mode & 0o022, 0)
            self.assertEqual(Path(install_dir).parent.stat().st_mode & 0o777, 0o755)
            self.assertTrue(Path(install_dir, ".basaltwater/system-install").is_file())
            channel = json.loads(Path(install_dir, ".basaltwater/channel.json").read_text())
            self.assertEqual((channel["channel"], channel["commit"]), ("stable", pin[-1]))

    def test_system_source_rejects_unapproved_origin_and_mismatched_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            _home, log, environment = self._create_fixture(directory)
            environment["BASALTWATER_TEST_ROOT"] = "1"
            install_dir = Path(directory, "installed")
            command = ["sh", INSTALL_SCRIPT, "--install-dir", str(install_dir)]
            refused = subprocess.run(command, env=environment, text=True, capture_output=True, timeout=20)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("system installations require", refused.stderr)
            environment.pop("BASALTWATER_REPOSITORY_URL")
            refused = subprocess.run(command, env=environment, text=True, capture_output=True, timeout=20)
            self.assertIn("requires --source-commit or a full commit channel", refused.stderr)
            refused = subprocess.run(
                [*command, "--source-commit", "0" * 40],
                env=environment, text=True, capture_output=True, timeout=20,
            )
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("does not match expected", refused.stderr)
            self.assertFalse(install_dir.exists())
            self.assertFalse(Path(log).exists())

    def test_writable_checkout_cannot_be_restored_after_bootstrap_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            _home, _log, environment = self._create_fixture(directory)
            environment["BASALTWATER_TEST_BOOTSTRAP_FAIL"] = "1"
            pin = self._system_checkout(environment)
            install_dir = Path(directory, "installed")
            self._mark_managed(str(install_dir))
            (install_dir / ".git").mkdir()
            (install_dir / "basaltwater.py").write_text("previous source")
            install_dir.chmod(0o775)
            command = ["sh", INSTALL_SCRIPT, "--install-dir", str(install_dir)]
            refused = subprocess.run(command, env=environment, text=True, capture_output=True, timeout=20)
            self.assertIn("select --channel explicitly", refused.stderr)
            failed = subprocess.run(
                [*command, "--channel", "dev", *pin], env=environment, text=True,
                capture_output=True, timeout=20,
            )
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("Writable legacy source quarantined", failed.stderr)
            quarantine, = Path(directory).glob(".basaltwater-quarantine.*")
            self.assertEqual(quarantine.stat().st_mode & 0o777, 0o700)
            self.assertEqual((quarantine / "source/basaltwater.py").read_text(), "previous source")
            self.assertNotEqual((install_dir / "basaltwater.py").read_text(), "previous source")
            self.assertEqual(install_dir.stat().st_mode & 0o022, 0)

    def test_unsupported_host_prompts_and_skips_system_package_installation(self):
        with tempfile.TemporaryDirectory() as directory:
            fake_home, log_path, environment = self._create_fixture(directory)
            pin = self._system_checkout(environment)
            environment["BASALTWATER_TEST_OS_ID"] = "fedora"
            install_dir = os.path.join(directory, "installed")
            result = subprocess.run(
                [
                    "sh",
                    INSTALL_SCRIPT,
                    "--install-dir",
                    install_dir,
                    *pin,
                ],
                check=False,
                capture_output=True,
                text=True,
                input="y\n",
                env=environment,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Continue installing the remote-management tools anyway? [y/N]", result.stdout)
            with open(log_path, encoding="utf-8") as file_obj:
                calls = [json.loads(line) for line in file_obj]
            self.assertIn("--skip-system-packages", calls[0])

    def test_unsupported_host_fails_when_controller_commands_are_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            _fake_home, _log_path, environment = self._create_fixture(directory)
            environment["BASALTWATER_TEST_ROOT"] = "1"
            environment.pop("BASALTWATER_REPOSITORY_URL")
            environment["BASALTWATER_TEST_OS_ID"] = "fedora"
            minimal_bin = os.path.join(directory, "minimal-bin")
            os.makedirs(minimal_bin)
            for command_name in ("sh", "head", "awk", "basename"):
                os.symlink(shutil.which(command_name), os.path.join(minimal_bin, command_name))
            environment["PATH"] = os.pathsep.join((environment["PATH"].split(os.pathsep)[0], minimal_bin))

            result = subprocess.run(
                ["sh", INSTALL_SCRIPT, "--install-dir", os.path.join(directory, "installed")],
                check=False,
                capture_output=True,
                text=True,
                input="y\n",
                env=environment,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("missing required controller commands", result.stderr)
            self.assertIn("python3", result.stderr)
            self.assertIn("rsync", result.stderr)

    def test_cachyos_rechecks_commands_after_pacman_reports_prerequisites_installed(self):
        with tempfile.TemporaryDirectory() as directory:
            _, _, environment = self._create_fixture(directory)
            environment.update(BASALTWATER_TEST_NON_ROOT="1", BASALTWATER_TEST_OS_ID="cachyos")
            root = Path(directory)
            minimal_bin = root / "minimal-bin"
            minimal_bin.mkdir()
            for name in ("sh", "head", "awk", "basename", "python3", "git"):
                (minimal_bin / name).symlink_to(shutil.which(name))
            for name, body in (("ssh", "exit 0"), ("rsync", "exit 0"),
                               ("pacman", '[ "$1" = -Q ]')):
                command = minimal_bin / name
                command.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
                command.chmod(0o755)
            environment["PATH"] = os.pathsep.join((str(root / "bin"), str(minimal_bin)))
            result = subprocess.run(
                ["sh", INSTALL_SCRIPT, "--install-dir", str(root / "installed")],
                env=environment, capture_output=True, text=True, timeout=20,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("still missing after checking installed packages: curl", result.stderr)
            self.assertNotIn("Cloning Basaltwater", result.stdout)

    def test_missing_curl_is_installed_even_when_wget_is_available(self):
        for has_wget in (False, True):
            with self.subTest(has_wget=has_wget), tempfile.TemporaryDirectory() as directory:
                _, _, environment = self._create_fixture(directory)
                environment.update(BASALTWATER_TEST_NON_ROOT="1", BASALTWATER_TEST_OS_ID="ubuntu")
                minimal_bin = Path(directory, "minimal-bin")
                minimal_bin.mkdir()
                for name in ("sh", "head", "awk", "basename", "python3", "git", "env"):
                    (minimal_bin / name).symlink_to(shutil.which(name))
                for name in ("ssh", "rsync", "sleep", *(["wget"] if has_wget else [])):
                    command = minimal_bin / name
                    command.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                    command.chmod(0o755)
                apt_log = Path(directory, "apt.log")
                apt = minimal_bin / "apt-get"
                apt.write_text(
                    '#!/bin/sh\nprintf "%s\\n" "$*" >> "$TEST_APT_LOG"\n'
                    'case " $* " in *" install "*) exit 79 ;; esac\n',
                    encoding="utf-8",
                )
                apt.chmod(0o755)
                environment["TEST_APT_LOG"] = str(apt_log)
                environment["PATH"] = os.pathsep.join((str(Path(directory, "bin")), str(minimal_bin)))
                result = subprocess.run(
                    ["sh", INSTALL_SCRIPT, "--install-dir", str(Path(directory, "installed"))],
                    env=environment, capture_output=True, text=True, timeout=20,
                )
                self.assertEqual(result.returncode, 79, result.stderr)
                calls = apt_log.read_text().splitlines()
                self.assertEqual(len(calls), 2)
                self.assertIn("curl", calls[1].split())

    def test_system_debian_prerequisite_install_batches_bootstrap_packages(self):
        with tempfile.TemporaryDirectory() as directory:
            _, _, environment = self._create_fixture(directory)
            pin = self._system_checkout(environment)
            environment.update(BASALTWATER_TEST_OS_ID="ubuntu")
            minimal_bin = Path(directory, "minimal-bin")
            minimal_bin.mkdir()
            for name in ("sh", "head", "awk", "basename", "python3", "git", "env", "tr"):
                (minimal_bin / name).symlink_to(shutil.which(name))
            for name in ("ssh", "rsync", "sleep"):
                command = minimal_bin / name
                command.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                command.chmod(0o755)
            apt_log = Path(directory, "apt.log")
            apt = minimal_bin / "apt-get"
            apt.write_text(
                '#!/bin/sh\nprintf "%s\\n" "$*" >> "$TEST_APT_LOG"\n'
                'case " $* " in *" install "*) exit 79 ;; esac\n',
                encoding="utf-8",
            )
            apt.chmod(0o755)
            environment["TEST_APT_LOG"] = str(apt_log)
            environment["PATH"] = os.pathsep.join((str(Path(directory, "bin")), str(minimal_bin)))
            result = subprocess.run(
                [
                    "sh", INSTALL_SCRIPT,
                    "--install-dir", str(Path(directory, "installed")),
                    "--shell", "bash",
                    "--qemu-guest-agent",
                    *pin,
                ],
                env=environment, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(result.returncode, 79, result.stderr)
            calls = apt_log.read_text().splitlines()
            self.assertEqual(len(calls), 2)
            installed_pkgs = calls[1].split()
            for pkg in ("curl", "python3-venv", "tar", "bash-completion", "qemu-guest-agent"):
                self.assertIn(pkg, installed_pkgs)

    def test_cachyos_missing_prerequisites_batch_into_one_pacman_install(self):
        with tempfile.TemporaryDirectory() as directory:
            _, _, environment = self._create_fixture(directory)
            environment.update(BASALTWATER_TEST_NON_ROOT="1", BASALTWATER_TEST_OS_ID="cachyos")
            root = Path(directory)
            minimal_bin = root / "minimal-bin"
            minimal_bin.mkdir()
            for name in ("sh", "head", "awk", "basename", "python3", "git"):
                (minimal_bin / name).symlink_to(shutil.which(name))
            for name in ("ssh", "rsync"):
                command = minimal_bin / name
                command.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                command.chmod(0o755)
            pacman_log = root / "pacman.log"
            pacman = minimal_bin / "pacman"
            pacman.write_text(
                '#!/bin/sh\n'
                'if [ "$1" = -Q ]; then\n'
                '    case "$3" in curl|tar) exit 1 ;; *) exit 0 ;; esac\n'
                'fi\n'
                'printf "%s\\n" "$*" >> "$TEST_PACMAN_LOG"\n'
                'exit 77\n',
                encoding="utf-8",
            )
            pacman.chmod(0o755)
            environment["TEST_PACMAN_LOG"] = str(pacman_log)
            environment["PATH"] = os.pathsep.join((str(root / "bin"), str(minimal_bin)))
            result = subprocess.run(
                ["sh", INSTALL_SCRIPT, "--install-dir", str(root / "installed")],
                env=environment, capture_output=True, text=True, timeout=20,
            )
            self.assertNotEqual(result.returncode, 0)
            calls = pacman_log.read_text().splitlines()
            self.assertEqual(calls, ["-S --needed --noconfirm -- curl tar"])

    def test_cachyos_local_setup_keeps_the_human_user_without_elevation(self):
        with tempfile.TemporaryDirectory() as directory:
            _home, log_path, environment = self._create_fixture(directory)
            environment.update(BASALTWATER_TEST_NON_ROOT="1", BASALTWATER_TEST_OS_ID="cachyos")
            environment.pop("SSH_CONNECTION", None)
            environment.pop("SSH_TTY", None)
            sudo_log = os.path.join(directory, "sudo.log")
            environment["BASALTWATER_TEST_SUDO_LOG"] = sudo_log
            result = subprocess.run(
                ["sh", INSTALL_SCRIPT, "--install-dir", os.path.join(directory, "installed"),
                 "--local-setup", "agent_cachyos", "--node"],
                env=environment, text=True, capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("Continue installing", result.stdout)
            self.assertFalse(os.path.exists(sudo_log))
            with open(log_path) as handle:
                calls = [json.loads(line) for line in handle]
            self.assertEqual(calls[0][0], "bootstrap")
            self.assertEqual(calls[1], ["setup", "agent_cachyos", "localhost", "testuser", "--node"])

    def test_cachyos_rejects_other_local_profiles_before_installation(self):
        with tempfile.TemporaryDirectory() as directory:
            _home, log_path, environment = self._create_fixture(directory)
            environment.update(BASALTWATER_TEST_NON_ROOT="1", BASALTWATER_TEST_OS_ID="cachyos")
            environment.pop("SSH_CONNECTION", None)
            environment.pop("SSH_TTY", None)
            result = subprocess.run(
                ["sh", INSTALL_SCRIPT, "--install-dir", os.path.join(directory, "installed"),
                 "--local-setup", "agent_workstation"],
                env=environment, text=True, capture_output=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("only agent_cachyos", result.stderr)
            self.assertFalse(os.path.exists(log_path))

    def test_qemu_guest_agent_flag_is_forwarded_to_bootstrap(self):
        with tempfile.TemporaryDirectory() as directory:
            _fake_home, log_path, environment = self._create_fixture(directory)
            pin = self._system_checkout(environment)
            install_dir = os.path.join(directory, "installed")
            result = subprocess.run(
                [
                    "sh",
                    INSTALL_SCRIPT,
                    "--install-dir",
                    install_dir,
                    *pin,
                    "--qemu-guest-agent",
                ],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            with open(log_path, encoding="utf-8") as file_obj:
                calls = [json.loads(line) for line in file_obj]
            self.assertEqual(calls[0][-1], "--qemu-guest-agent")

    def test_local_dry_run_stays_unprivileged_and_defaults_to_install_user(self):
        with tempfile.TemporaryDirectory() as directory:
            fake_home, log_path, environment = self._create_fixture(directory)
            environment["BASALTWATER_TEST_NON_ROOT"] = "1"
            sudo_log_path = os.path.join(directory, "sudo.log")
            environment["BASALTWATER_TEST_SUDO_LOG"] = sudo_log_path
            install_dir = os.path.join(directory, "installed")
            result = subprocess.run(
                [
                    "sh",
                    INSTALL_SCRIPT,
                    "--install-dir",
                    install_dir,
                    "--shell",
                    "bash",
                    "--setup",
                    "server_lite",
                    "localhost",
                    "--machine",
                    "hardware",
                    "--agent-tool", "gh",
                    "--agent-tool", "codex",
                    "--agent-tool", "claude",
                    "--agent-tool", "opencode",
                    "--dry-run",
                ],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(os.path.isfile(os.path.join(install_dir, "basaltwater.py")))
            self.assertTrue(os.path.isdir(os.path.join(install_dir, ".git")))
            self.assertTrue(os.access(
                os.path.join(fake_home, ".local", "bin", "basaltw"),
                os.X_OK,
            ))
            with open(log_path, encoding="utf-8") as file_obj:
                calls = [json.loads(line) for line in file_obj]
            self.assertEqual(
                calls[1],
                [
                    "setup",
                    "server_lite",
                    "localhost",
                    "testuser",
                    "--machine",
                    "hardware",
                    "--agent-tool", "gh",
                    "--agent-tool", "codex",
                    "--agent-tool", "claude",
                    "--agent-tool", "opencode",
                    "--dry-run",
                ],
            )
            self.assertFalse(os.path.exists(sudo_log_path))

    def test_local_setup_option_supplies_localhost_and_user(self):
        with tempfile.TemporaryDirectory() as directory:
            _fake_home, log_path, environment = self._create_fixture(directory)
            environment["BASALTWATER_TEST_NON_ROOT"] = "1"
            install_dir = os.path.join(directory, "installed")
            result = subprocess.run(
                [
                    "sh",
                    INSTALL_SCRIPT,
                    "--install-dir",
                    install_dir,
                    "--local-setup",
                    "control_plane",
                    "--agent-tool", "gh",
                    "--agent-tool", "codex",
                    "--agent-tool", "claude",
                    "--agent-tool", "opencode",
                    "--dry-run",
                ],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            with open(log_path, encoding="utf-8") as file_obj:
                calls = [json.loads(line) for line in file_obj]
            self.assertEqual(
                calls[1],
                [
                    "setup",
                    "control_plane",
                    "localhost",
                    "testuser",
                    "--agent-tool", "gh",
                    "--agent-tool", "codex",
                    "--agent-tool", "claude",
                    "--agent-tool", "opencode",
                    "--dry-run",
                ],
            )

    def test_local_desktop_setup_forwards_control_plane_and_desktop_options(self):
        with tempfile.TemporaryDirectory() as directory:
            _fake_home, log_path, environment = self._create_fixture(directory)
            environment["BASALTWATER_TEST_NON_ROOT"] = "1"
            install_dir = os.path.join(directory, "installed")
            result = subprocess.run(
                [
                    "sh",
                    INSTALL_SCRIPT,
                    "--install-dir",
                    install_dir,
                    "--local-setup",
                    "workstation_dev",
                    "--control-plane",
                    "--agent-tool", "gh",
                    "--agent-tool", "codex",
                    "--agent-tool", "claude",
                    "--agent-tool", "opencode",
                    "--desktop",
                    "xfce",
                    "--rdp",
                    "--rdp-existing-password",
                    "--dry-run",
                ],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            with open(log_path, encoding="utf-8") as file_obj:
                calls = [json.loads(line) for line in file_obj]
            self.assertEqual(
                calls[1],
                [
                    "setup",
                    "workstation_dev",
                    "localhost",
                    "testuser",
                    "--control-plane",
                    "--agent-tool", "gh",
                    "--agent-tool", "codex",
                    "--agent-tool", "claude",
                    "--agent-tool", "opencode",
                    "--desktop",
                    "xfce",
                    "--rdp",
                    "--rdp-existing-password",
                    "--dry-run",
                ],
            )

    def test_update_keeps_previous_source_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            _home, _log_path, environment = self._create_fixture(directory)
            install_dir = os.path.join(directory, "installed")
            os.makedirs(install_dir)
            self._mark_managed(install_dir)
            with open(os.path.join(install_dir, "old-version"), "w", encoding="utf-8") as file_obj:
                file_obj.write("old")
            old_state = os.path.join(install_dir, "state")
            os.makedirs(old_state)
            with open(os.path.join(old_state, "setup.json"), "w", encoding="utf-8") as file_obj:
                file_obj.write("{}")
            for data_name in ("deployments", "worktrees"):
                data_dir = os.path.join(install_dir, data_name)
                os.makedirs(data_dir)
                with open(os.path.join(data_dir, "saved.txt"), "w", encoding="utf-8") as file_obj:
                    file_obj.write(data_name)

            result = subprocess.run(
                ["sh", INSTALL_SCRIPT, "--install-dir", install_dir],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            backups = glob.glob(f"{install_dir}.backup.*")
            self.assertEqual(len(backups), 1)
            self.assertTrue(os.path.isfile(os.path.join(backups[0], "old-version")))
            self.assertTrue(os.path.isfile(
                os.path.join(install_dir, "state", "setup.json")
            ))
            for data_name in ("deployments", "worktrees"):
                with open(os.path.join(install_dir, data_name, "saved.txt"), encoding="utf-8") as file_obj:
                    self.assertEqual(file_obj.read(), data_name)

            self.assertTrue(os.path.isdir(os.path.join(install_dir, ".git")))
            self.assertEqual(os.stat(backups[0]).st_mode & 0o777, 0o700)

            rerun = subprocess.run(
                ["sh", INSTALL_SCRIPT, "--install-dir", install_dir],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )
            self.assertEqual(rerun.returncode, 0, rerun.stderr)
            for data_name in ("deployments", "worktrees"):
                with open(os.path.join(install_dir, data_name, "saved.txt"), encoding="utf-8") as file_obj:
                    self.assertEqual(file_obj.read(), data_name)

            with open(os.path.join(install_dir, "basaltwater.py"), "a", encoding="utf-8") as file_obj:
                file_obj.write("# local source change\n")
            changed_source = subprocess.run(
                ["sh", INSTALL_SCRIPT, "--install-dir", install_dir],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )
            self.assertNotEqual(changed_source.returncode, 0)
            self.assertIn("local changes", changed_source.stderr)

    def test_cachyos_reinstall_updates_policy_and_preserves_private_state(self):
        with tempfile.TemporaryDirectory() as directory:
            _home, log_path, environment = self._create_fixture(directory)
            environment.update(BASALTWATER_TEST_NON_ROOT="1", BASALTWATER_TEST_OS_ID="cachyos")
            target = Path(directory, "installed")
            command = ["sh", INSTALL_SCRIPT, "--install-dir", str(target)]
            first = subprocess.run(command + ["--channel", "branch-main"],
                                   env=environment, text=True, capture_output=True, timeout=20)
            self.assertEqual(first.returncode, 0, first.stderr)
            state = target / ".basaltwater"
            (state / "nested").mkdir(mode=0o700)
            for name in (".session", "nested/private.json"):
                (state / name).write_text("retained private fixture", encoding="utf-8")
                (state / name).chmod(0o600)
            policy = Path(environment["BASALTWATER_REPOSITORY_URL"], ".basaltwater/cleanup.json")
            updated = '{"version": 1, "rules": [], "instructions": "updated fixture"}\n'
            policy.write_text(updated, encoding="utf-8")
            subprocess.run([
                "git", "-C", environment["BASALTWATER_REPOSITORY_URL"],
                "-c", "user.name=basaltwater tests", "-c", "user.email=tests@example.invalid",
                "commit", "-am", "Update fixture cleanup policy",
            ], check=True, capture_output=True, text=True)

            result = subprocess.run(command + ["--local-setup", "agent_cachyos", "--codex", "--audio-tools"],
                                    env=environment, text=True, capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((state / "cleanup.json").read_text(encoding="utf-8"), updated)
            self.assertFalse((state / ".basaltwater").exists())
            for name in (".session", "nested/private.json"):
                self.assertEqual((state / name).read_text(encoding="utf-8"), "retained private fixture")
                self.assertEqual((state / name).stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads((state / "channel.json").read_text())["channel"], "branch-main")
            self.assertEqual((state / "managed-install").read_text(), "basaltwater-v1\n")
            clean = subprocess.run(["git", "-C", str(target), "status", "--porcelain"],
                                   check=True, capture_output=True, text=True)
            self.assertEqual(clean.stdout, "")
            calls = [json.loads(line) for line in Path(log_path).read_text().splitlines()]
            self.assertEqual(calls[-1], ["setup", "agent_cachyos", "localhost", "testuser", "--codex", "--audio-tools"])
            backup = Path(glob.glob(str(target) + ".backup.*")[0])
            self.assertNotEqual((backup / ".basaltwater/cleanup.json").read_text(), updated)

    def test_reinstall_refuses_local_cleanup_policy_changes(self):
        for change in ("unstaged", "staged", "deleted"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                _home, log_path, environment = self._create_fixture(directory)
                target = Path(directory, "installed")
                command = ["sh", INSTALL_SCRIPT, "--install-dir", str(target)]
                subprocess.run(command, env=environment, check=True, capture_output=True, timeout=20)
                policy = target / ".basaltwater/cleanup.json"
                if change == "deleted":
                    policy.unlink()
                else:
                    policy.write_text("local policy change", encoding="utf-8")
                if change == "staged":
                    subprocess.run(["git", "-C", str(target), "add", ".basaltwater/cleanup.json"],
                                   check=True, capture_output=True)
                Path(log_path).unlink()
                result = subprocess.run(command, env=environment, text=True, capture_output=True, timeout=20)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("local changes", result.stderr)
                self.assertFalse(Path(log_path).exists())
                self.assertEqual(glob.glob(str(target) + ".backup.*"), [])
                self.assertEqual(policy.exists(), change != "deleted")
                if policy.exists():
                    self.assertEqual(policy.read_text(), "local policy change")

    def test_reinstall_still_refuses_tracked_private_channel_state(self):
        with tempfile.TemporaryDirectory() as directory:
            _home, log_path, environment = self._create_fixture(directory)
            target = Path(directory, "installed")
            command = ["sh", INSTALL_SCRIPT, "--install-dir", str(target)]
            subprocess.run(command, env=environment, check=True, capture_output=True, timeout=20)
            subprocess.run(["git", "-C", str(target), "add", "-f", ".basaltwater/channel.json"],
                           check=True, capture_output=True)
            Path(log_path).unlink()
            result = subprocess.run(command, env=environment, text=True, capture_output=True, timeout=20)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("managed data path is tracked", result.stderr)
            self.assertFalse(Path(log_path).exists())
            self.assertEqual(glob.glob(str(target) + ".backup.*"), [])

    def test_stable_skips_preview_and_exact_channel_can_install_it(self):
        with tempfile.TemporaryDirectory() as directory:
            _home, _log_path, environment = self._create_fixture(directory)
            install_dir = os.path.join(directory, "installed")
            preview_tag = "v1.1.0-rc.1"
            git = ["git", "-C", environment["BASALTWATER_REPOSITORY_URL"]]
            subprocess.run([
                *git, "-c", "user.name=basaltwater tests", "-c", "user.email=tests@example.invalid",
                "commit", "--allow-empty", "-m", "Preview fixture",
            ], check=True, capture_output=True, text=True)
            subprocess.run([*git, "tag", preview_tag], check=True, capture_output=True, text=True)

            command = ["sh", INSTALL_SCRIPT, "--install-dir", install_dir, "--channel"]
            channel_state = Path(install_dir, ".basaltwater", "channel.json")
            for channel, tag in (("stable", "v1.0.0"), (preview_tag, preview_tag)):
                with self.subTest(channel=channel):
                    result = subprocess.run([*command, channel], env=environment, capture_output=True,
                                            text=True, timeout=20)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    info = json.loads(channel_state.read_text(encoding="utf-8"))
                    self.assertEqual(info["channel"], channel)
                    checked_out = subprocess.check_output([
                        "git", "-C", install_dir, "describe", "--tags", "--exact-match",
                    ], text=True, timeout=20).strip()
                    self.assertEqual(checked_out, tag)

    def test_bootstrap_failure_restores_previous_source(self):
        with tempfile.TemporaryDirectory() as directory:
            _home, _log_path, environment = self._create_fixture(directory)
            environment["BASALTWATER_TEST_BOOTSTRAP_FAIL"] = "1"
            install_dir = os.path.join(directory, "installed")
            os.makedirs(install_dir)
            self._mark_managed(install_dir)
            old_marker = os.path.join(install_dir, "old-version")
            with open(old_marker, "w", encoding="utf-8") as file_obj:
                file_obj.write("old")

            result = subprocess.run(
                ["sh", INSTALL_SCRIPT, "--install-dir", install_dir],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(os.path.isfile(old_marker))
            self.assertIn("previous install restored", result.stderr)

    def test_shell_syntax_and_help(self):
        syntax = subprocess.run(
            ["sh", "-n", INSTALL_SCRIPT],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(syntax.returncode, 0, syntax.stderr)
        help_result = subprocess.run(
            ["sh", INSTALL_SCRIPT, "--help"],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(help_result.returncode, 0)
        self.assertIn("--setup", help_result.stdout)
        self.assertIn("--qemu-guest-agent", help_result.stdout)
        self.assertNotIn("--ref", help_result.stdout)
        self.assertIn('installer=$(mktemp)', help_result.stdout)
        self.assertIn('cleanup() { rm -f -- "$installer"; }', help_result.stdout)
        self.assertIn("trap cleanup EXIT", help_result.stdout)
        self.assertNotIn("| sh", help_result.stdout)
        self.assertNotIn("sudo sh -s", help_result.stdout)
        self.assertNotIn("wget -qO-", help_result.stdout)

    def test_plan_does_not_download_bootstrap_or_create_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            home, log, environment = self._create_fixture(directory)
            target = os.path.join(directory, "installed")
            result = subprocess.run([
                "sh", INSTALL_SCRIPT, "--plan", "--install-dir", target,
                "--local-setup", "control_plane",
            ], env=environment, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("No packages, source, launcher, or setup changed", result.stdout)
            self.assertFalse(os.path.exists(target))
            self.assertFalse(os.path.exists(log))
            self.assertEqual(os.listdir(home), [])

    def test_cachyos_local_setup_plan_allows_ssh_session(self):
        for ssh_environment in ({}, {"SSH_CONNECTION": "192.0.2.10 54321 192.0.2.20 22"},
                                {"SSH_TTY": "/dev/pts/0"}):
            with self.subTest(ssh_environment=ssh_environment), tempfile.TemporaryDirectory() as directory:
                _home, _log, environment = self._create_fixture(directory)
                environment.update(
                    BASALTWATER_TEST_NON_ROOT="1",
                    BASALTWATER_TEST_OS_ID="cachyos",
                    BASALTWATER_TEST_SUDO_LOG=os.path.join(directory, "sudo.log"),
                    **ssh_environment,
                )
                result = subprocess.run(
                    ["sh", INSTALL_SCRIPT, "--plan", "--install-dir",
                     os.path.join(directory, "installed"), "--local-setup", "agent_cachyos"],
                    env=environment, capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Would run setup with arguments:", result.stdout)
                self.assertIn("agent_cachyos", result.stdout)
                self.assertFalse(os.path.exists(os.path.join(directory, "sudo.log")))

    def test_remote_cachyos_setup_plan_is_allowed_from_supported_controller(self):
        with tempfile.TemporaryDirectory() as directory:
            _home, _log, environment = self._create_fixture(directory)
            environment.update(BASALTWATER_TEST_NON_ROOT="1", BASALTWATER_TEST_OS_ID="debian")
            result = subprocess.run(
                ["sh", INSTALL_SCRIPT, "--plan", "--install-dir",
                 os.path.join(directory, "installed"), "--setup", "agent_cachyos",
                 "cachyos.example", "testuser"],
                env=environment, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Installer plan for testuser (debian)", result.stdout)
            self.assertIn("    agent_cachyos\n    cachyos.example\n    testuser", result.stdout)

    def _documented_installer_examples(self):
        for filename in ("README.md", "docs/getting-started/installation-paths.md", CACHYOS_INSTALL_DOC):
            document = Path(PROJECT_ROOT, filename).read_text()
            for index, example in enumerate(re.findall(r"```(?:sh|bash|fish)\n(.*?)```", document, re.S)):
                if "installer=$(mktemp)" not in example:
                    continue
                yield f"{filename}:{index}", example
        help_result = subprocess.run(["sh", INSTALL_SCRIPT, "--help"], text=True,
                                     capture_output=True, check=True, timeout=10)
        yield "install.sh --help", help_result.stdout.split("(copy the whole block):\n", 1)[1]

    def test_documented_installer_blocks_have_valid_shell_syntax(self):
        for label, example in self._documented_installer_examples():
            with self.subTest(example=label):
                result = subprocess.run(["sh", "-n"], input=example, text=True,
                                        capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("fish"), "fish required for CachyOS shell checks")
    def test_cachyos_setup_docs_and_skills_have_valid_fish_syntax(self):
        root = Path(PROJECT_ROOT)
        documents = [
            root / CACHYOS_INSTALL_DOC,
            root / "docs/workstations/cachyos-install-options.md",
            root / "docs/workstations/cachyos-install-ssh.md",
            root / "docs/workstations/cachyos-t3-code.md",
            root / "docs/workstations/cachyos-profile-reference.md",
        ]
        documents.extend(sorted((root / "common/agent_skills").glob("basaltwater-cachyos-*/**/*.md")))
        for document in documents:
            for language, example in re.findall(r"```(sh|bash|fish)\n(.*?)```", document.read_text(), re.S):
                with self.subTest(document=document.relative_to(root), example=example):
                    self.assertEqual(language, "fish", "CachyOS command examples should use fish")
                    result = subprocess.run(["fish", "--no-config", "--no-execute"], input=example,
                                            text=True, capture_output=True, timeout=10)
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_documented_download_cleans_up_and_preserves_failure_status(self):
        self._check_documented_downloads("sh")

    @unittest.skipUnless(shutil.which("fish"), "fish required for CachyOS shell checks")
    def test_documented_downloads_run_in_fish(self):
        self._check_documented_downloads("fish")

    @unittest.skipUnless(shutil.which("fish"), "fish required for CachyOS shell checks")
    def test_cachyos_quick_starts_install_and_select_fish_without_elevation(self):
        examples = [(label, example) for label, example in self._documented_installer_examples()
                    if label.startswith(f"{CACHYOS_INSTALL_DOC}:")]
        self.assertEqual(len(examples), 2)
        for label, example in examples:
            with self.subTest(example=label), tempfile.TemporaryDirectory() as directory:
                home, log_path, environment = self._create_fixture(directory)
                environment.update(
                    BASALTWATER_TEST_NON_ROOT="1", BASALTWATER_TEST_OS_ID="cachyos",
                    BASALTWATER_TEST_SHELL="/usr/bin/fish", HOME=home,
                    XDG_DATA_HOME=os.path.join(home, ".local", "share"),
                    XDG_CONFIG_HOME=os.path.join(home, ".config"),
                    TEST_INSTALL_SCRIPT=INSTALL_SCRIPT, TMPDIR=directory,
                    BASALTWATER_TEST_SUDO_LOG=os.path.join(directory, "sudo.log"),
                )
                environment.pop("SSH_CONNECTION", None)
                environment.pop("SSH_TTY", None)
                curl = Path(directory, "command-bin", "curl")
                curl.write_text('#!/bin/sh\nfor arg do target=$arg; done\n'
                                'cp "$TEST_INSTALL_SCRIPT" "$target"\n')
                result = subprocess.run(["fish", "--no-config", "-c", example],
                                        env=environment, text=True, capture_output=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
                calls = [json.loads(line) for line in Path(log_path).read_text().splitlines()]
                self.assertEqual(calls[0], ["bootstrap", "--shell", "fish", "--user", "testuser",
                                            "--skip-system-packages"])
                selection = ["setup", "agent_cachyos", "localhost", "testuser", "--codex"]
                if "--t3code-desktop" in example:
                    selection.append("--t3code-desktop")
                selection.extend(["--node", "--python", "--git-lfs"])
                self.assertEqual(calls[1:], [selection])
                self.assertTrue(Path(home, ".local", "bin", "basaltw").is_file())
                self.assertFalse(Path(directory, "sudo.log").exists())

    def _check_documented_downloads(self, shell):
        for label, example in self._documented_installer_examples():
            for temporary_status, download_status, installer_status in (
                (0, 0, 0), (0, 0, 7), (0, 22, 0), (73, 0, 0),
            ):
                with self.subTest(shell=shell, example=label, download_status=download_status,
                                  installer_status=installer_status, temporary_status=temporary_status), \
                        tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    # Cleanup must quote a path containing spaces and shell punctuation.
                    temporary = root / "temp ' downloads"
                    temporary.mkdir()
                    payload = root / "payload"
                    payload.write_text('#!/bin/sh\nprintf ran > "$TEST_RAN"\n'
                                       'for arg do printf "%s\\n" "$arg"; done > "$TEST_ARGS"\n'
                                       'exit "$TEST_INSTALLER_STATUS"\n')
                    curl = root / "curl"
                    curl.write_text('#!/bin/sh\nfor arg do target=$arg; done\n'
                                    'cp "$TEST_PAYLOAD" "$target"\nexit "$TEST_DOWNLOAD_STATUS"\n')
                    curl.chmod(0o755)
                    if temporary_status:
                        mktemp = root / "mktemp"
                        mktemp.write_text(f'#!/bin/sh\nexit {temporary_status}\n')
                        mktemp.chmod(0o755)
                    sudo = root / "sudo"
                    sudo.write_text('#!/bin/sh\nexec "$@"\n')
                    sudo.chmod(0o755)
                    command = [shell, "-c", example] if shell == "sh" else [shell, "--no-config", "-c", example]
                    result = subprocess.run(command, text=True, capture_output=True, env={
                        **os.environ, "PATH": str(root) + os.pathsep + os.environ["PATH"],
                        "HOME": str(root), "USER": "testuser", "XDG_CONFIG_HOME": str(root / "config"),
                        "TMPDIR": str(temporary), "TEST_PAYLOAD": str(payload),
                        "TEST_RAN": str(root / "ran"), "TEST_ARGS": str(root / "args"),
                        "TEST_DOWNLOAD_STATUS": str(download_status),
                        "TEST_INSTALLER_STATUS": str(installer_status),
                    }, timeout=10)
                    self.assertEqual(result.returncode, temporary_status or download_status or installer_status,
                                     result.stderr)
                    self.assertEqual(list(temporary.iterdir()), [])
                    ran = temporary_status == download_status == 0
                    self.assertEqual((root / "ran").exists(), ran)
                    if ran and label.startswith(f"{CACHYOS_INSTALL_DOC}:"):
                        expected = ["--local-setup", "agent_cachyos", "--codex"]
                        if "--t3code-desktop" in example:
                            expected.append("--t3code-desktop")
                        expected.extend(["--node", "--python", "--git-lfs"])
                        self.assertEqual((root / "args").read_text().splitlines(), expected)


if __name__ == "__main__":
    unittest.main()
