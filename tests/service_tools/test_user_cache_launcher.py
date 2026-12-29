"""Privileged observation and permanent worker demotion; host calls are mocked."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import socket
import stat
import struct
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from common.service_tools import user_cache_launcher as launcher, user_cache_maintenance
from lib import cleanup_process_observer as client


class LauncherTests(unittest.TestCase):
    def test_worker_is_demoted_before_python_and_receives_no_root_environment(self):
        account = SimpleNamespace(pw_uid=1000, pw_gid=1001, pw_name="agent", pw_dir="/home/agent")
        worker = Mock()
        worker.wait.return_value = 7
        worker.poll.return_value = 7
        with patch.dict(launcher.os.environ, {"ROOT_SECRET": "hidden"}, clear=True), \
                patch.object(launcher.subprocess, "Popen", return_value=worker) as spawn, \
                patch.object(launcher, "_serve") as serve, \
                patch.object(launcher.subprocess, "run") as podman:
            code = launcher.launch(account, Path("/opt/basaltwater"), dry_run=True, agent_storage_only=True)
        command = spawn.call_args.args[0]
        self.assertEqual(command[:9], [
            "/usr/bin/setpriv", "--reuid=1000", "--regid=1001", "--clear-groups",
            "--inh-caps=-all", "--ambient-caps=-all", "--bounding-set=-all", "--no-new-privs", "--",
        ])
        self.assertEqual(command[9:12], ["/usr/bin/python3", "-I", "/opt/basaltwater/common/service_tools/user_cache_maintenance.py"])
        self.assertIn("--agent-storage-only", command)
        self.assertIn("--dry-run", command)
        self.assertEqual(spawn.call_args.kwargs["cwd"], account.pw_dir)
        self.assertEqual(set(spawn.call_args.kwargs["env"]), {"HOME", "USER", "LOGNAME", "PATH", "LANG"})
        self.assertEqual(len(spawn.call_args.kwargs["pass_fds"]), 1)
        self.assertTrue(spawn.call_args.kwargs["close_fds"])
        self.assertEqual(spawn.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(serve.call_args.args[2], 1000)
        self.assertEqual(serve.call_args.args[3], account.pw_dir)
        self.assertEqual(code, 7)
        podman.assert_not_called()

    def test_worker_forwards_only_valid_journal_stream(self):
        account = SimpleNamespace(pw_uid=1000, pw_gid=1001, pw_name="agent", pw_dir="/home/agent")
        root = Path("/opt/basaltwater")
        for value, expected in (
            ("9:123456", "9:123456"),
            ("bad-value", None),
            ("9:123\nEXTRA=1", None),
            ("", None),
        ):
            with self.subTest(value=value), \
                    patch.dict(launcher.os.environ, {"JOURNAL_STREAM": value, "SECRET": "no"}, clear=True), \
                    patch.object(launcher, "_launch_observed", return_value=0) as observed:
                self.assertEqual(launcher.launch(account, root, dry_run=True, agent_storage_only=True), 0)
                env = observed.call_args.args[2]
                self.assertNotIn("SECRET", env)
                self.assertEqual(env.get("JOURNAL_STREAM"), expected)

    def test_worker_learns_only_its_own_units_run(self):
        account = SimpleNamespace(pw_uid=1000, pw_gid=1001, pw_name="agent", pw_dir="/home/agent")
        run = "0123456789abcdef" * 2
        for unit, invocation, forwarded in (("user-cache-maintenance", run, True), ("other-unit", run, False),
                                            ("user-cache-maintenance", "../run", False), ("", run, False)):
            with self.subTest(unit=unit, invocation=invocation), patch.dict(
                    launcher.os.environ, {"BASALTWATER_MAINTENANCE_UNIT": unit, "INVOCATION_ID": invocation}, clear=True), \
                    patch.object(launcher, "_launch_observed", return_value=0) as observed:
                launcher.launch(account, Path("/opt/basaltwater"), dry_run=False, agent_storage_only=True)
            env = observed.call_args.args[2]
            self.assertEqual((env.get("BASALTWATER_MAINTENANCE_UNIT"), env.get("INVOCATION_ID")),
                             (unit, invocation) if forwarded else (None, None))

    def test_full_run_uses_a_fixed_rootless_cleanup_command_and_reports_failures(self):
        account = SimpleNamespace(pw_uid=1000, pw_gid=1001, pw_name="agent", pw_dir="/home/agent")
        root = Path("/opt/basaltwater")
        for preview, cache_status, podman_status in ((True, 0, 0), (False, 0, 2), (False, 7, 2)):
            with self.subTest(preview=preview, cache_status=cache_status, podman_status=podman_status), \
                    patch.object(launcher.shutil, "which", return_value="/usr/bin/podman"), \
                    patch.object(launcher, "_launch_observed", return_value=cache_status) as cache, \
                    patch.object(launcher.subprocess, "run", return_value=SimpleNamespace(returncode=podman_status)) as podman:
                self.assertEqual(launcher.launch(account, root, dry_run=preview, agent_storage_only=False),
                                 cache_status or podman_status)
            command = [
                "/usr/bin/setpriv", "--reuid=1000", "--regid=1001", "--clear-groups",
                "--inh-caps=-all", "--ambient-caps=-all", "--", "/usr/bin/python3", "-I",
                str(root / "common/service_tools/user_cache_maintenance.py"),
            ]
            if preview:
                command.append("--dry-run")
            podman.assert_called_once_with(
                [*command, "--podman-only"],
                cwd=account.pw_dir, env=cache.call_args.args[2], close_fds=True,
                stdin=subprocess.DEVNULL, timeout=launcher.PODMAN_WORKER_TIMEOUT, check=False,
            )

    def test_full_run_skips_podman_worker_when_podman_is_absent(self):
        account = SimpleNamespace(pw_uid=1000, pw_gid=1001, pw_name="agent", pw_dir="/home/agent")
        root = Path("/opt/basaltwater")
        with patch.object(launcher.shutil, "which", return_value=None), \
                patch.object(launcher, "_launch_observed", return_value=0), \
                patch.object(launcher.subprocess, "run") as podman:
            self.assertEqual(launcher.launch(account, root, dry_run=False, agent_storage_only=False), 0)
        podman.assert_not_called()

    def test_drop_failure_preserves_exit_and_observer_failure_reaps_worker(self):
        account = SimpleNamespace(pw_uid=1000, pw_gid=1000, pw_name="agent", pw_dir="/home/agent")
        worker = Mock()
        worker.poll.return_value = 1
        worker.wait.return_value = 1
        with patch.object(launcher.subprocess, "Popen", return_value=worker), patch.object(launcher, "_serve"), \
                patch.object(launcher.subprocess, "run", return_value=SimpleNamespace(returncode=0)):
            self.assertEqual(launcher.launch(account, Path("/opt/basaltwater"), dry_run=False, agent_storage_only=False), 1)
        worker.poll.return_value = None
        worker.wait.side_effect = [subprocess.TimeoutExpired("fixture", 5), 0]
        with patch.object(launcher.subprocess, "Popen", return_value=worker), \
                patch.object(launcher, "_serve", side_effect=OSError("fixture channel lost")):
            with self.assertRaises(OSError):
                launcher.launch(account, Path("/opt/basaltwater"), dry_run=False, agent_storage_only=False)
        worker.terminate.assert_called_once()
        worker.kill.assert_called_once()

    def test_worker_scopes_separate_observed_maintenance_from_podman(self):
        context = user_cache_maintenance.UserContext("agent", "/home/agent", 1000)
        with patch.object(user_cache_maintenance, "resolve_user_context", return_value=context), \
                patch.object(user_cache_maintenance, "use_process_observer", return_value=nullcontext()), \
                patch.object(user_cache_maintenance, "run_user_cache_maintenance", return_value=[]) as cache, \
                patch.object(user_cache_maintenance, "cleanup_podman_images", return_value=[]) as podman:
            self.assertEqual(user_cache_maintenance.main(["--process-observer-fd", "12"]), 0)
            cache.assert_called_once_with(context, dry_run=False, include_podman=False)
            podman.assert_not_called()
        with patch.object(user_cache_maintenance, "resolve_user_context", return_value=context), \
                patch.object(user_cache_maintenance, "run_user_cache_maintenance") as cache, \
                patch.object(user_cache_maintenance, "cleanup_podman_images", return_value=[]) as podman:
            self.assertEqual(user_cache_maintenance.main(["--podman-only", "--dry-run"]), 0)
            podman.assert_called_once_with(context, dry_run=True)
            cache.assert_not_called()

    def test_unprivileged_or_nonisolated_start_never_launches(self):
        for uid, isolated in ((1000, True), (0, False)):
            with self.subTest(uid=uid, isolated=isolated), \
                    patch.object(launcher.os, "geteuid", return_value=uid), \
                    patch.object(launcher, "sys", SimpleNamespace(
                        flags=SimpleNamespace(isolated=isolated), stderr=launcher.sys.stderr)), \
                    patch.object(launcher, "launch") as launch:
                self.assertEqual(launcher.main(["--user", "agent"]), 1)
                launch.assert_not_called()

    def test_root_validates_code_and_account_before_starting_worker(self):
        events = []
        account = SimpleNamespace(pw_uid=1000)
        with patch.object(launcher.os, "geteuid", return_value=0), \
                patch.object(launcher, "sys", SimpleNamespace(
                    flags=SimpleNamespace(isolated=True), stderr=launcher.sys.stderr)), \
                patch.object(launcher, "_trusted_path", side_effect=lambda _: events.append("trust")), \
                patch.object(launcher, "_account", side_effect=lambda *args: events.append("account") or account), \
                patch.object(launcher, "launch", side_effect=lambda *args, **kwargs: events.append("worker") or 7):
            self.assertEqual(launcher.main(["--user", "agent", "--dry-run"]), 7)
        self.assertEqual(events, ["trust", "account", "worker"])

    def test_account_uses_shared_validator_and_requires_nonroot_owned_home(self):
        project = Path(__file__).resolve().parents[2]
        account = SimpleNamespace(pw_uid=1000, pw_dir="/home/agent")
        with patch.object(launcher, "_trusted_path"), \
                patch.object(launcher.pwd, "getpwnam", return_value=account) as lookup, \
                patch.object(launcher.os, "lstat", return_value=SimpleNamespace(st_uid=1000, st_mode=stat.S_IFDIR | 0o700)):
            self.assertIs(launcher._account("agent", project), account)
            for username in ("--root", "agent\nroot", "../root"):
                with self.subTest(username=username), self.assertRaises(ValueError):
                    launcher._account(username, project)
            self.assertEqual(lookup.call_count, 1)
            account.pw_uid = 0
            with self.assertRaises(ValueError):
                launcher._account("root", project)
            account.pw_uid = 1001
            with self.assertRaises(ValueError):
                launcher._account("agent", project)

    def test_trusted_code_rejects_writable_file_and_nonroot_ancestors(self):
        root_file = SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o644)
        root_dir = SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | 0o755)
        for bad in (SimpleNamespace(st_uid=1000, st_mode=stat.S_IFDIR | 0o755),
                    SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | 0o777)):
            with self.subTest(bad=bad), patch.object(Path, "lstat", side_effect=[root_dir, bad]):
                with self.assertRaises(ValueError):
                    launcher._trusted_path(Path("/opt/launcher.py"))
        with patch.object(Path, "lstat", side_effect=[root_dir, root_dir, SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o666)]):
            with self.assertRaises(ValueError):
                launcher._trusted_path(Path("/opt/launcher.py"))
        with patch.object(Path, "lstat", side_effect=[root_dir, SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | 0o1777), root_file]):
            launcher._trusted_path(Path("/tmp/launcher.py"))

    def test_protocol_has_only_fixed_inspection_and_bounded_results(self):
        for request, valid in ((b"inspect\n", True), (b"inspect /etc/shadow\n", False), (b"uid=0\n", False)):
            with self.subTest(request=request), self._channels() as (parent, child):
                child.sendall(request)
                worker = Mock()
                worker.poll.side_effect = [None, 0]
                with patch.object(launcher, "_executables", return_value=["/usr/lib/systemd/systemd"]) as scan:
                    if valid:
                        launcher._serve(parent, worker, 1000, "/home/agent")
                        self.assertEqual(json.loads(child.recv(4096)), {"executables": ["/usr/lib/systemd/systemd"]})
                        scan.assert_called_once_with(1000)
                    else:
                        with self.assertRaises(ValueError):
                            launcher._serve(parent, worker, 1000, "/home/agent")
                        scan.assert_not_called()

    def test_cache_protocol_reports_only_fixed_cache_labels(self):
        with self._channels() as (parent, child):
            child.sendall(b"caches\n")
            worker = Mock()
            worker.poll.side_effect = [None, 0]
            with patch.object(launcher, "_active_caches", return_value=["electron"]) as scan:
                launcher._serve(parent, worker, 1000, "/home/agent")
            scan.assert_called_once_with(1000, "/home/agent", worker_pid=worker.pid)
            self.assertEqual(json.loads(child.recv(4096)), {"active_caches": ["electron"]})

    @staticmethod
    @contextmanager
    def _channels():
        parent, child = socket.socketpair()
        try:
            yield parent, child
        finally:
            parent.close()
            child.close()

    def test_observation_failure_is_an_incomplete_reply_without_private_details(self):
        for failure in (PermissionError("private fixture"), ValueError("private fixture")):
            with self.subTest(failure=failure), self._channels() as (parent, child):
                child.sendall(b"inspect\n")
                worker = Mock()
                worker.poll.side_effect = [None, 0]
                with patch.object(launcher, "_executables", side_effect=failure):
                    launcher._serve(parent, worker, 1000, "/home/agent")
                self.assertEqual(json.loads(child.recv(4096)), {"error": "process inventory unavailable"})


class ProcessInspectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.proc = Path(temporary.name)
        original = os.open

        def open_fixture(path, *args, **kwargs):
            return original(self.proc if path == "/proc" else path, *args, **kwargs)

        patcher = patch.object(launcher.os, "open", side_effect=open_fixture)
        patcher.start()
        self.addCleanup(patcher.stop)

    def process(self, pid, uid=1000, *, state="S", target="/usr/lib/systemd/systemd"):
        root = self.proc / str(pid)
        root.mkdir()
        (root / "status").write_bytes(b"Name:\tfixture-\xff\n" + f"Uid:\t{uid}\t{uid}\t{uid}\t{uid}\nState:\t{state} (fixture)\n".encode())
        if target is not None:
            (root / "exe").symlink_to(target)
        return root

    def test_reads_protected_target_identity_and_never_resolves_privileged_paths(self):
        self.process(800)
        self.process(801, uid=0, target="/root/private-tool")
        self.process(802, state="Z", target=None)
        with patch.object(launcher.os.path, "realpath", side_effect=AssertionError("no privileged path traversal")):
            self.assertEqual(launcher._executables(1000), ["/usr/lib/systemd/systemd"])

    def test_live_missing_executable_and_invalid_identity_defer(self):
        process = self.process(800, target=None)
        with self.assertRaises(OSError):
            launcher._executables(1000)
        (process / "status").write_text("Uid:\t1000\nState:\tS\n")
        with self.assertRaises(ValueError):
            launcher._executables(1000)

    def test_cache_scan_matches_open_paths_of_live_account_only(self):
        account = self.process(800, target="/usr/bin/unzip")
        other = self.process(801, uid=2000, target="/usr/bin/uv")
        self.process(802, state="Z", target=None)
        for proc in (account, other):
            (proc / "cwd").symlink_to("/home/agent")
            (proc / "fd").mkdir()
        (account / "fd/3").symlink_to("/home/agent/.cache/electron/hash/download.zip (deleted)")
        (account / "fd/4").symlink_to("/home/agent/.cache/pip-other/download")
        (account / "fd/5").symlink_to("/home/agent/.cache/basaltwater-artifacts")
        (other / "fd/3").symlink_to("/home/agent/.cache/uv/wheel")
        self.assertEqual(launcher._active_caches(1000, "/home/agent"), ["electron"])
        (account / "fd/6").symlink_to("/home/agent/.cache/basaltwater-artifacts/id/output")
        (account / "fd/7").symlink_to("/home/agent/.cache/ms-playwright/chromium-1234/chrome")
        (account / "fd/8").symlink_to("/home/agent/.nvm/.cache/bin/node-v24.0.0-linux-x64/node.tar.xz")
        (account / "fd/9").symlink_to("/home/agent/.local/state/basaltwater/browser-tests/run-test0000/trace.zip")
        (account / "fd/10").symlink_to("/home/agent/.npm/_npx/0123456789abcdef/node_modules/tool/cli.js")
        (account / "fd/11").symlink_to("/home/agent/.yarn/berry/cache/example-npm-1.0.0-0123456789-10c0.zip")
        (account / "fd/12").symlink_to("/home/agent/.npm/_cacache/content")
        self.assertEqual(launcher._active_caches(1000, "/home/agent"),
                         ["basaltwater-artifacts", "browser-test-runs", "electron", "ms-playwright", "npx", "nvm-downloads",
                          "yarn"])
        with patch.object(launcher, "MAX_FDS", 1):
            with self.assertRaisesRegex(OSError, "descriptor inventory limit"):
                launcher._active_caches(1000, "/home/agent")

    def test_worker_pinning_download_parent_does_not_hide_other_users_of_cache(self):
        worker = self.process(800, target="/usr/bin/python3")
        tool = self.process(801, target="/usr/bin/unzip")
        for proc in (worker, tool):
            (proc / "cwd").symlink_to("/home/agent")
            (proc / "fd").mkdir()
        directory = "/home/agent/.cache/electron/hash"
        (worker / "fd/3").symlink_to(directory)
        self.assertEqual(launcher._active_caches(1000, "/home/agent", worker_pid=800), [])
        (tool / "fd/4").symlink_to(directory + "/download.zip")
        self.assertEqual(launcher._active_caches(1000, "/home/agent", worker_pid=800), ["electron"])
        self.assertIn("/usr/bin/python3", launcher._executables(1000))

    def test_process_exit_during_read_is_ignored_only_when_directory_is_gone(self):
        process = self.process(800)

        def exit_during_read(*args, **kwargs):
            (process / "exe").unlink()
            (process / "status").unlink()
            process.rmdir()
            raise ProcessLookupError("fixture exited")

        with patch.object(launcher.os, "readlink", side_effect=exit_during_read):
            self.assertEqual(launcher._executables(1000), [])

    def test_account_change_or_pid_replacement_defers(self):
        self.process(800)
        with patch.object(launcher, "_status", side_effect=[((1000,) * 4, "S"), ((0,) * 4, "S")]):
            with self.assertRaises(OSError):
                launcher._executables(1000)
        with patch.object(launcher.os, "fstat", return_value=SimpleNamespace(st_dev=-1, st_ino=-1)):
            with self.assertRaises(OSError):
                launcher._executables(1000)

    def test_unreadable_enumeration_and_scan_budget_fail_closed(self):
        self.process(800)
        with patch.object(launcher.os, "scandir", side_effect=PermissionError("fixture")):
            with self.assertRaises(OSError):
                launcher._executables(1000)
        with patch.object(launcher, "MAX_PROCESSES", 0):
            with self.assertRaises(OSError):
                launcher._executables(1000)


class ObserverClientTests(unittest.TestCase):
    def transport(self, *, uid=0, pid=123):
        channel = Mock(family=socket.AF_UNIX, type=socket.SOCK_STREAM)
        channel.getsockopt.return_value = struct.pack("3i", pid, uid, 0)
        self.enterContext(patch.object(client.socket, "socket", return_value=channel))
        self.enterContext(patch.object(client.os, "getuid", return_value=1000))
        self.enterContext(patch.object(client.os, "geteuid", return_value=1000))
        self.enterContext(patch.object(client.os, "getppid", return_value=123))
        return channel

    def test_authentication_rejects_wrong_peer_and_closes_descriptor(self):
        for uid, pid in ((1000, 123), (0, 456)):
            with self.subTest(uid=uid, pid=pid):
                channel = self.transport(uid=uid, pid=pid)
                with self.assertRaises(OSError):
                    client.ProcessObserver(12)
                channel.close.assert_called_once()

    def test_context_uses_fresh_requests_closes_and_never_inherits_channel(self):
        channel = self.transport()
        channel.recv.side_effect = [b'{"executables":["/one"]}\n', b'{"executables":["/two"]}\n']
        with client.use_process_observer(12):
            self.assertEqual(client.observed_executables(1000), ("/one",))
            self.assertEqual(client.observed_executables(1000), ("/two",))
            with self.assertRaises(OSError):
                client.observed_executables(2000)
        self.assertIsNone(client.observed_executables(1000))
        self.assertEqual(channel.sendall.call_count, 2)
        channel.set_inheritable.assert_called_once_with(False)
        channel.close.assert_called_once()

    def test_bad_incomplete_oversized_and_disconnected_replies_fail_closed(self):
        channel = self.transport()
        for reply in (b'{"error":"unavailable"}\n', b'{}\n', b'{"executables":["relative"]}\n',
                      b'not json\n', b'x' * (client.MAX_RESPONSE_BYTES + 1), b''):
            with self.subTest(reply=reply[:30]):
                channel.recv.side_effect = None
                channel.recv.return_value = reply
                with client.use_process_observer(12):
                    with self.assertRaisesRegex(OSError, "observation unavailable"):
                        client.observed_executables(1000)

    def test_cache_observations_are_fresh_and_refuse_unrecognized_labels(self):
        channel = self.transport()
        channel.recv.side_effect = [b'{"active_caches":["browser-test-runs","electron","ms-playwright","nvm-downloads"]}\n',
                                    b'{"active_caches":[]}\n',
                                    b'{"active_caches":["/home/agent/.cache/electron"]}\n']
        with client.use_process_observer(12):
            self.assertTrue(client.observed_cache_in_use("browser-test-runs"))
            self.assertFalse(client.observed_cache_in_use("electron"))
            with self.assertRaises(OSError):
                client.observed_cache_in_use("electron")
        self.assertTrue(all(call.args == (b"caches\n",) for call in channel.sendall.call_args_list))

    def test_timeout_permanently_invalidates_channel_before_late_reply(self):
        channel = self.transport()
        channel.recv.side_effect = [TimeoutError("fixture timeout"), b'{"executables":[]}\n']
        with client.use_process_observer(12):
            for _ in range(2):
                with self.assertRaisesRegex(OSError, "observation unavailable"):
                    client.observed_executables(1000)
            self.assertEqual(channel.recv.call_count, 1)
            self.assertEqual(channel.sendall.call_count, 1)
            channel.close.assert_called_once()

    def test_invalid_worker_channel_aborts_before_any_policy(self):
        with patch.object(user_cache_maintenance, "use_process_observer", side_effect=OSError("fixture denied")), \
                patch.object(user_cache_maintenance, "cleanup_agent_storage") as cleanup:
            self.assertEqual(user_cache_maintenance.main(["--agent-storage-only", "--process-observer-fd", "12"]), 1)
            cleanup.assert_not_called()
