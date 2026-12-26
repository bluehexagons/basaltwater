"""Tests for lib/setup_common.py and the setup command that drives it."""

from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import basaltwater
from lib.config import SetupConfig
from lib.proxmox.hosts import ProxmoxHost, ProxmoxHostFacts, add_proxmox_host


def _make_config(**kwargs) -> SetupConfig:
    defaults = dict(host='testhost', username='testuser', system_type='server_lite')
    defaults.update(kwargs)
    return SetupConfig(**defaults)


class TestRemoteAccessDetails(unittest.TestCase):
    def test_remote_setup_records_generated_access_details(self):
        from lib import setup_common

        device_id = (
            "BJ5ID3D-3BL2IM7-KPTHNB3-LI3SO5N-"
            "KDCFYJN-Z4HKBUQ-AIANLCB-LJOJXAT"
        )
        setup_common._LAST_REMOTE_ACCESS_DETAILS.clear()
        setup_common._record_remote_access_output(
            "  T3 Code HTTPS endpoint: https://192.0.2.10:8444/\n"
        )
        setup_common._record_remote_access_output(
            "  T3 Code pairing HTTPS endpoint: https://192.0.2.10:8445/\n"
        )
        setup_common._record_remote_access_output(
            f"  ✓ Syncthing device ID: {device_id}\n"
        )
        setup_common._record_remote_access_output(
            "  ✓ Syncthing HTTPS admin: https://192.0.2.10:8446/\n"
        )
        setup_common._record_remote_access_output(
            "  ✓ Web panel over Tailscale: https://vm.mesh.example.com/\n"
        )
        setup_common._record_remote_access_output("  ✓ Web panel certificate over Tailscale: public\n")

        self.assertEqual(
            setup_common.get_last_remote_access_details(),
            {
                "t3code": "https://192.0.2.10:8444/",
                "t3code-pairing": "https://192.0.2.10:8445/",
                "syncthing-admin": "https://192.0.2.10:8446/",
                "syncthing-device-id": device_id,
                "web-panel-tailscale": "https://vm.mesh.example.com/",
                "web-panel-tailscale-certificate": "public",
            },
        )

    def test_remote_access_capture_rejects_untrusted_values(self):
        from lib import setup_common

        setup_common._LAST_REMOTE_ACCESS_DETAILS.clear()
        setup_common._record_remote_access_output(
            "  ✓ Syncthing HTTPS admin: http://192.0.2.10:8384/\n"
        )
        setup_common._record_remote_access_output(
            "  ✓ Syncthing device ID: not-a-device-id\n"
        )

        self.assertEqual(setup_common.get_last_remote_access_details(), {})


class SetupCommandCase(unittest.TestCase):
    """Run `basaltw setup` with host, provider and SSH effects replaced."""

    def setUp(self):
        self.workspace = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"BASALTWATER_WORKSPACE": self.workspace}))
        self.key = os.path.join(self.workspace, "guest_key")
        for path in (self.key, f"{self.key}.pub"):
            Path(path).write_text("fixture", encoding="utf-8")
            os.chmod(path, 0o600)
        self.parser = basaltwater.create_basaltwater_parser()[0]
        for name in ("prompt_for_missing_passwords", "print_setup_summary",
                     "print_service_access_summary", "store_cli_credentials", "ensure_guest_ipv4_route"):
            self.enterContext(patch.object(basaltwater, name))
        self.save = self.enterContext(patch.object(basaltwater, "save_setup_command"))
        self.remote = self.enterContext(patch.object(basaltwater, "run_remote_setup", return_value=0))
        self.provision_vm = self.enterContext(patch("lib.proxmox.vm.provision_vm"))
        self.provision_container = self.enterContext(patch("lib.proxmox.node.provision_container"))
        self.output = self.enterContext(patch("sys.stdout", new_callable=io.StringIO))

    def run_setup(self, *arguments):
        return basaltwater.run_setup_command(
            self.parser.parse_args(["setup", *arguments, "--timezone", "UTC"]))


class TestSetupHistory(SetupCommandCase):
    """The run is recorded with its timing and result, however it ends."""

    def test_finished_runs_save_a_checkpoint_then_the_result(self):
        for returncode in (0, 1):
            with self.subTest(returncode=returncode):
                self.save.reset_mock()
                self.remote.return_value = returncode
                self.assertEqual(self.run_setup("server_lite", "testhost", "testuser"), returncode)
                self.assert_recorded(success=returncode == 0)

    def test_unexpected_failure_still_saves_the_result(self):
        self.remote.side_effect = RuntimeError("boom")
        with self.assertRaisesRegex(RuntimeError, "boom"):
            self.run_setup("server_lite", "testhost", "testuser")
        self.assert_recorded(success=False)

    def test_dry_run_saves_nothing(self):
        self.assertEqual(self.run_setup("server_lite", "testhost", "testuser", "--dry-run"), 0)
        self.save.assert_not_called()

    def assert_recorded(self, *, success):
        checkpoint, result = self.save.call_args_list
        self.assertEqual(checkpoint.kwargs, {"operation": "setup", "checkpoint": True})
        _config, start_time, end_time, saved_success = result.args
        self.assertLessEqual(start_time, end_time)
        self.assertIs(saved_success, success)
        self.assertEqual(result.kwargs, {"operation": "setup"})


