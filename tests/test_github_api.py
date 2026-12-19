"""Offline coverage for GitHub authentication and its transport boundaries."""

from __future__ import annotations

from contextlib import redirect_stderr
import io
import os
from pathlib import Path
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request

from lib import github_api as api
from lib.release_management import GitHubRateLimit


REST = "https://api.github.com/repos/example/project/releases"
GIT = "https://github.com/example/project.git"
TOKEN = "fictional-test-token"
CREDENTIAL = api.GitHubCredential("GH_TOKEN", TOKEN)


class GitHubApiTests(unittest.TestCase):
    def setUp(self):
        api._resolve_github_credential.cache_clear()
        api._warned.clear()
        self.addCleanup(api._resolve_github_credential.cache_clear)
        self.addCleanup(api._warned.clear)

    def test_environment_precedence_and_process_cache(self):
        with (patch.dict(os.environ, {"GH_TOKEN": TOKEN, "GITHUB_TOKEN": "fallback"}, clear=True),
              patch.object(api.shutil, "which") as lookup):
            self.assertEqual(api.resolve_github_credential(), CREDENTIAL)
            del os.environ["GH_TOKEN"]
            self.assertEqual(api.resolve_github_credential(), CREDENTIAL)
            api._resolve_github_credential.cache_clear()
            self.assertEqual(api.resolve_github_credential(), api.GitHubCredential("GITHUB_TOKEN", "fallback"))
        lookup.assert_not_called()

    def test_current_gh_login_keeps_home_and_custom_config_directory(self):
        with (patch.dict(os.environ, {"GH_TOKEN": "bad token", "HOME": "/example/home",
                                      "GH_CONFIG_DIR": "/example/config", "GH_DEBUG": "api"}, clear=True),
              patch.object(api.shutil, "which", return_value="/example/bin/gh"),
              patch.object(api.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=TOKEN + "\n")) as run,
              patch.object(api, "_saved_setup_account") as setup):
            self.assertEqual(api.resolve_github_credential().source, "current user's gh login")
        setup.assert_not_called()
        self.assertEqual(run.call_args.args[0], ["/example/bin/gh", "auth", "token", "--hostname", "github.com"])
        self.assertEqual(run.call_args.kwargs["env"], {"HOME": "/example/home", "GH_CONFIG_DIR": "/example/config",
                                                       "GH_PROMPT_DISABLED": "1"})

    def test_root_reads_saved_account_login_with_privileges_dropped(self):
        with tempfile.TemporaryDirectory() as home:
            state = Path(home, "setup.json")
            state.write_text('{"username":"fixture"}')
            account = SimpleNamespace(pw_uid=1234, pw_dir=home)
            real_fstat = os.fstat

            def fstat(fd):
                info = real_fstat(fd)
                if stat.S_ISDIR(info.st_mode):
                    return SimpleNamespace(st_uid=account.pw_uid, st_mode=info.st_mode)
                return info
            with (patch.dict(os.environ, {"GH_CONFIG_DIR": "/root/private"}, clear=True),
                  patch.object(api.os, "geteuid", return_value=0),
                  patch("lib.machine_state.PERSISTENT_SETUP_CONFIG_FILE", str(state)),
                  patch("lib.privilege_policy.protected_path") as protect,
                  patch.object(api.pwd, "getpwnam", return_value=account),
                  patch.object(api.os, "fstat", side_effect=fstat),
                  patch.object(api.shutil, "which", side_effect=lambda name, **_: f"/usr/bin/{name}"),
                  patch.object(api.subprocess, "run", side_effect=[
                      SimpleNamespace(returncode=1), SimpleNamespace(returncode=0, stdout=TOKEN),
                  ]) as run):
                self.assertEqual(api.resolve_github_credential().source, "setup account's gh login")
            protect.assert_called_once_with(str(state))
            command = run.call_args.args[0]
            self.assertEqual(command[:6], ["/usr/bin/runuser", "-u", "fixture", "--", "/usr/bin/env", "-i"])
            self.assertIn(f"HOME={home}", command)
            self.assertEqual(command[-5:], ["/usr/bin/gh", "auth", "token", "--hostname", "github.com"])
            self.assertNotIn("GH_CONFIG_DIR", run.call_args.kwargs["env"])
            self.assertNotIn(TOKEN, repr(run.call_args))

    def test_root_skips_missing_root_writable_and_symlinked_homes(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory, "home")
            home.mkdir(mode=0o770)
            home.chmod(0o770)
            link = Path(directory, "link")
            link.symlink_to(home)
            with (patch.object(api.subprocess, "run") as run,
                  patch.object(api.pwd, "getpwnam", side_effect=[
                      KeyError(), SimpleNamespace(pw_uid=0, pw_dir=str(home)),
                      SimpleNamespace(pw_uid=1234, pw_dir=str(home)),
                      SimpleNamespace(pw_uid=1234, pw_dir=str(link)),
                  ])):
                for _ in range(4):
                    self.assertIsNone(api._setup_gh_token("fixture"))
                run.assert_not_called()
            for username in ("root", "invalid/path", ""):
                state = Path(directory, "setup.json")
                state.write_text(f'{{"username":"{username}"}}')
                with (patch("lib.machine_state.PERSISTENT_SETUP_CONFIG_FILE", str(state)),
                      patch("lib.privilege_policy.protected_path")):
                    self.assertIsNone(api._saved_setup_account())

    def test_non_github_and_insecure_urls_never_resolve_a_token(self):
        for url in ("http://api.github.com/repo", "https://api.github.com.example/repo",
                    "https://api.github.com@example.test/repo", "https://api.github.com:8443/repo",
                    "https://github.com/example/project/releases/download/v1/file"):
            with self.subTest(url=url), patch.object(api, "resolve_github_credential") as resolve:
                request = Request(url)
                other = Mock()
                api.open_github_request(request, timeout=2, other_open=other)
                other.assert_called_once_with(request, timeout=2)
                run = Mock()
                api.github_curl(["curl", url], run)
                run.assert_called_once_with(["curl", url])
                resolve.assert_not_called()

    def test_urllib_retries_401_and_reports_rate_limits_without_retry(self):
        def lookup(status, values):
            sent = []

            def execute(request, **_):
                sent.append(request.get_header("Authorization"))
                if len(sent) == 1:
                    raise HTTPError(REST, status, "private response", values, io.BytesIO(b"{}"))
                return object()

            with (patch.object(api, "resolve_github_credential", return_value=CREDENTIAL),
                  patch.object(api, "open_direct", side_effect=execute), redirect_stderr(io.StringIO()) as log):
                request = Request(REST)
                if status == 401:
                    api.open_github_request(request, timeout=2)
                    self.assertEqual(sent, [f"Bearer {TOKEN}", None])
                    self.assertIn("replace or unset GH_TOKEN", log.getvalue())
                else:
                    with self.assertRaises(GitHubRateLimit):
                        api.open_github_request(request, timeout=2)
                    self.assertEqual(sent, [f"Bearer {TOKEN}"])
                self.assertNotIn(TOKEN, log.getvalue())
                self.assertFalse(request.has_header("Authorization"))

        lookup(401, {})
        lookup(403, {"X-RateLimit-Remaining": "0"})
        lookup(429, {})

    def test_readiness_probes_only_resolved_tokens_and_flags_rejection(self):
        failure = HTTPError(REST, 401, TOKEN, {}, io.BytesIO())
        with (patch.object(api, "resolve_github_credential", side_effect=[None, CREDENTIAL]),
              patch.object(api, "open_direct", side_effect=failure) as open_direct):
            status, warning = api.github_credential_readiness()
            self.assertEqual(status, "missing")
            self.assertIn("GH_TOKEN, GITHUB_TOKEN", warning)
            open_direct.assert_not_called()
            status, warning = api.github_credential_readiness()
            self.assertEqual(status, "rejected")
            self.assertIn("replace or unset GH_TOKEN", warning)
            self.assertNotIn(TOKEN, warning)
            open_direct.assert_called_once()

    def test_missing_warning_once_per_run(self):
        with (patch.object(api, "resolve_github_credential", return_value=None),
              patch.object(api, "open_direct"), redirect_stderr(io.StringIO()) as log):
            api.open_github_request(Request(REST), timeout=2)
            api.open_github_request(Request(REST), timeout=2)
            self.assertEqual(log.getvalue().count("Trying GitHub anonymously"), 1)

    def test_real_git_include_preserves_global_config_and_scopes_the_header(self):
        with tempfile.TemporaryDirectory() as directory:
            global_file = Path(directory, "global")
            global_file.write_text("[user]\n name = Fictional Author\n")
            env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(global_file))
            with api.github_git_config(CREDENTIAL, directory=directory, url=GIT) as config:
                def git(*args):
                    return subprocess.run(["git", "-c", f"include.path={config}", "config", *args],
                                          cwd=directory, env=env, capture_output=True, text=True, check=False)
                self.assertEqual(git("user.name").stdout.strip(), "Fictional Author")
                self.assertEqual(stat.S_IMODE(Path(config).stat().st_mode), 0o600)
                self.assertEqual(git("--get-urlmatch", "http.extraHeader", GIT).stdout.strip(),
                                 f"Authorization: Basic {CREDENTIAL.basic()}")
                for url in ("http://github.com/example/project.git", "https://github.com.example/example/project.git",
                            "https://github.com/example/other.git"):
                    self.assertEqual(git("--get-urlmatch", "http.extraHeader", url).returncode, 1)
            self.assertFalse(Path(config).exists())

    def test_plain_git_keeps_the_callers_config_when_a_remote_uses_a_mirror(self):
        command = ["git", "fetch", "origin"]
        environment = {"GIT_CONFIG_GLOBAL": "/example/git/config", "GH_TOKEN": TOKEN}
        run = Mock(side_effect=[
            subprocess.CompletedProcess([], 0, "https://git.example.test/example/project.git\n", ""),
            subprocess.CompletedProcess(command, 0, "", ""),
        ])
        with patch.object(api, "resolve_github_credential") as resolve:
            api.run_github_git(command, GIT, run, remote="origin", env=environment)
        resolve.assert_not_called()
        probe = run.call_args_list[0]
        self.assertEqual(probe.args[0], ["git", "ls-remote", "--get-url", "--", "origin"])
        self.assertEqual(probe.kwargs["env"]["GIT_CONFIG_GLOBAL"], environment["GIT_CONFIG_GLOBAL"])
        self.assertNotIn("GH_TOKEN", probe.kwargs["env"])
        run.assert_called_with(command, env={"GIT_CONFIG_GLOBAL": environment["GIT_CONFIG_GLOBAL"]})

    def test_plain_git_disables_trace_destinations_from_the_global_config(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "gitconfig"
            logs = [root / name for name in ("trace", "perf", "event")]
            config.write_text(
                f"[trace2]\n normalTarget = {logs[0]}\n perfTarget = {logs[1]}\n eventTarget = {logs[2]}\n"
                " configParams = http.*\n",
            )
            environment = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(config))
            # Exercise Git's configuration and tracing code without a network request.
            with patch.object(api, "resolve_github_credential", return_value=CREDENTIAL):
                result = api.run_github_git(
                    ["git", "ls-remote", "--get-url", "--", GIT], GIT, subprocess.run,
                    cwd=directory, env=environment, capture_output=True, text=True,
                )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), GIT)
            self.assertFalse(any(log.exists() for log in logs))

    def test_trusted_git_only_retries_authentication_rejection(self):
        for code in (401, 403, 429):
            attempts = []

            def run(command, **_):
                config = next(word.partition("=")[2] for word in command if word.startswith("GIT_CONFIG_GLOBAL="))
                attempts.append(Path(config))
                self.assertNotIn(TOKEN, repr(command))
                self.assertNotIn(CREDENTIAL.basic(), repr(command))
                for flag in ("GIT_CONFIG_NOSYSTEM=1", "http.followRedirects=false", "http.sslVerify=true",
                             "core.hooksPath=/dev/null", "protocol.allow=never", "protocol.https.allow=always",
                             "GIT_TERMINAL_PROMPT=0", "--no-replace-objects"):
                    self.assertIn(flag, command)
                if len(attempts) == 1:
                    self.assertEqual(Path(config).read_text(), f'[http "https://github.com/"]\n\textraHeader = Authorization: Basic {CREDENTIAL.basic()}\n')
                    return subprocess.CompletedProcess(command, 128, "",
                        f"fatal: unable to access '{GIT}/': The requested URL returned error: {code}\n")
                self.assertEqual(config, os.devnull)
                self.assertFalse(attempts[0].exists())
                return subprocess.CompletedProcess(command, 0, "", "")

            with (patch.object(api, "resolve_github_credential", return_value=CREDENTIAL),
                  redirect_stderr(io.StringIO()) as log, self.subTest(code=code)):
                result = api.run_github_git(["git", "fetch", "origin"], GIT, run, trusted=True)
                self.assertEqual(result.returncode, 0 if code == 401 else 128)
                self.assertEqual(len(attempts), 2 if code == 401 else 1)
                self.assertFalse(attempts[0].exists())
                self.assertNotIn(TOKEN, log.getvalue())
