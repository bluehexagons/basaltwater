"""Focused tests for sysadmin handlers at their external-command boundaries."""

from __future__ import annotations

import io
import json
import os
import shlex
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from lib import sysadmin_fan, sysadmin_health, sysadmin_keys, sysadmin_mount
from lib import sysadmin_reachable, sysadmin_ssh, sysadmin_transfer, sysadmin_upgrade
from lib import sysadmin_process, sysadmin_svc
from lib.remote_utils import CommandTimeoutError


def completed(
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(["mock"], returncode, stdout, stderr)


class TestSysadminDeadlines(unittest.TestCase):
    def test_timeout_returns_distinct_failure_with_diagnostic(self):
        with patch.object(sysadmin_process, "run", side_effect=CommandTimeoutError("ssh", 7)) as run:
            result = sysadmin_process.run_command(["ssh"], capture_output=True, timeout=7)
        self.assertEqual(result.returncode, 124)
        self.assertIn("timed out", result.stderr)
        run.assert_called_once_with(["ssh"], check=False, capture_output=True, text=True, timeout=7)

    def test_log_follow_is_explicitly_unbounded_but_snapshot_is_not(self):
        with patch.object(sysadmin_svc, "saved_ssh_login", return_value=("agent", None)), patch.object(sysadmin_svc, "build_ssh_command", return_value=["ssh"]), patch.object(sysadmin_svc, "run_command", return_value=completed(124)) as run, patch.object(sysadmin_svc.os, "execvp") as execute:
            self.assertEqual(sysadmin_svc.run_logs("server", "demo"), 124)
            run.assert_called_once_with(["ssh"], timeout=120)
            execute.assert_not_called()
            self.assertEqual(sysadmin_svc.run_logs("server", "demo", follow=True), 0)
            execute.assert_called_once_with("ssh", ["ssh"])


class TestSysadminFan(unittest.TestCase):
    def test_run_remote_resolves_saved_credentials_and_invokes_ssh(self) -> None:
        config = SimpleNamespace(host="192.0.2.11", username="saved", ssh_key="/tmp/saved")
        with patch.object(sysadmin_fan, "load_setup_command", return_value=config), patch.object(sysadmin_fan, "ssh_batch_mode", return_value=True), patch.object(sysadmin_fan, "build_ssh_command", return_value=["ssh"]) as build, patch.object(sysadmin_fan, "run_command", return_value=completed(stdout="ok")) as run:
            result = sysadmin_fan._run_remote("server", "uname -a", None, None)

        self.assertEqual(result, ("server", 0, "ok", ""))
        build.assert_called_once_with("192.0.2.11", "saved", "/tmp/saved", batch_mode=True, connect_timeout=15, remote_command="uname -a")
        run.assert_called_once_with(["ssh"] , capture_output=True, text=True)

    def test_saved_name_resolution_preserves_explicit_credentials(self) -> None:
        config = SimpleNamespace(host="192.0.2.11", username="saved", ssh_key="/tmp/saved")
        with patch.object(sysadmin_fan, "load_setup_command", return_value=config), \
                patch.object(sysadmin_fan, "build_ssh_command", return_value=["ssh"]) as build, \
                patch.object(sysadmin_fan, "run_command", return_value=completed()):
            sysadmin_fan._run_remote("mesh-dns", "uptime", "operator", "/tmp/override")
        self.assertEqual(("192.0.2.11", "operator", "/tmp/override"), build.call_args.args)

    def test_unsaved_host_keeps_its_address_and_default_credentials(self) -> None:
        with patch.object(sysadmin_fan, "load_setup_command", return_value=None), \
                patch.object(sysadmin_fan, "build_ssh_command", return_value=["ssh"]) as build, \
                patch.object(sysadmin_fan, "run_command", return_value=completed(stdout="ok")):
            result = sysadmin_fan._run_remote("unmanaged.example.com", "uptime", None, None)
        self.assertEqual(("unmanaged.example.com", "root", None), build.call_args.args)
        self.assertEqual(("unmanaged.example.com", 0, "ok", ""), result)

    def test_public_fan_resolves_saved_names_in_selected_workspace(self) -> None:
        from basaltwater import main
        from lib.cache import save_setup_command
        from lib.config import SetupConfig
        from lib.workspace import WORKSPACE_ENV_VAR

        with tempfile.TemporaryDirectory() as workspace, tempfile.TemporaryDirectory() as other, \
                patch.dict(os.environ, {WORKSPACE_ENV_VAR: workspace}):
            for host, name, username in (("192.0.2.11", "mesh-dns", "dnsadmin"),
                                          ("192.0.2.12", "mesh-app", "appadmin")):
                save_setup_command(SetupConfig(host=host, friendly_name=name, username=username,
                    system_type="server_lite", ssh_key="/private/" + name))
            output = io.StringIO()
            with patch.dict(os.environ, {WORKSPACE_ENV_VAR: other}), \
                    patch("sys.argv", ["basaltw", "--workspace", workspace, "fan", "mesh-dns", "mesh-app",
                                       "--", "systemctl", "is-active", "tailscaled"]), \
                    patch.object(sysadmin_fan, "run_command", return_value=completed(stdout="active\n")) as run, \
                    redirect_stdout(output):
                self.assertEqual(0, main())
            commands = {call.args[0][-2]: call.args[0] for call in run.call_args_list}
            self.assertEqual({"dnsadmin@192.0.2.11", "appadmin@192.0.2.12"}, set(commands))
            for target, command in commands.items():
                name = "mesh-dns" if target.startswith("dnsadmin@") else "mesh-app"
                self.assertEqual("/private/" + name, command[command.index("-i") + 1])
                self.assertIn("UserKnownHostsFile=" + os.path.join(workspace, "known_hosts"), command)
                self.assertIn("StrictHostKeyChecking=yes", command)
                self.assertEqual("systemctl is-active tailscaled", command[-1])
            self.assertIn("mesh-dns  [OK]", output.getvalue())
            self.assertIn("mesh-app  [OK]", output.getvalue())
            self.assertIn("Summary: 2/2 succeeded", output.getvalue())

    def test_run_fan_sorts_hosts_and_reports_failures(self) -> None:
        def run_remote(host: str, command: str, username: str | None, ssh_key: str | None):
            del username, ssh_key
            return (host, 0 if host == "alpha" else 2, f"output-{host}\n", "bad" if host == "beta" else "")

        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch.object(sysadmin_fan, "_run_remote", side_effect=run_remote):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                result = sysadmin_fan.run_fan(["beta", "alpha"], ["echo", "hello world"], max_workers=2)

        self.assertEqual(result, 1)
        output = stdout.getvalue()
        self.assertLess(output.index("alpha"), output.index("beta"))
        self.assertIn("Summary: 1/2 succeeded, failed: beta", output)
        self.assertIn("bad", stderr.getvalue())

    def test_invalid_saved_target_is_reported_without_losing_other_results(self) -> None:
        from lib.cache import get_cache_path_for_host, save_setup_command
        from lib.config import SetupConfig
        from lib.workspace import WORKSPACE_ENV_VAR

        with tempfile.TemporaryDirectory() as workspace, \
                patch.dict(os.environ, {WORKSPACE_ENV_VAR: workspace}):
            good, bad = "192.0.2.11", "192.0.2.12"
            save_setup_command(SetupConfig(host=good, username="agent", system_type="server_lite"))
            path = get_cache_path_for_host(bad)
            with open(path, "wb") as stream:
                stream.write(b"{corrupt")
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch.object(sysadmin_fan, "run_command", return_value=completed(stdout="connected\n")) as run, \
                    redirect_stdout(stdout), redirect_stderr(stderr):
                self.assertEqual(1, sysadmin_fan.run_fan([bad, good], ["hostname"]))
            run.assert_called_once()
            self.assertIn("agent@" + good, run.call_args.args[0])
            self.assertIn("Summary: 1/2 succeeded", stdout.getvalue())
            self.assertIn("File retained", stderr.getvalue())
            with open(path, "rb") as stream:
                self.assertEqual(b"{corrupt", stream.read())

    def test_run_df_filters_failures_and_marks_high_usage(self) -> None:
        def run_remote(host: str, command: str, username: str | None, ssh_key: str | None):
            del command, username, ssh_key
            if host == "bad":
                return (host, 1, "", "connection failed")
            return (host, 0, "Use%  Size Used Avail Mounted\n90% 10G 9G 1G /srv\n", "")

        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch.object(sysadmin_fan, "_run_remote", side_effect=run_remote):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                result = sysadmin_fan.run_df(["bad", "good"], max_workers=2)

        self.assertEqual(result, 0)
        self.assertIn("[!] good", stdout.getvalue())
        self.assertIn("Warning: bad: connection failed", stderr.getvalue())

    def test_df_parser_skips_headers_and_malformed_rows(self) -> None:
        rows = sysadmin_fan._parse_df_lines(
            "Use% Size Used Avail Target\n"
            "85% 10G 8G 2G /data\n"
            "not-a-percent 1G 1G 0G /bad\n"
            "70% 5G 3G 2G /other\n",
            "host",
        )
        self.assertEqual(rows, [("host", "85%", "10G", "8G", "2G", "/data"), ("host", "70%", "5G", "3G", "2G", "/other")])


class TestSysadminHealth(unittest.TestCase):
    def test_disk_highlighting_handles_threshold_and_invalid_values(self) -> None:
        self.assertEqual(sysadmin_health._highlight_disk_line("/dev/sda 85%"), "  [!] /dev/sda 85%")
        self.assertEqual(sysadmin_health._highlight_disk_line("/dev/sda 84%"), "      /dev/sda 84%")
        self.assertEqual(sysadmin_health._highlight_disk_line("/dev/sda unknown"), "      /dev/sda unknown")

    def test_run_health_uses_saved_credentials_and_formats_disk_warning(self) -> None:
        result = completed(stdout="=== DISK ===\nFilesystem Use%\n/dev/sda 90%\n=== END ===\n")
        stdout = io.StringIO()
        with patch.object(sysadmin_health, "load_setup_command", return_value=SimpleNamespace(username="saved", ssh_key="/tmp/saved")), patch.object(sysadmin_health, "build_ssh_command", return_value=["ssh"] ) as build, patch.object(sysadmin_health, "ssh_batch_mode", return_value=True), patch.object(sysadmin_health, "run_command", return_value=result):
            with redirect_stdout(stdout):
                self.assertEqual(sysadmin_health.run_health("server"), 0)

        build.assert_called_once_with("server", "saved", "/tmp/saved", batch_mode=True, remote_command=sysadmin_health._HEALTH_SCRIPT, control_path=None)
        self.assertIn("Health: server", stdout.getvalue())
        self.assertIn("[!] /dev/sda 90%", stdout.getvalue())

    def test_cache_summary_reports_reads_and_explains_missing_access(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        script = sysadmin_health._HEALTH_SCRIPT.replace("/dev/basaltwater_*", str(base / "basaltwater_*"))
        section = script[script.index("if ls -d"):script.index('echo "=== FAILED UNITS')]
        (base / "sudo").write_text('#!/bin/sh\nshift\nexec "$@"\n')
        (base / "sudo").chmod(0o755)

        def summary(lvs: str) -> str:
            (base / "lvs").write_text("#!/bin/sh\n" + lvs)
            (base / "lvs").chmod(0o755)
            result = subprocess.run(["sh", "-c", section], env={"PATH": f"{base}:/usr/bin:/bin"},
                                    capture_output=True, text=True, check=True)
            self.assertEqual(result.stderr, "")
            return result.stdout

        report = "echo '  basaltwater_bulk|1000|250|0|75|25'\necho '  basaltwater_new|1000|0|4|0|0'\n"
        self.assertEqual(summary(report).strip(), "")
        (base / "basaltwater_bulk").mkdir()
        output = summary(report)
        self.assertIn("=== SSD CACHE ===", output)
        self.assertIn("bulk: 75% of reads came from the SSD, 25% of the cache is in use, 0 blocks", output)
        self.assertIn("new: no reads yet, 0% of the cache is in use, 4 blocks still wait", output)
        self.assertIn("needs root", summary("exit 5\n"))
        self.assertNotIn("SSD CACHE", summary("exit 0\n"))

    def test_run_health_returns_remote_error(self) -> None:
        stderr = io.StringIO()
        with patch.object(sysadmin_health, "build_ssh_command", return_value=["ssh"]), patch.object(sysadmin_health, "run_command", return_value=completed(255, stderr="permission denied")):
            with redirect_stderr(stderr):
                result = sysadmin_health.run_health("server", username="admin")
        self.assertEqual(result, 255)
        self.assertIn("permission denied", stderr.getvalue())

    def test_proxmox_health_defaults_to_root_and_honors_an_explicit_user(self) -> None:
        config = SimpleNamespace(username="developer", ssh_key="/keys/private", system_type="server_proxmox")
        with (
            patch.object(sysadmin_health, "load_setup_command", return_value=config),
            patch.object(sysadmin_health, "build_ssh_command", return_value=["ssh"]) as build,
            patch.object(sysadmin_health, "run_command", return_value=completed()),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(sysadmin_health.run_health("server", control_path="/root/control.sock"), 0)
            self.assertEqual(build.call_args.args, ("server", "root", "/keys/private"))
            self.assertEqual(build.call_args.kwargs["control_path"], "/root/control.sock")
            self.assertEqual(sysadmin_health.run_health("server", username="admin", ssh_key="/keys/admin"), 0)
            self.assertEqual(build.call_args.args, ("server", "admin", "/keys/admin"))


class TestSysadminKeys(unittest.TestCase):
    def test_key_push_reads_key_and_escapes_shell_quotes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            pubkey_path = os.path.join(directory, "id.pub")
            with open(pubkey_path, "w", encoding="utf-8") as key_file:
                key_file.write("ssh-ed25519 AAAA user's-key\n")

            with patch("lib.cache.load_setup_command", return_value=SimpleNamespace(username="saved", ssh_key="/tmp/auth")), patch.object(sysadmin_keys, "build_ssh_command", return_value=["ssh", "server"]) as build, patch.object(sysadmin_keys, "run_command", return_value=completed(0)) as run:
                result = sysadmin_keys.run_key_push("server", pubkey_path=pubkey_path)

        self.assertEqual(result, 0)
        build.assert_called_once()
        self.assertEqual(build.call_args.args[:3], ("server", "saved", "/tmp/auth"))
        self.assertIn("user'\\''s-key", build.call_args.kwargs["remote_command"])
        run.assert_called_once_with(["ssh", "server"])

    def test_key_push_rejects_missing_and_empty_files(self) -> None:
        self.assertEqual(sysadmin_keys.run_key_push("server", pubkey_path="/no/such/key"), 1)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as key_file:
            self.assertEqual(sysadmin_keys.run_key_push("server", pubkey_path=key_file.name), 1)


class TestSysadminMount(unittest.TestCase):
    def test_mount_credentials_fall_back_to_saved_config(self) -> None:
        config = SimpleNamespace(username="saved", ssh_key="/tmp/key", port=2200)
        with patch.object(sysadmin_mount, "load_setup_command", return_value=config):
            result = sysadmin_mount._resolve_host_credentials("server", None, None, None)
        self.assertEqual(result, ("saved", "/tmp/key", 2200))

    def test_mount_creates_mountpoint_and_builds_read_only_options(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            mountpoint = os.path.join(directory, "mount")
            with patch.object(sysadmin_mount.shutil, "which", return_value="/usr/bin/sshfs"), patch.object(sysadmin_mount, "get_workspace_known_hosts_path", return_value="/tmp/known_hosts"), patch.object(sysadmin_mount, "ssh_batch_mode", return_value=True), patch.object(sysadmin_mount, "run_command", return_value=completed()) as run:
                result = sysadmin_mount.run_mount("server:/srv/data", mountpoint, username="admin", ssh_key="/tmp/key", port=2222, read_only=True)

            self.assertTrue(os.path.isdir(mountpoint))
        self.assertEqual(result, 0)
        command = run.call_args.args[0]
        self.assertEqual(command[:3], ["sshfs", "admin@server:/srv/data", mountpoint])
        self.assertIn("port=2222", command[-1])
        self.assertIn("ro", command[-1])
        self.assertIn("StrictHostKeyChecking=yes", command[-1])

    def test_mount_rejects_missing_dependency_and_invalid_remote(self) -> None:
        with patch.object(sysadmin_mount.shutil, "which", return_value=None):
            self.assertEqual(sysadmin_mount.run_mount("server:/srv", "/tmp/mount"), 1)
        with patch.object(sysadmin_mount.shutil, "which", return_value="/usr/bin/sshfs"):
            self.assertEqual(sysadmin_mount.run_mount("server", "/tmp/mount"), 1)

    def test_umount_resolves_host_and_falls_back_to_umount(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            local_mount = os.path.join(directory, "mount")
            os.mkdir(local_mount)
            which = lambda command: None if command == "fusermount" else "/usr/bin/umount"
            with patch.object(sysadmin_mount.shutil, "which", side_effect=which), patch.object(sysadmin_mount, "run_command", side_effect=[completed(stdout=f"{local_mount}\n"), completed(0)]) as run:
                result = sysadmin_mount.run_umount("server")

        self.assertEqual(result, 0)
        self.assertEqual(run.call_args_list[0].args[0][0], "findmnt")
        self.assertEqual(run.call_args_list[1].args[0], ["umount", local_mount])

    def test_umount_rejects_multiple_mounts(self) -> None:
        with patch.object(sysadmin_mount.os.path, "exists", return_value=False), patch.object(sysadmin_mount, "run_command", return_value=completed(stdout="/mnt/a\n/mnt/b\n")):
            self.assertEqual(sysadmin_mount.run_umount("server"), 1)


class TestSysadminReachable(unittest.TestCase):
    def test_probe_host_uses_saved_credentials_and_reports_latency(self) -> None:
        config = SimpleNamespace(username="saved", ssh_key="/tmp/key")
        with patch.object(sysadmin_reachable, "load_setup_command", return_value=config), patch.object(sysadmin_reachable, "ssh_batch_mode", return_value=True), patch.object(sysadmin_reachable, "build_ssh_command", return_value=["ssh"]) as build, patch.object(sysadmin_reachable, "run_command", return_value=completed()), patch.object(sysadmin_reachable.time, "monotonic", side_effect=[10.0, 10.025]):
            result = sysadmin_reachable._probe_host("server", None, None)
        self.assertEqual(result[:2], ("server", True))
        self.assertAlmostEqual(result[2], 25.0)
        build.assert_called_once_with("server", "saved", "/tmp/key", batch_mode=True, connect_timeout=5, server_alive_interval=None, remote_command="true")

    def test_list_saved_hosts_ignores_invalid_and_duplicate_entries(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with open(os.path.join(directory, "one.json"), "w", encoding="utf-8") as file_obj:
                json.dump({"host": "server"}, file_obj)
            with open(os.path.join(directory, "duplicate.json"), "w", encoding="utf-8") as file_obj:
                json.dump({"host": "server"}, file_obj)
            with open(os.path.join(directory, "invalid.json"), "w", encoding="utf-8") as file_obj:
                file_obj.write("not json")
            with open(os.path.join(directory, "ignored.txt"), "w", encoding="utf-8") as file_obj:
                file_obj.write('{"host": "ignored"}')

            with patch.object(sysadmin_reachable, "get_setup_cache_dir", return_value=directory):
                self.assertEqual(sysadmin_reachable._list_saved_hosts(), ["server"])

    def test_reachable_sorts_results_and_returns_failure_for_unreachable_hosts(self) -> None:
        def probe(host: str, username: str | None, ssh_key: str | None):
            del username, ssh_key
            return host, host == "alpha", 12.0

        stdout = io.StringIO()
        with patch.object(sysadmin_reachable, "_probe_host", side_effect=probe):
            with redirect_stdout(stdout):
                result = sysadmin_reachable.run_reachable(hosts=["beta", "alpha"], max_workers=2)

        self.assertEqual(result, 1)
        output = stdout.getvalue()
        self.assertLess(output.index("alpha"), output.index("beta"))
        self.assertIn("1/2 reachable", output)

    def test_reachable_handles_missing_saved_hosts_and_pattern_misses(self) -> None:
        with patch.object(sysadmin_reachable, "_list_saved_hosts", return_value=[]):
            self.assertEqual(sysadmin_reachable.run_reachable(), 0)
        with patch.object(sysadmin_reachable, "_list_saved_hosts", return_value=["server"]):
            self.assertEqual(sysadmin_reachable.run_reachable(pattern="*.example"), 0)


class TestSysadminSsh(unittest.TestCase):
    def test_ssh_adds_connection_reuse_and_quotes_remote_command(self) -> None:
        with patch.object(sysadmin_ssh, "load_setup_command", return_value=SimpleNamespace(username="saved", ssh_key="/tmp/key", port=2200)), patch.object(sysadmin_ssh, "build_ssh_command", return_value=["ssh", "-p", "2200", "saved@server"]) as build, patch.object(sysadmin_ssh.os, "execvp") as execvp:
            result = sysadmin_ssh.run_ssh("server", remote_command=["journalctl", "-f"])

        self.assertEqual(result, 0)
        build.assert_called_once_with("server", "saved", "/tmp/key", port=2200, batch_mode=False, connect_timeout=30, server_alive_interval=30)
        command = execvp.call_args.args[1]
        self.assertIn("ControlMaster=auto", command)
        self.assertEqual(command[-3:], ["--", "saved@server", "journalctl -f"])

    def test_hybrid_ssh_preserves_effective_policy_and_disables_connection_reuse(self) -> None:
        for supports_gssapi in (False, True):
            effective = completed(stdout=(
                "host example.com\n"
                "kexalgorithms curve25519-sha256,sntrup761x25519-sha512@openssh.com,mlkem768x25519-sha256\n"
                + ("gssapikeyexchange yes\n" if supports_gssapi else "")
            ))
            with (
                self.subTest(supports_gssapi=supports_gssapi),
                patch.object(sysadmin_ssh, "load_setup_command", return_value=None),
                patch.object(sysadmin_ssh, "run_command", return_value=effective) as query,
                patch.object(sysadmin_ssh.os, "execvp") as execute,
            ):
                self.assertEqual(sysadmin_ssh.run_ssh(
                    "example.com", username="admin", port=2222, require_post_quantum=True,
                    remote_command=["-example"],
                ), 0)
                command = execute.call_args.args[1]
                options = ["-o", "KexAlgorithms=sntrup761x25519-sha512@openssh.com,mlkem768x25519-sha256"]
                if supports_gssapi:
                    options.extend(["-o", "GSSAPIKeyExchange=no"])
                self.assertEqual(command[1:1 + len(options)], options)
                query.assert_called_once_with(["ssh", "-G", *command[1 + len(options):]],
                                              capture_output=True, timeout=5)
                self.assertIn("ControlMaster=no", command)
                self.assertIn("ControlPath=none", command)
                self.assertIn("ControlPersist=no", command)
                self.assertNotIn("IgnoreUnknown=GSSAPIKeyExchange", command)
                self.assertIn("StrictHostKeyChecking=yes", command)
                self.assertEqual(command[-3:], ["--", "admin@example.com", "-example"])

    def test_hybrid_ssh_refuses_an_unavailable_or_classical_only_client(self) -> None:
        for result, error in (
            (completed(124), "could not read"),
            (completed(stdout="kexalgorithms curve25519-sha256\n"), "permits no hybrid key exchange"),
        ):
            stderr = io.StringIO()
            with (
                self.subTest(result=result),
                patch.object(sysadmin_ssh, "load_setup_command", return_value=None),
                patch.object(sysadmin_ssh, "run_command", return_value=result),
                patch.object(sysadmin_ssh.os, "execvp") as execute,
                redirect_stderr(stderr),
            ):
                self.assertEqual(sysadmin_ssh.run_ssh("example.com", require_post_quantum=True), 1)
            execute.assert_not_called()
            self.assertIn(error, stderr.getvalue())


class TestSysadminTransfer(unittest.TestCase):
    def test_push_dry_run_builds_delete_command_without_confirmation(self) -> None:
        with patch.object(sysadmin_transfer.shutil, "which", return_value="/usr/bin/rsync"), patch.object(sysadmin_transfer, "build_rsync_ssh_transport", return_value="ssh -i /tmp/key -p 2222"), patch.object(sysadmin_transfer, "ssh_batch_mode", return_value=True), patch.object(sysadmin_transfer, "run_command", return_value=completed(3)) as run, patch("builtins.input") as input_mock:
            result = sysadmin_transfer.run_push("./dist", "server:/srv/app", username="admin", ssh_key="/tmp/key", port=2222, delete=True, dry_run=True)

        self.assertEqual(result, 3)
        input_mock.assert_not_called()
        command = run.call_args.args[0]
        self.assertIn("admin@server:/srv/app", command)
        self.assertIn("--delete", command)
        self.assertIn("--dry-run", command)

    def test_push_requires_confirmation_for_destructive_delete(self) -> None:
        with patch("builtins.input", return_value="n"), patch.object(sysadmin_transfer, "run_command") as run:
            result = sysadmin_transfer.run_push("./dist", "server:/srv", delete=True)
        self.assertEqual(result, 1)
        run.assert_not_called()

    def test_pull_defaults_to_remote_basename_and_rejects_invalid_remote(self) -> None:
        with patch.object(sysadmin_transfer.shutil, "which", return_value="/usr/bin/rsync"), patch.object(sysadmin_transfer, "build_rsync_ssh_transport", return_value="ssh"), patch.object(sysadmin_transfer, "run_command", return_value=completed()) as run:
            self.assertEqual(sysadmin_transfer.run_pull("server:/srv/data"), 0)
        self.assertEqual(run.call_args.args[0][-1], os.path.abspath("data"))
        self.assertEqual(sysadmin_transfer.run_pull("server"), 1)

    def test_transfer_reports_missing_rsync(self) -> None:
        with patch.object(sysadmin_transfer.shutil, "which", return_value=None):
            self.assertEqual(sysadmin_transfer.run_pull("server:/srv/data"), 1)

    def test_local_operands_cannot_become_rsync_options_or_remote_sources(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(sysadmin_transfer.os, 'getcwd', return_value=directory), \
             patch.object(sysadmin_transfer, 'load_setup_command', return_value=None), \
             patch.object(sysadmin_transfer.shutil, 'which', return_value='/usr/bin/rsync'), \
             patch.object(sysadmin_transfer, 'build_rsync_ssh_transport', return_value='ssh'), \
             patch.object(sysadmin_transfer, 'run_command', return_value=completed()) as run:
            for name in ('--rsh=bad', 'other:source', 'contents/'):
                with self.subTest(name=name):
                    self.assertEqual(sysadmin_transfer.run_push(name, 'server:/srv'), 0)
                    command = run.call_args.args[0]
                    expected = os.path.join(directory, name)
                    self.assertEqual(command[-3:], ['--', expected, 'root@server:/srv'])
                    self.assertIn('--protect-args', command)
                    self.assertEqual(sysadmin_transfer.run_pull('server:/srv', name), 0)
                    self.assertEqual(run.call_args.args[0][-1], expected)

    def test_transfer_validates_before_commands_or_delete_confirmation(self):
        with patch.object(sysadmin_transfer, 'load_setup_command', return_value=None), \
             patch.object(sysadmin_transfer, 'run_command') as run, patch('builtins.input') as prompt:
            for remote in ('server:', 'server::module', '-oBad:/srv', 'user@server:/srv',
                           'server:/bad\npath'):
                with self.subTest(remote=remote):
                    self.assertEqual(sysadmin_transfer.run_push('dist', remote, delete=True), 1)
                    self.assertEqual(sysadmin_transfer.run_pull(remote), 1)
            for kwargs in ({'username': '-oBad'}, {'port': 0}, {'port': True},
                           {'ssh_key': 'bad\nkey'}):
                with self.subTest(kwargs=kwargs):
                    self.assertEqual(sysadmin_transfer.run_push('dist', 'server:/srv',
                                                               delete=True, **kwargs), 1)
                    self.assertEqual(sysadmin_transfer.run_pull('server:/srv', **kwargs), 1)
        run.assert_not_called()
        prompt.assert_not_called()

    def test_pull_does_not_choose_parent_directory_from_remote_basename(self):
        with patch.object(sysadmin_transfer, 'load_setup_command', return_value=None), \
             patch.object(sysadmin_transfer.shutil, 'which', return_value='/usr/bin/rsync'), \
             patch.object(sysadmin_transfer, 'build_rsync_ssh_transport', return_value='ssh'), \
             patch.object(sysadmin_transfer, 'run_command', return_value=completed()) as run:
            self.assertEqual(sysadmin_transfer.run_pull('server:/srv/../'), 0)
        self.assertEqual(run.call_args.args[0][-1], os.path.abspath('server'))


class TestSysadminUpgrade(unittest.TestCase):
    def test_upgrade_reports_reboot_and_failure(self) -> None:
        def run_remote(host: str, command: str, username: str | None, ssh_key: str | None):
            del username, ssh_key
            if host == "bad":
                return host, 1, "", "apt failed"
            return host, 0, "BASALTWATER_DEBIAN_VERSION=13.8\nREBOOT_REQUIRED\n", ""

        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch.object(sysadmin_upgrade, "_run_remote", side_effect=run_remote):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                result = sysadmin_upgrade.run_upgrade(["bad", "good"], max_workers=2)

        self.assertEqual(result, 1)
        self.assertIn("[OK, REBOOT] good (Debian 13.8)", stdout.getvalue())
        self.assertIn("Reboot required: good", stdout.getvalue())
        self.assertIn("[FAIL] bad: apt failed", stderr.getvalue())

    def test_upgrade_check_counts_apt_records_and_reports_failure(self) -> None:
        def run_remote(host: str, command: str, username: str | None, ssh_key: str | None):
            del command, username, ssh_key
            if host == "good":
                return host, 0, "BASALTWATER_DEBIAN_VERSION=13.7\nInst foo [1] (2)\nInst bar [3] (4)\n", ""
            return host, 100, "", "apt failed"

        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch.object(sysadmin_upgrade, "_run_remote", side_effect=run_remote):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                result = sysadmin_upgrade.run_upgrade(["good", "unknown"], check_only=True, max_workers=2)

        self.assertEqual(result, 1)
        self.assertIn("good: 2 package(s) pending (Debian 13.7)", stdout.getvalue())
        self.assertIn("[FAIL] unknown: apt failed", stderr.getvalue())

    def test_guest_upgrade_preview_is_read_only_and_uses_the_same_package_policy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, body in {
                "id": "echo 0",
                "cat": "echo 13.8",
                "apt-get": (
                    'printf "%s\\n" "$*" >> "$APT_TEST_LOG"\n'
                    'if [ "$APT_TEST_FAIL_UPDATE" = yes ]; then\n'
                    '    case " $* " in *" update ") exit 100 ;; esac\n'
                    'fi'
                ),
            }.items():
                executable = root / name
                executable.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
                executable.chmod(0o700)
            log = root / "apt.log"

            def run_remote(host: str, command: str, username: str | None, ssh_key: str | None):
                shell, *arguments = shlex.split(command)
                self.assertEqual(shell, "sh")
                process = subprocess.run(
                    ["/bin/sh", *arguments], capture_output=True, text=True, check=False,
                    env={"PATH": directory, "APT_TEST_LOG": str(log), "APT_TEST_FAIL_UPDATE": fail_update},
                )
                return host, process.returncode, process.stdout, process.stderr

            with patch.object(sysadmin_upgrade, "_run_remote", side_effect=run_remote), \
                 redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                fail_update = "no"
                self.assertEqual(sysadmin_upgrade.run_upgrade(["guest"], check_only=True, with_new_pkgs=True), 0)
                preview, = log.read_text(encoding="utf-8").splitlines()
                self.assertIn("--simulate", shlex.split(preview))
                self.assertTrue(preview.endswith(" upgrade"))

                log.unlink()
                self.assertEqual(sysadmin_upgrade.run_upgrade(["guest"], with_new_pkgs=True), 0)
                update, apply = log.read_text(encoding="utf-8").splitlines()
                self.assertIn("APT::Update::Error-Mode=any", update)
                self.assertTrue(update.endswith(" update"))
                for command in (preview, apply):
                    self.assertIn("--with-new-pkgs", shlex.split(command))
                    self.assertIn("--no-remove", shlex.split(command))
                self.assertNotIn("--simulate", shlex.split(apply))

                log.unlink()
                fail_update = "yes"
                self.assertEqual(sysadmin_upgrade.run_upgrade(["guest"], with_new_pkgs=True), 1)
                self.assertEqual(log.read_text(encoding="utf-8").splitlines(), [update])


if __name__ == "__main__":
    unittest.main()