class TestRunRemoteSetupArgumentSecurity(unittest.TestCase):
    def setUp(self):
        sudo = patch("lib.setup_common.ensure_remote_sudo", return_value=True)
        sudo.start()
        self.addCleanup(sudo.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        payload_root = patch("lib.setup_payloads.PAYLOAD_ROOT", directory.name)
        payload_root.start()
        self.addCleanup(payload_root.stop)

    def test_copy_project_files_includes_runtime_packages(self):
        from lib import setup_common

        with (
            patch.object(setup_common.shutil, "copytree") as copytree,
            patch.object(setup_common.shutil, "copy2"),
            patch.object(setup_common, "write_setup_snapshot_metadata"),
        ):
            tmpdir = "/payload"
            setup_common.copy_project_files(tmpdir)
        copied_names = {os.path.basename(call.args[0]) for call in copytree.call_args_list}
        self.assertTrue({"plugins", "game"}.issubset(copied_names))

    def test_write_remote_args_file_uses_secure_json_file(self):
        from lib import setup_common

        with tempfile.TemporaryDirectory() as tmpdir:
            path = setup_common._write_remote_args_file(tmpdir, ["--credential", "mediauser", "supersecret"])

            with open(path, encoding="utf-8") as file_obj:
                self.assertEqual(file_obj.read().strip(), '["--credential", "mediauser", "supersecret"]')
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_remote_ssh_command_uses_args_file_without_inline_passwords(self):
        from lib import setup_common

        config = _make_config(
            host="example.com",
            share_credentials=[["mediauser", "supersecret"]],
        )
        with patch.object(setup_common, "copy_project_files"), \
             patch.object(setup_common, "prepare_deployments"), \
             patch.object(setup_common, "build_ssh_command", return_value=["ssh"]) as mock_build_ssh, \
             patch.object(setup_common, "run_streamed", return_value=0):
            result = setup_common.run_remote_setup(config)

        self.assertEqual(result, 0)
        remote_command = mock_build_ssh.call_args.kwargs["remote_command"]
        self.assertIn("-m lib.setup_payloads --timeout", remote_command)
        self.assertIn("exec 8</run/lock/basaltwater-setup-bootstrap.lock", remote_command)
        self.assertIn("flock --exclusive --nonblock --conflict-exit-code 75", remote_command)
        self.assertIn('acquire_setup_lock 8 "setup bootstrap"', remote_command)
        self.assertIn("acquire_setup_lock 9 setup", remote_command)
        self.assertIn("lock is busy. Wait for setup or maintenance to finish", remote_command)
        self.assertLess(remote_command.index("Unsafe setup lock"), remote_command.index("tar xzf"))
        self.assertNotIn("--verbose /run/lock/basaltwater-setup.lock", remote_command)
        self.assertNotIn("--upgrade-build-host", remote_command)
        self.assertNotIn("supersecret", remote_command)
        self.assertTrue(remote_command.startswith("timeout --signal=TERM --kill-after=10s 14400 "))

    def test_builder_setup_passes_upgrade_build_host_remotely_and_locally(self):
        from lib import setup_common

        config = _make_config(host="build.example.com", is_build_server=True)
        with patch.object(setup_common, "copy_project_files"), \
             patch.object(setup_common, "build_ssh_command", return_value=["ssh"]) as mock_build_ssh, \
             patch.object(setup_common, "run_streamed", return_value=0):
            self.assertEqual(setup_common.run_remote_setup(config), 0)
        self.assertIn("--upgrade-build-host", mock_build_ssh.call_args.kwargs["remote_command"])

        both = _make_config(
            host="build.example.com", is_build_server=True,
            enable_github_runner=True, ci_repository="owner/repo", ci_allowed_users=["alice"],
        )
        with patch.object(setup_common, "copy_project_files"), \
             patch.object(setup_common, "build_ssh_command", return_value=["ssh"]) as mock_build_ssh, \
             patch.object(setup_common, "run_streamed", return_value=0):
            self.assertEqual(setup_common.run_remote_setup(both), 0)
        remote_command = mock_build_ssh.call_args.kwargs["remote_command"]
        self.assertIn("--upgrade-build-host", remote_command)
        self.assertIn("--upgrade-github-runner", remote_command)

        local = _make_config(
            host="localhost", is_build_server=True,
            enable_github_runner=True, ci_repository="owner/repo", ci_allowed_users=["alice"],
        )
        with patch.object(setup_common, "copy_project_files"), \
             patch.object(setup_common.os, "geteuid", return_value=0), \
             patch.object(setup_common, "require_runtime_source"), \
             patch.object(setup_common, "_target_setup_lock"), \
             patch.object(setup_common, "move_payloads"), \
             patch.object(setup_common, "link_payloads"), \
             patch("lib.setup_upgrade.prepare_target_runtime") as prepare, \
             patch.object(setup_common, "run_streamed", return_value=0):
            self.assertEqual(setup_common.run_remote_setup(local), 0)
        self.assertEqual(
            prepare.call_args.kwargs,
            {"upgrade_github_runner": True, "upgrade_build_host": True},
        )

    def test_remote_setup_reports_silent_failure_and_relays_target_diagnostics(self):
        from lib import setup_common

        config = _make_config(host="example.com")
        for target_output, status in (("\n", 1), ("Error: target setup lock is busy.\n", 75)):
            def run(_command, *, on_output, **_kwargs):
                on_output(target_output)
                return status

            with self.subTest(status=status), \
                 patch.object(setup_common, "copy_project_files"), \
                 patch.object(setup_common, "build_ssh_command", return_value=["ssh"]), \
                 patch.object(setup_common, "run_streamed", side_effect=run), \
                 patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(setup_common.run_remote_setup(config), status)
                if status == 1:
                    self.assertIn("exited with status 1 without target output", output.getvalue())
                else:
                    self.assertEqual(output.getvalue(), target_output)

    def test_artifact_transport_omits_source_staging_and_deployment_archive(self):
        import io
        import tarfile
        from lib import setup_common

        config = _make_config(
            host="example.com", artifact_deployments=True,
            deploy_specs=[["app.example.com", "https://example.com/app.git"]],
        )
        with patch.object(setup_common, "copy_project_files"), \
             patch.object(setup_common, "prepare_deployments") as prepare, \
             patch.object(setup_common, "_write_remote_args_file", wraps=setup_common._write_remote_args_file) as write_args, \
             patch.object(setup_common, "build_ssh_command", return_value=["ssh"]), \
             patch.object(setup_common, "run_streamed", return_value=0) as stream:
            self.assertEqual(setup_common.run_remote_setup(config), 0)
        prepare.assert_not_called()
        with tarfile.open(fileobj=io.BytesIO(stream.call_args.kwargs["input_data"]), mode="r:gz") as archive:
            self.assertFalse(any(name.startswith("./deployments") for name in archive.getnames()))
        self.assertIn("--artifact-deployments", write_args.call_args.args[1])

    def test_artifact_transport_dry_run_reports_reconcile_without_source_preflight(self):
        import io
        from lib import setup_common

        config = _make_config(
            host="example.com", artifact_deployments=True, dry_run=True,
            deploy_specs=[["app.example.com", "https://example.com/app.git"]],
        )
        with patch.object(setup_common, "copy_project_files"), \
             patch.object(setup_common, "prepare_deployments") as prepare, \
             patch.object(setup_common, "run_streamed") as stream, \
             patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(setup_common.run_remote_setup(config), 0)
        self.assertIn("Reconcile retained target artifacts", output.getvalue())
        prepare.assert_not_called()
        stream.assert_not_called()

    def test_overlapping_same_target_setup_is_rejected_before_staging(self):
        from lib import setup_common
        from lib.concurrency import resource_lock

        config = _make_config(host="example.com")
        with resource_lock("setup-target", "example.com"):
            with patch.object(setup_common, "copy_project_files") as copy_files:
                result = setup_common.run_remote_setup(config)

        self.assertEqual(result, 1)
        copy_files.assert_not_called()

    def test_local_target_aliases_share_one_setup_lock(self):
        from lib import setup_common
        from lib.concurrency import resource_lock

        config = _make_config(host="127.0.0.1")
        with resource_lock("setup-target", "local"):
            with patch.object(setup_common, "copy_project_files") as copy_files:
                result = setup_common.run_remote_setup(config)

        self.assertEqual(result, 1)
        copy_files.assert_not_called()

    def test_remote_ssh_command_preserves_state_before_replacing_runtime(self):
        from lib import setup_common

        config = _make_config(host="example.com")
        with patch.object(setup_common, "copy_project_files"), \
             patch.object(setup_common, "prepare_deployments"), \
             patch.object(setup_common, "build_ssh_command", return_value=["ssh"]) as mock_build_ssh, \
             patch.object(setup_common, "run_streamed", return_value=0):
            result = setup_common.run_remote_setup(config)

        self.assertEqual(result, 0)
        remote_command = mock_build_ssh.call_args.kwargs["remote_command"]
        self.assertIn("mktemp -d /opt/.basaltwater-stage.XXXXXX", remote_command)
        self.assertNotIn("rm -rf /opt/basaltwater", remote_command)
        self.assertIn("lib.setup_upgrade --username", remote_command)
        self.assertLess(remote_command.index("tar xzf -"), remote_command.index("lib.setup_upgrade"))
        self.assertLess(remote_command.index("lib.setup_upgrade"), remote_command.index("lib.setup_payloads"))
        self.assertIn("basaltwater-setup-bootstrap.lock", remote_command)
        self.assertIn("pipefail", remote_command)

    def test_remote_setup_finishes_verified_network_transition_after_ssh_exits(self):
        from lib import setup_common

        config = _make_config(
            host="192.168.10.20",
            static_ipv4="192.168.10.21/24",
            activate_network=True,
        )
        with patch.object(setup_common, "copy_project_files"), \
             patch.object(setup_common, "build_ssh_command", return_value=["ssh"]), \
             patch.object(setup_common, "finish_network_transition", return_value=0) as mock_finish, \
             patch.object(setup_common, "run_streamed", return_value=0):
            result = setup_common.run_remote_setup(config)

        self.assertEqual(result, 0)
        mock_finish.assert_called_once_with(config, 0)

    def test_hosted_vm_nopasswd_still_uses_retained_root_ssh(self):
        from lib import setup_common

        config = _make_config(
            host="192.168.10.20",
            username="agent",
            machine_type="vm",
            hosted_node="pve1",
            nopasswd=True,
        )
        with patch.object(setup_common, "copy_project_files"), \
             patch.object(setup_common, "build_ssh_command", return_value=["ssh"]) as mock_build, \
             patch.object(setup_common, "run_streamed", return_value=0):
            result = setup_common.run_remote_setup(config)

        self.assertEqual(result, 0)
        self.assertEqual(mock_build.call_args.args[1], "root")
        self.assertEqual(
            mock_build.call_args.kwargs["batch_mode"],
            not sys.stdin.isatty(),
        )
        remote_command = mock_build.call_args.kwargs["remote_command"]
        self.assertIn("lib.setup_upgrade --username agent", remote_command)
        self.assertIn('tar xzf - -C "$basaltwater_stage"', remote_command)
        self.assertIn("python3 -E -s -B -u -m lib.setup_payloads", remote_command)
        self.assertNotIn("sudo -n", remote_command)

    def test_hosted_vm_without_nopasswd_uses_retained_root_ssh(self):
        from lib import setup_common

        config = _make_config(
            host="192.168.10.20",
            username="agent",
            machine_type="vm",
            hosted_node="pve1",
        )
        with patch.object(setup_common, "copy_project_files"), \
             patch.object(setup_common, "build_ssh_command", return_value=["ssh"]) as mock_build, \
             patch.object(setup_common, "run_streamed", return_value=0):
            result = setup_common.run_remote_setup(config)

        self.assertEqual(result, 0)
        self.assertEqual(mock_build.call_args.args[1], "root")
        remote_command = mock_build.call_args.kwargs["remote_command"]
        self.assertIn("lib.setup_upgrade --username agent", remote_command)
        self.assertIn("python3 -E -s -B -u -m lib.setup_payloads", remote_command)
        self.assertNotIn("sudo -n", remote_command)

    def test_adopts_only_a_controller_verified_replacement_host(self):
        from lib import setup_common

        saved_config = _make_config(
            host="192.168.10.20",
            static_ipv4="192.168.10.21/24",
            activate_network=True,
        )
        runtime_config = _make_config(
            host="192.168.10.21",
            static_ipv4="192.168.10.21/24",
            activate_network=True,
        )

        previous = setup_common.adopt_verified_network_host(
            saved_config,
            runtime_config,
            "192.168.10.20",
        )

        self.assertEqual(previous, "192.168.10.20")
        self.assertEqual(saved_config.host, "192.168.10.21")
        self.assertFalse(saved_config.activate_network)

    def test_local_install_dir_is_traversable_after_copy(self):
        from lib import setup_common

        config = _make_config(host="localhost")
        with tempfile.TemporaryDirectory() as temp_dir:
            # Setup treats the folder two levels up as the system root.
            install_dir = os.path.join(temp_dir, "opt", "basaltwater")
            state_dir = os.path.join(temp_dir, "state")
            with patch.object(setup_common, "REMOTE_INSTALL_DIR", install_dir), \
                 patch.object(setup_common, "PERSISTENT_STATE_DIR", state_dir), \
                 patch.object(setup_common, "copy_project_files"), \
                 patch.object(setup_common.os, "geteuid", return_value=0), \
                 patch.object(setup_common, "require_runtime_source"), \
                 patch("lib.runtime_source.require_source_parent"), \
                 patch.object(setup_common, "_target_setup_lock"), \
                 patch.object(setup_common, "run_streamed", return_value=0) as mock_stream:
                result = setup_common.run_remote_setup(config)

            self.assertEqual(result, 0)
            self.assertEqual(os.stat(install_dir).st_mode & 0o777, 0o755)
            self.assertEqual(mock_stream.call_args.args[0][1:4], ["-I", "-B", "-u"])
            self.assertEqual(mock_stream.call_args.kwargs["timeout"], 14400)

    def test_local_setup_preserves_managed_git_worktree(self):
        from lib import setup_common

        with tempfile.TemporaryDirectory() as temp_dir:
            managed_dir = os.path.join(temp_dir, "basaltwater")
            state_dir = os.path.join(temp_dir, "state")
            os.mkdir(managed_dir, 0o755)
            os.mkdir(os.path.join(managed_dir, ".git"), 0o755)
            keep = os.path.join(managed_dir, "keep-me")
            with open(keep, "w", encoding="utf-8") as file_obj:
                file_obj.write("managed")
            os.chmod(keep, 0o644)

            build_dir = os.path.join(temp_dir, "build")
            os.makedirs(os.path.join(build_dir, "deployments"))
            with open(os.path.join(build_dir, "deployments", "repo"), "w", encoding="utf-8") as file_obj:
                file_obj.write("payload")
            with open(os.path.join(build_dir, setup_common.REMOTE_ARGS_FILENAME), "w", encoding="utf-8") as file_obj:
                file_obj.write("[]")

            with patch.object(setup_common, "SCRIPT_DIR", os.path.join(managed_dir, "lib")), \
                 patch.object(setup_common, "REMOTE_INSTALL_DIR", managed_dir), \
                 patch.object(setup_common, "PERSISTENT_STATE_DIR", state_dir):
                setup_common._activate_local_runtime(build_dir)

            self.assertTrue(os.path.isdir(os.path.join(managed_dir, ".git")))
            self.assertTrue(os.path.isfile(os.path.join(managed_dir, "keep-me")))
            self.assertTrue(os.path.isfile(os.path.join(managed_dir, "deployments", "repo")))
            self.assertTrue(os.path.isfile(os.path.join(managed_dir, setup_common.REMOTE_ARGS_FILENAME)))
            self.assertTrue(os.path.islink(os.path.join(managed_dir, "state")))

    def test_local_runtime_refuses_retired_state_before_replacing_source_tree(self):
        from lib import setup_common

        with tempfile.TemporaryDirectory() as temp_dir:
            install_dir = os.path.join(temp_dir, "basaltwater")
            old_state = os.path.join(install_dir, "state")
            state_dir = os.path.join(temp_dir, "persistent-state")
            build_dir = os.path.join(temp_dir, "build")
            os.mkdir(install_dir, 0o755)
            os.mkdir(old_state, 0o700)
            os.makedirs(build_dir)
            marker = os.path.join(old_state, "setup-operation.json")
            with open(marker, "w", encoding="utf-8") as stream:
                stream.write('{"status":"recovery_required"}')
            with patch.object(setup_common, "REMOTE_INSTALL_DIR", install_dir), \
                 patch.object(setup_common, "PERSISTENT_STATE_DIR", state_dir):
                with self.assertRaisesRegex(RuntimeError, "intermediate version"):
                    setup_common._activate_local_runtime(build_dir)
            with open(marker, encoding="utf-8") as stream:
                self.assertEqual(stream.read(), '{"status":"recovery_required"}')
            self.assertFalse(os.path.lexists(state_dir))
            self.assertFalse(os.path.islink(old_state))

    def test_runtime_activation_quarantines_writable_code_even_when_publication_fails(self):
        from lib import setup_common

        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            runtime = base / "basaltwater"
            build = base / "staged"
            state = base / "durable-state"
            for directory in (runtime / "lib", build, state):
                directory.mkdir(mode=0o755, parents=True)
            (runtime / "lib").chmod(0o775)
            (runtime / "lib/module.py").write_text("# previous source", encoding="utf-8")
            (runtime / "deployments").mkdir()
            (runtime / "deployments/app").write_text("legacy data")
            (build / "basaltwater.py").write_text("# new source", encoding="utf-8")
            (build / "basaltwater.py").chmod(0o644)
            (state / "setup.json").write_text("saved", encoding="utf-8")
            rename = os.rename

            def interrupt(source, destination):
                if destination == str(runtime):
                    raise OSError("publication interrupted")
                rename(source, destination)

            with patch.object(setup_common, "REMOTE_INSTALL_DIR", str(runtime)), \
                    patch.object(setup_common, "PERSISTENT_STATE_DIR", str(state)), \
                    patch.object(setup_common.os, "rename", side_effect=interrupt):
                with self.assertRaisesRegex(OSError, "publication interrupted"):
                    setup_common._activate_local_runtime(str(build))

            quarantine, = base.glob(".basaltwater-quarantine-*")
            self.assertEqual(quarantine.stat().st_mode & 0o777, 0o700)
            self.assertTrue((quarantine / "source/lib/module.py").is_file())
            self.assertEqual((quarantine / "source/deployments/app").read_text(), "legacy data")
            self.assertFalse(runtime.exists())
            self.assertEqual((state / "setup.json").read_text(), "saved")

    def test_local_runtime_refuses_unexpected_state_link(self):
        from lib import setup_common

        with tempfile.TemporaryDirectory() as temp_dir:
            install_dir = os.path.join(temp_dir, "basaltwater")
            build_dir = os.path.join(temp_dir, "build")
            os.mkdir(install_dir, 0o755)
            os.mkdir(build_dir)
            os.symlink(os.path.join(temp_dir, "other-state"), os.path.join(install_dir, "state"))
            with patch.object(setup_common, "REMOTE_INSTALL_DIR", install_dir), \
                 patch.object(setup_common, "PERSISTENT_STATE_DIR", os.path.join(temp_dir, "state")):
                with self.assertRaisesRegex(RuntimeError, "intermediate version"):
                    setup_common._activate_local_runtime(build_dir)
            self.assertEqual(os.readlink(os.path.join(install_dir, "state")),
                             os.path.join(temp_dir, "other-state"))

    def test_local_runtime_preserves_new_durable_operation_marker(self):
        from lib import setup_common

        with tempfile.TemporaryDirectory() as temp_dir:
            install_dir = os.path.join(temp_dir, "basaltwater")
            persistent_state_dir = os.path.join(temp_dir, "persistent-state")
            build_dir = os.path.join(temp_dir, "build")
            os.mkdir(install_dir, 0o755)
            os.mkdir(persistent_state_dir, 0o700)
            os.makedirs(build_dir)
            os.symlink(
                persistent_state_dir,
                os.path.join(install_dir, "state"),
                target_is_directory=True,
            )
            operation_marker = os.path.join(
                persistent_state_dir,
                "setup-operation.json",
            )
            with open(operation_marker, "w", encoding="utf-8") as file_obj:
                file_obj.write('{"status":"recovery_required"}')

            with (
                patch.object(setup_common, "REMOTE_INSTALL_DIR", install_dir),
                patch.object(
                    setup_common,
                    "PERSISTENT_STATE_DIR",
                    persistent_state_dir,
                ),
            ):
                setup_common._activate_local_runtime(build_dir)

            self.assertTrue(os.path.isfile(operation_marker))
            self.assertFalse(
                os.path.exists(
                    os.path.join(
                        persistent_state_dir,
                        "setup-operation.pre-persistence.json",
                    )
                )
            )


class TestAgentCredentialStaging(unittest.TestCase):
    def test_active_github_auth_reads_keyring_token_through_gh(self):
        from lib import setup_common

        config = _make_config(
            agent_tools=["gh"],
            copy_agent_keys=True,
            git_access="read",
            git_auth_source="active",
        )
        with tempfile.TemporaryDirectory() as directory:
            home = os.path.join(directory, "home")
            payload_dir = os.path.join(directory, "payload")
            hosts_path = os.path.join(home, ".config", "gh", "hosts.yml")
            os.makedirs(os.path.dirname(hosts_path))
            with open(hosts_path, "w", encoding="utf-8") as file_obj:
                file_obj.write(
                    "github.com:\n"
                    "    user: octocat\n"
                    "    git_protocol: https\n"
                    "    users:\n"
                    "        another-user:\n"
                    "            oauth_token: inactive-token\n"
                )
            os.chmod(hosts_path, 0o600)
            result = type(
                "Completed",
                (),
                {"returncode": 0, "stdout": "keyring-token\n", "stderr": ""},
            )()

            with (
                patch.dict(os.environ, {"GH_TOKEN": "ambient-token", "GH_CONFIG_DIR": "/other", "SUDO_USER": ""}),
                patch("lib.setup_common.shutil.which", return_value="/usr/bin/gh"),
                patch("lib.setup_common.subprocess.run", return_value=result) as run,
            ):
                setup_common._stage_github_auth(config, payload_dir, home)

            payload_path = os.path.join(payload_dir, "secrets", "gh", "hosts.yml")
            with open(payload_path, encoding="utf-8") as file_obj:
                payload = file_obj.read()
            self.assertIn("keyring-token", payload)
            self.assertIn("user: octocat", payload)
            self.assertEqual(payload.count("oauth_token:"), 1)
            self.assertNotIn("inactive-token", payload)
            run.assert_called_once_with(
                ["/usr/bin/gh", "auth", "token", "--hostname", "github.com"],
                check=False,
                capture_output=True,
                text=True,
                timeout=20,
                env=run.call_args.kwargs["env"],
            )
            self.assertEqual(run.call_args.kwargs["env"]["HOME"], home)
            self.assertNotIn("GH_TOKEN", run.call_args.kwargs["env"])
            self.assertNotIn("GH_CONFIG_DIR", run.call_args.kwargs["env"])
            with self.assertRaisesRegex(ValueError, "no active oauth_token"):
                setup_common._github_auth_payload_from_file(hosts_path, "github.com")
            with open(hosts_path, encoding="utf-8") as stream:
                hosts_entry = stream.read()
            with open(hosts_path, "w", encoding="utf-8") as stream:
                stream.write(hosts_entry.replace("    git_protocol:", "    oauth_token: active-token\n    git_protocol:"))
            from_file = setup_common._github_auth_payload_from_file(hosts_path, "github.com").decode()
            self.assertIn("oauth_token: active-token", from_file)
            self.assertNotIn("inactive-token", from_file)

    def test_active_github_keyring_fallback_uses_the_controller_user(self):
        from lib import setup_common

        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"SUDO_USER": "operator"}), \
                patch.object(setup_common.os, "geteuid", return_value=0), patch.object(setup_common.subprocess, "run") as gh:
            with self.assertRaisesRegex(ValueError, "as the controller user without sudo"):
                setup_common._github_auth_payload_from_active(os.path.join(home, ".config", "gh", "hosts.yml"), "github.com")
        gh.assert_not_called()

    def test_active_github_auth_explains_missing_controller_gh(self):
        from lib import setup_common

        config = _make_config(
            agent_tools=["gh"],
            copy_agent_keys=True,
            git_access="read",
            git_auth_source="active",
        )
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {"SUDO_USER": ""}), patch("lib.setup_common.shutil.which", return_value=None):
                with self.assertRaisesRegex(ValueError, "gh is not installed"):
                    setup_common._stage_github_auth(
                        config,
                        os.path.join(directory, "payload"),
                        os.path.join(directory, "home"),
                    )

    def test_setup_does_not_stage_refreshable_github_login_from_hosts_or_keyring(self):
        from lib import setup_common

        config = _make_config(agent_tools=["gh"], git_access="read", git_auth_source="active")
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as payload, \
                patch.dict(os.environ, {"SUDO_USER": ""}):
            hosts = os.path.join(home, ".config", "gh", "hosts.yml")
            os.makedirs(os.path.dirname(hosts))
            with open(hosts, "w", encoding="utf-8") as stream:
                stream.write("github.com:\n    user: octocat\n    users:\n        octocat:\n"
                             "            refreshable_oauth_token: fixture-refresh-record\n")
            os.chmod(hosts, 0o600)
            with patch.object(setup_common.shutil, "which", return_value=None), patch.object(setup_common.subprocess, "run") as gh:
                for source in (None, hosts):
                    with self.subTest(source=source):
                        config.git_auth_file = source
                        with self.assertRaisesRegex(ValueError, "uses expiring credentials") as caught:
                            setup_common._stage_github_auth(config, payload, home)
                        self.assertNotIn("fixture-", str(caught.exception))
                gh.assert_not_called()
            os.unlink(hosts)
            config.git_auth_file = None
            diagnostic = "This token will expire, or may be revoked at any time as a result of an expected refresh."
            with patch.object(setup_common.shutil, "which", return_value="/usr/bin/gh"), \
                    patch.object(setup_common.subprocess, "run", return_value=subprocess.CompletedProcess(
                        [], 0, "fixture-token\n", diagnostic)), self.assertRaisesRegex(ValueError, "uses expiring credentials"):
                setup_common._stage_github_auth(config, payload, home)
            self.assertFalse(os.path.exists(os.path.join(payload, "secrets")))

    def test_github_agent_auth_file_accepts_one_line_token(self):
        from lib import setup_common

        config = _make_config(
            agent_tools=["gh"],
            copy_agent_keys=True,
            git_access="read",
            agent_auth_files=[],
        )
        with tempfile.TemporaryDirectory() as directory:
            token_path = os.path.join(directory, "github-token")
            with open(token_path, "w", encoding="utf-8") as file_obj:
                file_obj.write("per-vm-token\n")
            os.chmod(token_path, 0o600)
            config.agent_auth_files = [["gh", token_path]]
            payload_dir = os.path.join(directory, "payload")

            setup_common.prepare_agent_payload(config, payload_dir)

            with open(
                os.path.join(payload_dir, "secrets", "gh", "hosts.yml"),
                encoding="utf-8",
            ) as file_obj:
                self.assertIn("per-vm-token", file_obj.read())

    def test_login_does_not_require_controller_codex_credentials(self):
        from lib import setup_common

        config = _make_config(
            agent_tools=["codex"],
            copy_agent_keys=True,
            agent_auth_source="login",
        )
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(setup_common, "_local_user_home", return_value=directory):
                payload = os.path.join(directory, "payload")
                setup_common.prepare_agent_payload(config, payload)
                self.assertFalse(os.path.exists(os.path.join(payload, "secrets")))


class TestCloneRepository(unittest.TestCase):
    def test_artifact_prepare_deployments_is_noop_even_for_direct_callers(self):
        from lib import setup_common

        for dry_run in (False, True):
            with self.subTest(dry_run=dry_run), tempfile.TemporaryDirectory() as directory:
                config = _make_config(
                    artifact_deployments=True, dry_run=dry_run,
                    deploy_specs=[["app.example.com", "https://example.com/app.git"]],
                )
                with patch.object(setup_common, "clone_repository") as clone, \
                     patch("lib.project_manifest.load_manifest") as manifest, \
                     patch("lib.project_manifest.collect_public_udp") as udp:
                    setup_common.prepare_deployments(config, directory)
                self.assertEqual(os.listdir(directory), [])
                for forbidden in (clone, manifest, udp):
                    forbidden.assert_not_called()

    def test_ordinary_prepare_deployments_still_stages_source_and_commit(self):
        from lib import setup_common

        config = _make_config(deploy_specs=[["app.example.com", "https://example.com/app.git"]])
        with tempfile.TemporaryDirectory() as directory:
            checkout = os.path.join(directory, "app")
            os.mkdir(checkout)
            with patch.object(setup_common, "clone_repository", return_value=(checkout, "abc123")) as clone, \
                 patch("lib.project_manifest.collect_public_udp") as udp:
                setup_common.prepare_deployments(config, directory)
            clone.assert_called_once_with("https://example.com/app.git", directory,
                                          cache_dir=setup_common.GIT_CACHE_DIR, dry_run=False)
            with open(os.path.join(directory, "app.commit"), encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "abc123")
            udp.assert_called_once_with([("app.example.com", None)])

    def test_dry_run_clones_into_disposable_staging_for_preflight(self):
        from lib import setup_common
        from lib.deploy_utils import repository_stage_name

        with tempfile.TemporaryDirectory() as tmpdir:
            work_dir = os.path.join(tmpdir, "work")
            os.makedirs(work_dir)
            clone_path = os.path.join(work_dir, repository_stage_name("https://git.example.com/repo.git"))

            def clone_result(command, **_kwargs):
                os.makedirs(clone_path)
                return MagicMock(returncode=0, stdout="", stderr="")

            with patch("subprocess.run", side_effect=clone_result) as mock_run, \
                 patch("lib.deploy_utils.get_git_commit_hash", return_value="abc123"):
                result = setup_common.clone_repository(
                    "https://git.example.com/repo.git",
                    work_dir,
                    cache_dir=os.path.join(tmpdir, "cache"),
                    dry_run=True,
                )

        self.assertEqual(result, (clone_path, "abc123"))
        self.assertEqual(
            mock_run.call_args.args[0],
            [
                "git",
                "clone",
                "--depth",
                "1",
                "--",
                "https://git.example.com/repo.git",
                clone_path,
            ],
        )

    def test_repository_name_cannot_escape_work_directory(self):
        from lib import setup_common

        with tempfile.TemporaryDirectory() as tmpdir:
            work_dir = os.path.join(tmpdir, "work")
            os.makedirs(work_dir)
            sentinel = os.path.join(tmpdir, "sentinel")
            with open(sentinel, "w", encoding="utf-8") as file_obj:
                file_obj.write("keep")

            for git_url in (
                "https://git.example.com/.",
                "https://git.example.com/..",
            ):
                with self.subTest(git_url=git_url):
                    self.assertIsNone(setup_common.clone_repository(git_url, work_dir))

            with open(sentinel, encoding="utf-8") as file_obj:
                self.assertEqual(file_obj.read(), "keep")

    def test_existing_cache_is_cleaned_after_reset(self):
        from lib import setup_common
        from lib.deploy_utils import repository_stage_name

        with tempfile.TemporaryDirectory() as tmpdir:
            cache_dir = os.path.join(tmpdir, "cache")
            work_dir = os.path.join(tmpdir, "work")
            git_url = "https://git.example.com/repo.git"
            cache_digest = hashlib.sha256(git_url.encode("utf-8")).hexdigest()[:16]
            cache_repo = os.path.join(cache_dir, f"repo-{cache_digest}")
            os.makedirs(cache_repo)
            os.makedirs(work_dir)
            with open(os.path.join(cache_repo, "index.html"), "w", encoding="utf-8") as file_obj:
                file_obj.write("ok")

            run_results = [
                MagicMock(returncode=0),
                MagicMock(returncode=0),
                MagicMock(returncode=0),
                MagicMock(returncode=0),
                MagicMock(returncode=0),
                MagicMock(returncode=0),
            ]

            with patch("subprocess.run", side_effect=run_results) as mock_run, \
                 patch.object(setup_common, "resource_lock"), \
                 patch.object(setup_common.shutil, "copytree") as copytree, \
                 patch("lib.deploy_utils.get_git_commit_hash", return_value="abc123"):
                result = setup_common.clone_repository(
                    git_url,
                    work_dir,
                    cache_dir=cache_dir,
                )

        self.assertEqual(result, (os.path.join(work_dir, repository_stage_name(git_url)), "abc123"))
        commands = [call.args[0] for call in mock_run.call_args_list]
        self.assertEqual(commands[1], ["git", "-C", cache_repo, "remote", "set-head", "origin", "--auto"])
        self.assertIn(["git", "-C", cache_repo, "reset", "--hard", "refs/remotes/origin/HEAD"], commands)
        self.assertIn(["git", "-C", cache_repo, "clean", "-fdx"], commands)
        self.assertLess(
            commands.index(["git", "-C", cache_repo, "reset", "--hard", "refs/remotes/origin/HEAD"]),
            commands.index(["git", "-C", cache_repo, "clean", "-fdx"]),
        )
        foreground = ["-c", "maintenance.autoDetach=false", "-c", "gc.autoDetach=false"]
        self.assertEqual(commands[0], ["git", *foreground, "-C", cache_repo, "fetch", "--all"])
        clone_path = result[0]
        self.assertEqual(commands[-2], ["git", *foreground, "clone", "--no-local", "--", cache_repo, clone_path])
        self.assertEqual(commands[-1], ["git", "-C", clone_path, "remote", "set-url", "origin", git_url])
        copytree.assert_not_called()

    def test_cache_path_distinguishes_same_named_repositories(self):
        from lib.setup_common import _repository_cache_path

        first = _repository_cache_path(
            "/cache",
            "https://github.com/one/repo.git",
            "repo",
        )
        second = _repository_cache_path(
            "/cache",
            "https://github.com/two/repo.git",
            "repo",
        )

        self.assertNotEqual(first, second)
        self.assertTrue(first.startswith("/cache/repo-"))
        self.assertTrue(second.startswith("/cache/repo-"))

class TestSetupValidationOrder(SetupCommandCase):
    """Reject settings on the controller before anything is created or staged."""

    def test_feature_settings_stop_setup_before_provisioning(self):
        cases = (
            (["--claude", "--browser-automation", "playwright"], "--browser-automation requires --agent-tool"),
            (["--claude", "--agent-auth", "login"], "--agent-auth login requires --agent-tool codex"),
        )
        for options, message in cases:
            with self.subTest(options=options):
                self.assertEqual(self.run_setup(
                    "server_dev", "10.0.0.50", "testuser", "--provision-on", "10.0.0.1", "--machine", "vm",
                    "--key", self.key, "--memory", "2G", "--storage", "root", "local-lvm", "10G", *options,
                ), 1)
                self.assertIn(message, self.output.getvalue())
        self.provision_vm.assert_not_called()
        self.remote.assert_not_called()
        self.save.assert_not_called()

    def test_every_controller_path_checks_network_services_and_the_approval_panel(self):
        from lib import setup_common

        panel_password_only = _make_config()
        panel_password_only.privilege_broker_auth = "operator:hash"
        for config, message in (
            (_make_config(headscale=True, headscale_domain="control.example.com",
                          headscale_base_domain="mesh.example.net", headscale_public_ipv4="192.0.2.10",
                          enable_cloudflare=True), "Headscale requires direct HTTPS ingress"),
            (panel_password_only, "requires a standalone --approval-panel"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                setup_common.prepare_validated_runtime_config(config)


class TestExpandRemoteArgs(unittest.TestCase):
    def test_expand_remote_args_preserves_quoted_values(self):
        from lib.setup_common import _expand_remote_args

        expanded = _expand_remote_args([
            "--timezone 'America/New_York'",
            "--mount-smb /mnt/share 1.2.3.4 'user:secret phrase' docs /",
        ])

        self.assertEqual(
            expanded,
            [
                "--timezone",
                "America/New_York",
                "--mount-smb",
                "/mnt/share",
                "1.2.3.4",
                "user:secret phrase",
                "docs",
                "/",
            ],
        )


class TestHostedProvisioningDispatch(SetupCommandCase):
    """Create the guest first, then configure it with the resolved settings."""

    def run_hosted(self, system_type, *options, node="10.0.0.1"):
        return self.run_setup(
            system_type, "10.0.0.50", "testuser", "--provision-on", node, "--memory", "2G", *options)

    def test_hosted_vm_setup_dispatches_to_provision_vm(self):
        image = "local:import/debian-12-generic-amd64.qcow2"
        self.assertEqual(self.run_hosted(
            "server_web", "--machine", "vm", "--key", self.key,
            "--storage", "root", "local-lvm", "10G", "--image", image,
        ), 0, self.output.getvalue())
        self.provision_vm.assert_called_once()
        self.assertEqual(self.provision_vm.call_args.kwargs["image"], image)
        self.assertEqual(self.remote.call_args.args[0].host, "10.0.0.50")

    def test_hosted_vm_refuses_data_disk_adoption_when_vm_exists(self):
        from lib.proxmox.vm import VMAlreadyExists

        self.provision_vm.side_effect = VMAlreadyExists()
        self.assertEqual(self.run_hosted(
            "server_web", "--machine", "vm", "--key", self.key,
            "--storage", "root", "local-lvm", "10G", "--storage", "git-data", "bulk-lvm", "64G",
            "--storage-mount", "git-data", "/srv/gogs",
        ), 1)
        self.provision_vm.assert_called_once()
        self.remote.assert_not_called()
        self.assertIn("refusing to adopt disks", self.output.getvalue())

    def test_hosted_lxc_setup_dispatches_to_provision_container(self):
        self.assertEqual(self.run_hosted(
            "server_lite", "--machine", "unprivileged", "--key", self.key,
            "--storage", "root", "local-lvm", "10G", "--storage", "template", "local",
        ), 0, self.output.getvalue())
        self.provision_container.assert_called_once()
        self.provision_vm.assert_not_called()
        self.remote.assert_called_once()

    def test_hosted_vm_setup_expands_saved_host_defaults(self):
        add_proxmox_host(ProxmoxHost(
            name="pve1", address="10.0.0.1", ssh_key=self.key,
            facts=ProxmoxHostFacts(default_root_storage="local-lvm", default_bridge="vmbr0"),
        ), self.workspace)
        with patch("lib.setup_common.resolve_guest_ssh_key", return_value=None):
            self.assertEqual(self.run_hosted(
                "server_web", "--machine", "vm", "--storage", "root", "10G", node="pve1",
            ), 0, self.output.getvalue())
        config = self.provision_vm.call_args.args[0]
        self.assertEqual(config.hosted_node, "10.0.0.1")
        self.assertEqual(config.hosted_key, self.key)
        self.assertEqual(config.ssh_key, self.key)
        self.assertEqual(config.hosted_bridge, "vmbr0")
        self.assertEqual(config.container_storage, [["root", "local-lvm", "10G"]])

    def test_hosted_vm_setup_uses_implicit_guest_ssh_key(self):
        from lib import setup_common

        config = _make_config(
            host="10.0.0.50",
            machine_type="vm",
            hosted_node="10.0.0.1",
            hosted_key=None,
            container_memory="2G",
            container_storage=[["root", "local-lvm", "10G"]],
        )

        with patch.object(
            setup_common,
            "resolve_guest_ssh_key",
            return_value="/home/test/.ssh/id_ed25519",
        ) as mock_resolve:
            setup_common._apply_hosted_proxmox_defaults(config, None)

        self.assertEqual(config.ssh_key, "/home/test/.ssh/id_ed25519")
        self.assertIsNone(config.hosted_key)
        mock_resolve.assert_called_once_with(
            None,
            home=setup_common._local_user_home(),
        )

    def test_registered_host_key_can_be_used_for_guest(self):
        from lib import setup_common

        with tempfile.TemporaryDirectory() as workspace:
            add_proxmox_host(
                ProxmoxHost(
                    name="pve1",
                    address="10.0.0.1",
                    ssh_key="/keys/proxmox",
                ),
                workspace,
            )
            config = _make_config(
                host="10.0.0.50",
                hosted_node="pve1",
                container_storage=[["root", "10G"]],
            )

            with patch.object(
                setup_common,
                "resolve_guest_ssh_key",
                return_value=None,
            ) as mock_resolve:
                setup_common._apply_hosted_proxmox_defaults(config, workspace)

        self.assertEqual(config.ssh_key, "/keys/proxmox")
        mock_resolve.assert_called_once_with(
            "/keys/proxmox",
            home=setup_common._local_user_home(),
        )

    def test_hosted_setup_preserves_explicit_guest_ssh_key(self):
        from lib import setup_common

        with tempfile.TemporaryDirectory() as workspace:
            add_proxmox_host(
                ProxmoxHost(
                    name="pve1",
                    address="10.0.0.1",
                    ssh_key="/keys/proxmox",
                ),
                workspace,
            )
            config = _make_config(
                host="10.0.0.50",
                hosted_node="pve1",
                hosted_key=None,
                ssh_key="/keys/agent-vm",
                container_storage=[["root", "10G"]],
            )

            setup_common._apply_hosted_proxmox_defaults(config, workspace)

        self.assertEqual(config.hosted_key, "/keys/proxmox")
        self.assertEqual(config.ssh_key, "/keys/agent-vm")

    def test_unregistered_node_defaults_to_guest_ssh_key(self):
        from lib import setup_common

        config = _make_config(
            host="10.0.0.50",
            hosted_node="10.0.0.1",
            ssh_key="/keys/shared",
            container_storage=[["root", "10G"]],
        )

        setup_common._apply_hosted_proxmox_defaults(config, None)

        self.assertEqual(config.hosted_key, "/keys/shared")

    def test_hosted_lxc_setup_expands_saved_template_storage(self):
        add_proxmox_host(ProxmoxHost(
            name="pve1", address="10.0.0.1", default_storage="local-lvm",
            facts=ProxmoxHostFacts(default_template_storage="local"),
        ), self.workspace)
        self.assertEqual(self.run_hosted(
            "server_lite", "--machine", "unprivileged", "--key", self.key,
            "--storage", "root", "host", "10G", "--storage", "template", node="pve1",
        ), 0, self.output.getvalue())
        self.assertEqual(
            self.provision_container.call_args.args[0].container_storage,
            [["root", "local-lvm", "10G"], ["template", "local"]],
        )

    def test_hosted_setup_expands_unregistered_storage_shorthand_to_auto(self):
        from lib import setup_common

        with tempfile.TemporaryDirectory() as workspace:
            config = _make_config(
                host="10.0.0.50",
                hosted_node="10.0.0.1",
                container_storage=[["root", "10G"], ["template"]],
            )

            setup_common._apply_hosted_proxmox_defaults(config, workspace)

        self.assertEqual(config.hosted_node, "10.0.0.1")
        self.assertEqual(
            config.container_storage,
            [["root", "auto", "10G"], ["template", "auto"]],
        )

    def test_provisioned_bare_ipv4_defaults_to_slash_24(self):
        from lib import setup_common

        config = _make_config(
            host="10.0.0.50",
            hosted_node="10.0.0.1",
        )

        setup_common._apply_hosted_proxmox_defaults(config, None)

        self.assertEqual(config.host, "10.0.0.50")
        self.assertEqual(config.static_ipv4, "10.0.0.50/24")

    def test_provisioned_cidr_moves_prefix_into_static_network_config(self):
        from lib import setup_common

        config = _make_config(
            host="10.0.0.50/20",
            hosted_node="10.0.0.1",
        )

        setup_common._apply_hosted_proxmox_defaults(config, None)

        self.assertEqual(config.host, "10.0.0.50")
        self.assertEqual(config.static_ipv4, "10.0.0.50/20")

    def test_provisioned_hostname_without_an_address_is_rejected(self):
        from lib import setup_common

        config = _make_config(
            host="guest.example.test",
            hosted_node="10.0.0.1",
        )

        with self.assertRaisesRegex(ValueError, "requires an IPv4 target"):
            setup_common._apply_hosted_proxmox_defaults(config, None)

    def test_server_proxmox_setup_registers_host(self):
        from lib import setup_common

        with tempfile.TemporaryDirectory() as workspace:
            config = _make_config(
                system_type="server_proxmox",
                host="10.0.0.10",
                ssh_key="/keys/proxmox",
                friendly_name="pve1",
            )

            setup_common.register_proxmox_setup_host(config, workspace)

            registered = setup_common.find_proxmox_host("pve1", workspace)

        self.assertIsNotNone(registered)
        assert registered is not None
        self.assertEqual(registered.address, "10.0.0.10")
        self.assertEqual(registered.user, "root")
        self.assertEqual(registered.ssh_key, "/keys/proxmox")


if __name__ == '__main__':
    unittest.main()
