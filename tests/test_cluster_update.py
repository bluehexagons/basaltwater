"""Tests for rolling cluster updates."""

from __future__ import annotations

import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from lib.cluster_update import run_cluster_update
from lib import cluster_update
from lib.cache import save_setup_command
from lib.config import SetupConfig
from lib.debian_rolling_update import DEBIAN_UPDATE_BLOCKED, debian_update_command
from lib.proxmox.ha import HAMaintenanceState
from lib.proxmox.maintenance import ProxmoxMaintenanceReport
from lib.proxmox.manage import ContainerInfo


def _config(host: str, system_type: str = "server_proxmox") -> SetupConfig:
    return SetupConfig(
        host=host,
        username="admin",
        system_type=system_type,
    )


def _maintenance_report(
    *,
    reboot_required: bool = False,
    running_guests: list[ContainerInfo] | None = None,
    errors: list[str] | None = None,
) -> ProxmoxMaintenanceReport:
    return ProxmoxMaintenanceReport(
        host_name="pve",
        address="10.0.0.10",
        node_name="pve",
        clustered=False,
        reboot_required=reboot_required,
        running_guests=list(running_guests or []),
        errors=list(errors or []),
    )


class TestClusterUpdate(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = temp.name
        env = patch.dict(os.environ, {"BASALTWATER_WORKSPACE": temp.name})
        env.start()
        self.addCleanup(env.stop)
        policy = patch("lib.cluster_update._rolling_policy")
        policy.start()
        self.addCleanup(policy.stop)

    def test_managed_guest_ssh_uses_workspace_pin(self) -> None:
        config = _config("192.0.2.20", "server_dev")
        config.hosted_node = "pve1"
        with patch("lib.cluster_update.workspace_pinned_ssh", return_value=nullcontext()) as pin, \
             patch("lib.cluster_update.run", return_value=subprocess.CompletedProcess([], 0)):
            cluster_update._ssh_result(config, "true")
        pin.assert_called_once_with("192.0.2.20")

    def test_resolves_unique_remote_batch_before_any_probes(self):
        for host in ("node.example", "other.example"):
            config = _config(host)
            config.tags = ["fleet"]
            save_setup_command(config)
        with patch.object(cluster_update, "_preflight") as probe, \
                patch.object(cluster_update, "prepare_validated_runtime_config") as prepare, \
                patch("basaltwater._execute_patch_config") as apply, redirect_stdout(io.StringIO()) as output:
            self.assertEqual(run_cluster_update(["node.example", "fleet"]), 1)
            self.assertIn("Ambiguous saved setup", output.getvalue())
            with self.assertRaisesRegex(ValueError, "distinct hosts"):
                run_cluster_update(["NODE.EXAMPLE", "node.example."])
            for local in ("LOCALHOST.", "127.0.0.2", "127.1", "0.0.0.0", "::ffff:127.0.0.1"):
                with self.subTest(local=local), patch.object(cluster_update, "load_setup_command", return_value=_config(local)):
                    self.assertEqual(run_cluster_update(["alias"]), 1)
        prepare.assert_not_called()
        probe.assert_not_called()
        apply.assert_not_called()
        self.assertFalse((Path(self.workspace) / "cluster-update.json").exists())

    def test_proxmox_release_preflight_checks_candidate(self) -> None:
        self.assertIn("    check_proxmox_upgrade_candidate()", cluster_update._PROXMOX_RELEASE_CHECK)

    def test_proxmox_release_check_identifies_another_version(self) -> None:
        with patch.object(sys, "path", sys.path[:]), patch.dict(sys.modules, {"lib.proxmox.preflight": None}), \
             self.assertRaises(SystemExit) as stopped:
            exec(cluster_update._PROXMOX_RELEASE_CHECK, {})
        self.assertEqual(stopped.exception.code, os.EX_UNAVAILABLE)

    def test_dry_run_reports_cached_package_versions_without_checkpointing(self) -> None:
        configs = {"pve1": _config("192.0.2.10"), "pve2": _config("192.0.2.11")}
        with patch("lib.cluster_update.load_setup_command", side_effect=lambda target, **_: configs.get(target)), \
             patch("lib.cluster_update.prepare_validated_runtime_config"), \
             patch("lib.cluster_update._maintenance_report", return_value=_maintenance_report()), \
             patch("lib.cluster_update._ssh_result", side_effect=[
                 subprocess.CompletedProcess([], 0, "pve-manager:\n  Installed: 9.2.33\n  Candidate: 9.3.1\n"),
                 subprocess.CompletedProcess([], 0, "pve-manager:\n  Installed: 9.3.1\n  Candidate: (none)\n"),
             ]) as ssh, \
             patch("basaltwater._execute_patch_config", return_value=0) as execute:
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(run_cluster_update(list(configs), dry_run=True), 0)
        self.assertIn("installed 9.2.33, candidate 9.3.1", output.getvalue())
        self.assertIn("installed 9.3.1, candidate unavailable", output.getvalue())
        self.assertEqual(len(ssh.call_args_list), 2)
        for call, config in zip(ssh.call_args_list, configs.values()):
            self.assertEqual(call.args[0], config)
            self.assertIn("apt-cache", call.args[1])
            self.assertTrue(call.args[1].endswith("policy pve-manager"))
        self.assertTrue(all(call.args[0].dry_run for call in execute.call_args_list))
        self.assertEqual(execute.call_count, 2)
        self.assertFalse(os.path.exists(os.path.join(self.workspace, "cluster-update.json")))

    def test_dry_run_still_reports_maintenance_blockers_if_package_probe_fails(self) -> None:
        with patch("lib.cluster_update.load_setup_command", return_value=_config("192.0.2.10")), \
             patch("lib.cluster_update.prepare_validated_runtime_config"), \
             patch("lib.cluster_update._maintenance_report",
                   return_value=_maintenance_report(errors=["Cluster is not quorate"])), \
             patch("lib.cluster_update._ssh_result", side_effect=TimeoutError), \
             patch("basaltwater._execute_patch_config") as execute:
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(run_cluster_update(["pve1"], dry_run=True), 1)
        self.assertIn("installed unavailable, candidate unavailable", output.getvalue())
        self.assertIn("Cluster is not quorate", output.getvalue())
        execute.assert_not_called()

    @patch("lib.cluster_update._maintenance_report", return_value=_maintenance_report())
    @patch("lib.cluster_update.prepare_validated_runtime_config")
    @patch("lib.cluster_update.load_setup_command")
    def test_preflight_failure_aborts_without_changes(
        self,
        mock_load_setup,
        mock_prepare,
        mock_maintenance,
    ) -> None:
        configs = {
            "pve1": _config("10.0.0.10"),
            "pve2": _config("10.0.0.11"),
        }
        mock_load_setup.side_effect = lambda target, **_: configs.get(target)
        mock_prepare.side_effect = [
            configs["pve1"],
            ValueError("Missing workspace credential 'fileshare'"),
        ]

        with patch("basaltwater._execute_patch_config") as mock_execute:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = run_cluster_update(["pve1", "pve2"], reboot_timeout=120)

        self.assertEqual(rc, 1)
        mock_execute.assert_not_called()
        output = buf.getvalue()
        self.assertIn("Preflight failed", output)
        self.assertIn("Missing workspace credential 'fileshare'", output)

    @patch("lib.cluster_update._reboot_and_wait")
    @patch("lib.cluster_update._maintenance_report")
    @patch("lib.cluster_update.prepare_validated_runtime_config")
    @patch("lib.cluster_update.load_setup_command")
    def test_updates_targets_in_order_and_reboots_when_needed(
        self,
        mock_load_setup,
        mock_prepare,
        mock_maintenance,
        mock_reboot_and_wait,
    ) -> None:
        configs = {
            "pve1": _config("10.0.0.10"),
            "pve2": _config("10.0.0.11"),
        }
        mock_load_setup.side_effect = lambda target, **_: configs.get(target)
        mock_prepare.side_effect = [configs["pve1"], configs["pve2"]]
        mock_maintenance.side_effect = [
            _maintenance_report(),
            _maintenance_report(),
            _maintenance_report(),
            _maintenance_report(reboot_required=True),
            _maintenance_report(running_guests=[ContainerInfo(vmid=100, status="running", name="restarted", guest_type="vm")]),
            _maintenance_report(),
            _maintenance_report(),
        ]

        with patch("basaltwater._execute_patch_config", side_effect=[0, 0]) as mock_execute:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = run_cluster_update(["pve1", "pve2"], reboot_timeout=180)

        self.assertEqual(rc, 0)
        self.assertEqual(
            [call.args[0].host for call in mock_execute.call_args_list],
            ["10.0.0.10", "10.0.0.11"],
        )
        mock_reboot_and_wait.assert_called_once_with(configs["pve1"], 180)
        output = buf.getvalue()
        self.assertIn("UPDATED   pve1 [10.0.0.10] (reboot-required, rebooted)", output)
        self.assertIn("verified", output)
        self.assertIn("UPDATED   pve2 [10.0.0.11] - No reboot required", output)

    def test_ha_waits_for_native_drain_and_release_in_target_order(self) -> None:
        configs = {"pve1": _config("192.0.2.10"), "pve2": _config("192.0.2.11")}
        states = dict.fromkeys(configs, False)
        pending = set()
        events = []

        def report(name, _config):
            health = _maintenance_report(reboot_required=name in pending)
            health.clustered = True
            health.node_name = name
            if not states[name]:
                health.running_guests = [ContainerInfo(101, "running", "guest", guest_type="vm")]
            return health

        def status(_config, name, **_kwargs):
            drained = states[name]
            return HAMaintenanceState(
                name, drained, "maintenance" if drained else "online", "maintenance" if drained else "active",
                "maintenance" if drained else "active", frozenset() if drained else frozenset({"vm:101"}),
            )

        def request(target, action):
            events.append((target.name, action))
            states[target.name] = action == "enable"

        def apply(config):
            name = next(name for name, saved in configs.items() if saved is config)
            self.assertTrue(states[name])
            events.append((name, "patch"))
            if name == "pve1":
                pending.add(name)
            return 0

        def reboot(_config, _timeout, *, evacuated_ha):
            self.assertTrue(evacuated_ha)
            self.assertTrue(states["pve1"])
            events.append(("pve1", "reboot"))
            pending.remove("pve1")

        votes = "Quorate: Yes\nTotal votes: 3\nQuorum: 2\n0x00000001 1 pve (local)\n"
        with patch.object(cluster_update, "load_setup_command", side_effect=lambda target, **_: configs.get(target)), \
             patch.object(cluster_update, "prepare_validated_runtime_config"), \
             patch.object(cluster_update, "_maintenance_report", side_effect=report), \
             patch.object(cluster_update, "_ssh_result", return_value=subprocess.CompletedProcess([], 0, votes)), \
             patch.object(cluster_update, "_ha_status", side_effect=status), \
             patch.object(cluster_update, "_ha_request", side_effect=request), \
             patch.object(cluster_update, "_reboot_and_wait", side_effect=reboot), \
             patch("basaltwater._execute_patch_config", side_effect=apply), redirect_stdout(io.StringIO()):
            self.assertEqual(run_cluster_update(list(configs), ha_maintenance=True), 0)
        self.assertEqual(events, [
            ("pve1", "enable"), ("pve1", "patch"), ("pve1", "reboot"), ("pve1", "disable"),
            ("pve2", "enable"), ("pve2", "patch"), ("pve2", "disable"),
        ])

    def test_ha_does_not_retry_an_unconfirmed_enable_on_resume(self) -> None:
        config = _config("192.0.2.10")
        report = _maintenance_report()
        report.clustered = True
        ready = HAMaintenanceState("pve", False, "online", "active", "active", frozenset())
        votes = "Quorate: Yes\nTotal votes: 3\nQuorum: 2\n0x00000001 1 pve (local)\n"
        with patch.object(cluster_update, "load_setup_command", return_value=config), \
             patch.object(cluster_update, "prepare_validated_runtime_config"), \
             patch.object(cluster_update, "_maintenance_report", return_value=report), \
             patch.object(cluster_update, "_ssh_result", return_value=subprocess.CompletedProcess([], 0, votes)), \
             patch.object(cluster_update, "_ha_status", return_value=ready), \
             patch.object(cluster_update, "_ha_request", side_effect=TimeoutError) as native, \
             patch("basaltwater._execute_patch_config") as execute, redirect_stdout(io.StringIO()):
            self.assertEqual(run_cluster_update(["pve"], ha_maintenance=True), 1)
            with self.assertRaisesRegex(ValueError, "Uncertain HA maintenance transition"):
                run_cluster_update(["pve"], ha_maintenance=True, resume=True)
        native.assert_called_once()
        execute.assert_not_called()

    @patch("lib.cluster_update._maintenance_report", return_value=_maintenance_report())
    @patch("lib.cluster_update.prepare_validated_runtime_config")
    @patch("lib.cluster_update.load_setup_command")
    def test_failure_skips_remaining_targets(
        self,
        mock_load_setup,
        mock_prepare,
        _mock_maintenance,
    ) -> None:
        configs = {
            "pve1": _config("10.0.0.10"),
            "pve2": _config("10.0.0.11"),
            "pve3": _config("10.0.0.12"),
        }
        mock_load_setup.side_effect = lambda target, **_: configs.get(target)
        mock_prepare.side_effect = [configs["pve1"], configs["pve2"], configs["pve3"]]

        with patch("basaltwater._execute_patch_config", side_effect=[0, 1]) as mock_execute:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = run_cluster_update(["pve1", "pve2", "pve3"])

        self.assertEqual(rc, 1)
        self.assertEqual(mock_execute.call_count, 2)
        output = buf.getvalue()
        self.assertIn("FAILED    pve2 [10.0.0.11] - Patch run failed", output)
        self.assertIn("SKIPPED   pve3 [10.0.0.12] - Skipped after failure on pve2", output)

    @patch("lib.cluster_update._maintenance_report")
    @patch("lib.cluster_update.prepare_validated_runtime_config")
    @patch("lib.cluster_update.load_setup_command")
    def test_unhealthy_node_aborts_before_any_changes(
        self, mock_load_setup, mock_prepare, mock_maintenance
    ) -> None:
        config = _config("10.0.0.10")
        mock_load_setup.return_value = config
        mock_prepare.return_value = config
        mock_maintenance.return_value = _maintenance_report(errors=["Cluster is not quorate"])

        with patch("basaltwater._execute_patch_config") as mock_execute:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = run_cluster_update(["pve1"])

        self.assertEqual(rc, 1)
        mock_execute.assert_not_called()
        self.assertIn("Cluster is not quorate", buf.getvalue())

    @patch("lib.cluster_update._reboot_and_wait")
    @patch("lib.cluster_update._maintenance_report")
    @patch("lib.cluster_update.prepare_validated_runtime_config")
    @patch("lib.cluster_update.load_setup_command")
    def test_running_guest_blocks_reboot_and_later_nodes(
        self,
        mock_load_setup,
        mock_prepare,
        mock_maintenance,
        mock_reboot_and_wait,
    ) -> None:
        configs = {
            "pve1": _config("10.0.0.10"),
            "pve2": _config("10.0.0.11"),
        }
        mock_load_setup.side_effect = lambda target, **_: configs[target]
        mock_prepare.side_effect = [configs["pve1"], configs["pve2"]]
        running = _maintenance_report(
            running_guests=[
                ContainerInfo(vmid=100, status="running", name="web", guest_type="vm")
            ]
        )
        reboot_blocked = _maintenance_report(
            reboot_required=True,
            running_guests=running.running_guests,
        )
        mock_maintenance.side_effect = [running, _maintenance_report(), reboot_blocked]

        with patch("basaltwater._execute_patch_config", return_value=0) as mock_execute:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = run_cluster_update(["pve1", "pve2"])

        self.assertEqual(rc, 1)
        self.assertEqual(mock_execute.call_count, 0)
        mock_reboot_and_wait.assert_not_called()
        self.assertIn("Evacuate or shut down guests before updating: running guests: 100", buf.getvalue())

    @patch("lib.cluster_update._maintenance_report", return_value=_maintenance_report())
    @patch("lib.cluster_update.prepare_validated_runtime_config")
    @patch("lib.cluster_update.load_setup_command")
    def test_resume_skips_completed_nodes_and_preserves_final_results(self, load, _prepare, _report):
        configs = {"pve1": _config("10.0.0.10"), "pve2": _config("10.0.0.11")}
        load.side_effect = lambda target, **_: configs.get(target)
        with patch("basaltwater._execute_patch_config", side_effect=[0, 1]) as execute:
            self.assertEqual(run_cluster_update(list(configs)), 1)
        with patch("basaltwater._execute_patch_config", return_value=0) as execute:
            with self.assertRaisesRegex(ValueError, "Unfinished"):
                run_cluster_update(list(configs))
            execute.assert_not_called()
            self.assertEqual(run_cluster_update(list(configs), resume=True), 0)
            self.assertEqual([call.args[0].host for call in execute.call_args_list], ["10.0.0.11"])
        with open(os.path.join(self.workspace, "cluster-update-last.json")) as stream:
            saved = json.load(stream)
        self.assertEqual([node["phase"] for node in saved["nodes"]], ["complete", "complete"])
        self.assertFalse(os.path.exists(os.path.join(self.workspace, "cluster-update.json")))

    def test_completion_write_failure_resumes_without_repeating_update(self):
        transition = cluster_update.OperationStateStore.transition
        failed = False

        def interrupted(store, operation_id, phase, **options):
            nonlocal failed
            if not failed and phase == "updating" and options["context"]["nodes"][0]["phase"] == "complete":
                failed = True
                raise OSError("checkpoint write failed")
            return transition(store, operation_id, phase, **options)

        configs = {"a": _config("192.0.2.1"), "b": _config("192.0.2.2")}
        with patch.object(cluster_update, "load_setup_command", side_effect=lambda target, **_: configs[target]), \
                patch.object(cluster_update, "prepare_validated_runtime_config"), \
                patch.object(cluster_update, "_preflight", return_value=_maintenance_report()), \
                patch.object(cluster_update.OperationStateStore, "transition", interrupted), \
                patch("basaltwater._execute_patch_config", return_value=0) as apply, redirect_stdout(io.StringIO()):
            self.assertEqual(run_cluster_update(list(configs)), 1)
            self.assertEqual(apply.call_count, 1)
            self.assertEqual(run_cluster_update(list(configs), resume=True), 0)
        self.assertEqual([call.args[0].host for call in apply.call_args_list], ["192.0.2.1", "192.0.2.2"])

    def test_resume_rejects_inconsistent_results_order_and_malformed_phases(self):
        configs = {"a": _config("192.0.2.1"), "b": _config("192.0.2.2")}
        marker = Path(self.workspace) / "cluster-update.json"
        with patch.object(cluster_update, "load_setup_command", side_effect=lambda target, **_: configs[target]), \
                patch.object(cluster_update, "prepare_validated_runtime_config"), \
                patch.object(cluster_update, "_preflight", return_value=_maintenance_report()), \
                patch("basaltwater._execute_patch_config", return_value=1) as apply, redirect_stdout(io.StringIO()):
            self.assertEqual(run_cluster_update(list(configs)), 1)
            original = marker.read_bytes()
            apply.reset_mock()
            for index, key, value in ((0, "status", "updated"), (0, "rebooted", True), (1, "phase", "patched"),
                                      (0, "phase", []), (0, "ha_phase", {}), (0, "status", [])):
                with self.subTest(index=index, key=key, value=value):
                    data = json.loads(original)
                    node = data["context"]["nodes"][index]
                    record = node["result"] if key in {"status", "rebooted"} else node
                    record[key] = value
                    marker.write_text(json.dumps(data))
                    with self.assertRaises(ValueError):
                        run_cluster_update(list(configs), resume=True)
                    self.assertEqual(json.loads(marker.read_bytes()), data)
            apply.assert_not_called()

    def test_manually_verified_reboot_retains_evidence_without_replay(self):
        marker = Path(self.workspace) / "cluster-update.json"
        timeout = subprocess.TimeoutExpired(["ssh", "-i", "/example/private-identity"], 30)
        with patch.object(cluster_update, "load_setup_command", return_value=_config("192.0.2.1")), \
                patch.object(cluster_update, "prepare_validated_runtime_config"), \
                patch.object(cluster_update, "_preflight", return_value=_maintenance_report()), \
                patch.object(cluster_update, "_update_health", side_effect=[False, True, False, False]), \
                patch.object(cluster_update, "_reboot_and_wait", side_effect=timeout) as reboot, \
                patch("basaltwater._execute_patch_config", return_value=0) as apply, redirect_stdout(io.StringIO()):
            self.assertEqual(run_cluster_update(["node"]), 1)
            self.assertNotIn("private-identity", marker.read_text())
            data = json.loads(marker.read_bytes())
            node = data["context"]["nodes"][0]
            self.assertEqual(node["phase"], "rebooting")
            node["phase"] = "rebooted"
            marker.write_text(json.dumps(data))
            self.assertEqual(run_cluster_update(["node"], resume=True), 0)
        saved = json.loads((Path(self.workspace) / "cluster-update-last.json").read_bytes())
        result = saved["nodes"][0]["result"]
        self.assertTrue(result["rebooted"])
        self.assertTrue(result["reboot_required"])
        self.assertIn("verified", result["details"])
        apply.assert_called_once()
        reboot.assert_called_once()

    @patch("lib.cluster_update._maintenance_report", return_value=_maintenance_report())
    @patch("lib.cluster_update.prepare_validated_runtime_config")
    @patch("lib.cluster_update.load_setup_command", return_value=_config("10.0.0.10"))
    def test_interrupted_mutation_blocks_automatic_replay(self, _load, _prepare, _report):
        with patch("basaltwater._execute_patch_config", side_effect=KeyboardInterrupt):
            self.assertEqual(run_cluster_update(["pve1"]), 1)
        with patch("basaltwater._execute_patch_config") as execute:
            with self.assertRaisesRegex(ValueError, "manual recovery"):
                run_cluster_update(["pve1"], resume=True)
            execute.assert_not_called()

    @patch("lib.cluster_update._maintenance_report", return_value=_maintenance_report())
    @patch("lib.cluster_update.prepare_validated_runtime_config")
    @patch("lib.cluster_update.load_setup_command", side_effect=lambda target, **_: _config("10.0.0.10"))
    def test_resume_rejects_checkpoint_changed_before_ownership(self, _load, _prepare, _report):
        with patch("basaltwater._execute_patch_config", return_value=1):
            self.assertEqual(run_cluster_update(["pve1"]), 1)
        path = os.path.join(self.workspace, "cluster-update.json")
        original = cluster_update.OperationStateStore.transition
        newer = None

        def concurrent_transition(store, operation_id, phase, **kwargs):
            nonlocal newer
            if phase == "resuming":
                with open(path) as stream:
                    marker = json.load(stream)
                marker["context"]["nodes"][0]["phase"] = "patching"
                marker["phase"] = "updating"
                # Simulate another owner updating and releasing this operation
                # after our eligible read but before we acquire its stable lock.
                with open(path, "w") as stream:
                    json.dump(marker, stream)
                newer = marker
            return original(store, operation_id, phase, **kwargs)

        with patch.object(cluster_update.OperationStateStore, "transition", concurrent_transition), patch(
            "basaltwater._execute_patch_config",
        ) as execute, patch.object(cluster_update, "_reboot_and_wait") as reboot:
            with self.assertRaisesRegex(ValueError, "changed before recovery"):
                run_cluster_update(["pve1"], resume=True)
        execute.assert_not_called()
        reboot.assert_not_called()
        with open(path) as stream:
            self.assertEqual(json.load(stream), newer)

    @patch("lib.cluster_update._maintenance_report", return_value=_maintenance_report())
    @patch("lib.cluster_update.prepare_validated_runtime_config")
    @patch("lib.cluster_update.load_setup_command")
    def test_unified_batch_reboots_and_verifies_guest_before_patching_node(self, load, _prepare, _report):
        guest = _config("192.0.2.20", "server_lite")
        pve = _config("192.0.2.10")
        load.side_effect = lambda target, **_: {"app": guest, "pve1": pve}.get(target)
        events = []

        def ssh(config, command, **_kwargs):
            if config is pve:
                self.assertIn("check_proxmox_installation", command)
                events.append("pve-preflight")
                return subprocess.CompletedProcess([], 0, "", "")
            action, _ = shlex.split(command)[-2:]
            events.append(action)
            if action == "apply":
                return subprocess.CompletedProcess([], 0, "", "")
            payload = dict(codename="trixie", packages=2 if action == "plan" else None,
                           reboot_required="apply" in events and "reboot" not in events)
            return subprocess.CompletedProcess([], 0, json.dumps(payload), "")

        with patch.object(cluster_update, "_ssh_result", side_effect=ssh), \
             patch.object(cluster_update, "_reboot_and_wait", side_effect=lambda *_args, **_kwargs: events.append("reboot")) as reboot, \
             patch("basaltwater._execute_patch_config", side_effect=lambda _: events.append("pve-apply") or 0) as apply:
            self.assertEqual(run_cluster_update(["app", "pve1"], include_debian=True), 0)

        self.assertEqual(events, ["plan", "pve-preflight", "health", "apply", "health", "reboot", "health", "pve-apply"])
        reboot.assert_called_once_with(guest, 300)
        apply.assert_called_once_with(pve)

    @patch("lib.cluster_update._maintenance_report", return_value=_maintenance_report())
    @patch("lib.cluster_update.prepare_validated_runtime_config")
    @patch("lib.cluster_update.load_setup_command", return_value=_config("192.0.2.10"))
    def test_node_on_another_version_warns_and_updates(self, _load, _prepare, _report):
        for code, updated in ((os.EX_UNAVAILABLE, True), (1, False)):
            with self.subTest(code=code), redirect_stdout(io.StringIO()) as output, \
                 patch.object(cluster_update, "_ssh_result", return_value=subprocess.CompletedProcess([], code, "", "")), \
                 patch("basaltwater._execute_patch_config", return_value=0) as apply:
                self.assertEqual(run_cluster_update(["pve1"], include_debian=True), int(not updated))
            self.assertEqual(apply.called, updated)
            self.assertEqual("different Basaltwater version" in output.getvalue(), updated)

    @patch("lib.cluster_update.load_setup_command", return_value=_config("192.0.2.20", "server_lite"))
    def test_debian_preview_reads_cached_plan_without_applying(self, _load):
        with patch.object(cluster_update, "_debian_probe", return_value=("bookworm", 7, False)) as probe, \
             patch.object(cluster_update, "_ssh_result") as ssh, patch("basaltwater._execute_patch_config") as pve:
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(run_cluster_update(["app"], include_debian=True, dry_run=True), 0)
        self.assertIn("Debian 12 (bookworm), 7 package(s) from cached APT", output.getvalue())
        self.assertEqual(probe.call_args.args[1], "plan")
        ssh.assert_not_called()
        pve.assert_not_called()
        self.assertFalse(os.path.exists(os.path.join(self.workspace, "cluster-update.json")))

    @patch("lib.cluster_update._maintenance_report", return_value=_maintenance_report())
    @patch("lib.cluster_update.prepare_validated_runtime_config")
    @patch("lib.cluster_update.load_setup_command")
    def test_debian_update_failure_stops_later_node_and_requires_safe_resume(self, load, _prepare, _report):
        load.side_effect = lambda target, **_: {"app": _config("192.0.2.20", "server_lite"), "pve1": _config("192.0.2.10")}.get(target)
        with patch.object(cluster_update, "_debian_probe", return_value=("trixie", 1, False)), \
             patch.object(cluster_update, "_ssh_result", side_effect=[
                 subprocess.CompletedProcess([], 0),
                 subprocess.CompletedProcess([], DEBIAN_UPDATE_BLOCKED),
                 subprocess.CompletedProcess([], 0),
                 subprocess.CompletedProcess([], 255),
                 subprocess.CompletedProcess([], 0),
             ]), patch("basaltwater._execute_patch_config") as pve:
            self.assertEqual(run_cluster_update(["app", "pve1"], include_debian=True), 1)
            self.assertEqual(run_cluster_update(["app", "pve1"], include_debian=True, resume=True), 1)
            with self.assertRaisesRegex(ValueError, "manual recovery"):
                run_cluster_update(["app", "pve1"], include_debian=True, resume=True)
        pve.assert_not_called()


class TestDebianRollingCommand(unittest.TestCase):
    def _run_command(self, action, *, sources, busy=False, proxmox=False, has_restart=True):
        _, _, _, program, *args = shlex.split(debian_update_command(action, "trixie"))
        fake_runtime = ModuleType("lib.maintenance_lock")
        fake_runtime.maintenance_lock = lambda: nullcontext(not busy)
        fake_reboot = ModuleType("lib.setup_reboot")
        if has_restart:
            fake_reboot._restart_local_host = lambda **_kwargs: 0
        stdout = io.StringIO()
        stderr = io.StringIO()

        def command(argv, **_kwargs):
            name, *options = argv
            if name == "apt-cache":
                if options[-1] == "base-files":
                    return subprocess.CompletedProcess(argv, 0, "  Candidate: 13.8\n", "")
                return subprocess.CompletedProcess(argv, 0, next(sources), "")
            if name == "systemd-detect-virt":
                return subprocess.CompletedProcess(argv, 1, "none\n", "")
            if name == "systemctl":
                return subprocess.CompletedProcess(argv, 0, "running\n", "")
            output = "Inst linux-image (new-version Debian:13/trixie [amd64])\n" if "--simulate" in options else ""
            return subprocess.CompletedProcess(argv, 0, output, "")

        with patch.object(sys, "argv", ["-c", *args]), patch.object(sys, "path", list(sys.path)), \
             patch.dict(sys.modules, {"lib.maintenance_lock": fake_runtime, "lib.setup_reboot": fake_reboot}), patch.dict(os.environ), \
             patch("platform.freedesktop_os_release", return_value={"ID": "debian", "VERSION_CODENAME": "trixie"}), \
             patch("os.path.isdir", return_value=proxmox), patch("os.path.isfile", return_value=False), \
             patch("shutil.which", return_value=None), patch("subprocess.run", side_effect=command) as run, \
             redirect_stdout(stdout), redirect_stderr(stderr):
            status = 0
            try:
                exec(program, {})
            except SystemExit as exc:
                status = exc.code
        return status, stdout.getvalue(), stderr.getvalue(), [call.args[0] for call in run.call_args_list]

    def test_plan_simulates_and_apply_refreshes_before_install(self):
        policy = "release v=13.8,o=Debian,a=stable,n=trixie,l=Debian,c=main,b=amd64"
        status, stdout, _, calls = self._run_command("plan", sources=iter([policy]))
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(stdout), dict(codename="trixie", packages=1, reboot_required=False))
        self.assertEqual([argv[-1] for argv in calls if argv[0] == "apt-get"], ["upgrade"])
        self.assertIn("--simulate", calls[-1])

        status, _, _, calls = self._run_command("apply", sources=iter([policy]))
        self.assertEqual(status, 0)
        apt = [argv for argv in calls if argv[0] == "apt-get"]
        self.assertEqual([argv[-1] for argv in apt], ["update", "upgrade", "upgrade"])
        self.assertIn("APT::Update::Error-Mode=any", apt[0])
        self.assertIn("--with-new-pkgs", apt[-1])
        self.assertIn("--no-remove", apt[-1])

    def test_refreshed_cross_release_metadata_blocks_package_install(self):
        policy = "release o=Debian,n=trixie\nrelease o=Debian,n=forky\n"
        status, _, errors, calls = self._run_command("apply", sources=iter([policy]))
        self.assertEqual(status, DEBIAN_UPDATE_BLOCKED)
        self.assertIn("another Debian release", errors)
        self.assertEqual([argv[-1] for argv in calls if argv[0] == "apt-get"], ["update"])

    def test_busy_guest_and_misclassified_proxmox_fail_before_apt(self):
        status, _, _, calls = self._run_command("apply", sources=iter([]), busy=True)
        self.assertEqual(status, DEBIAN_UPDATE_BLOCKED)
        self.assertEqual(calls, [])
        status, _, _, calls = self._run_command("plan", sources=iter([]), proxmox=True)
        self.assertIn("server_proxmox", status)
        self.assertEqual(calls, [])

    def test_missing_restart_helper_blocks_before_apt(self):
        for action in ("plan", "apply"):
            with self.subTest(action=action):
                status, _, _, calls = self._run_command(action, sources=iter([]), has_restart=False)
                self.assertIn("Basaltwater maintenance runtime", status)
                self.assertEqual(calls, [])


class TestRollingPolicyAndDeadlines(unittest.TestCase):
    def test_ambiguous_probe_fields_block_preflight(self):
        config = _config("192.0.2.1")
        policy = '{"ha":true,"ha":false,"ceph":false}'
        debian = '{"codename":"trixie","packages":1,"reboot_required":true,"reboot_required":false}'
        for probe, payload in ((lambda: cluster_update._rolling_policy(config), policy),
                               (lambda: cluster_update._debian_probe(config, "plan"), debian)):
            with self.subTest(payload=payload), patch.object(cluster_update, "_ssh_result",
                    return_value=subprocess.CompletedProcess([], 0, payload)), self.assertRaises(RuntimeError):
                probe()

    def test_policy_rejects_ha_ceph_unknown_and_command_failure(self):
        for output, code in (("{\"ha\":true,\"ceph\":false}", 0), ("{\"ha\":false,\"ceph\":true}", 0), ("{}", 0), ("not json", 0), ("", 255)):
            with self.subTest(output=output), patch.object(cluster_update, "_ssh_result", return_value=subprocess.CompletedProcess([], code, output)), self.assertRaises(RuntimeError):
                cluster_update._rolling_policy(_config("10.0.0.10"))

    def test_ssh_command_has_overall_timeout(self):
        for interactive in (True, False):
            with self.subTest(interactive=interactive), \
                 patch.object(cluster_update, "ssh_batch_mode", return_value=not interactive), \
                 patch.object(cluster_update, "build_ssh_command", return_value=["ssh"]) as build, \
                 patch.object(cluster_update, "run") as run:
                cluster_update._ssh_result(_config("pve.example.test"), "true", timeout=3)
                self.assertEqual(run.call_args.kwargs["timeout"], 3)
                self.assertEqual(run.call_args.kwargs["preserve_terminal"], interactive)
                self.assertEqual(build.call_args.kwargs["batch_mode"], not interactive)
                cluster_update._ssh_result(_config("pve.example.test"), "true")
                self.assertEqual(run.call_args.kwargs["timeout"], None if interactive else 30)

    def test_poll_uses_remaining_budget_without_final_extra_probe(self):
        clock = [0.0]
        boot_id = "d6668414-72a5-4e54-8e4a-4a5038b9ae2d"

        def probe(_config, timeout):
            self.assertEqual(timeout, 2)
            if ssh.called:
                clock[0] += 2
            return boot_id

        with patch.object(cluster_update.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(cluster_update.time, "sleep"), \
             patch.object(cluster_update, "_ssh_result", return_value=subprocess.CompletedProcess([], 0)) as ssh, \
             patch.object(cluster_update, "_read_boot_id", side_effect=probe) as read:
            with self.assertRaisesRegex(RuntimeError, "new boot ID"):
                cluster_update._reboot_and_wait(_config("10.0.0.10"), 2)
        self.assertEqual(read.call_count, 2)

    def test_failed_reboot_request_does_not_wait_for_fake_reboot(self):
        with patch.object(cluster_update, "_ssh_result", return_value=subprocess.CompletedProcess([], 255)), \
             patch.object(cluster_update, "_read_boot_id", return_value="old") as read, self.assertRaisesRegex(RuntimeError, "rejected"):
            cluster_update._reboot_and_wait(_config("10.0.0.10"), 30)
        read.assert_called_once()

    def test_poll_reports_target_job_failure_without_waiting_for_deadline(self):
        responses = [
            subprocess.CompletedProcess([], 0, ""),
            subprocess.CompletedProcess([], 0, "ActiveState=failed\nResult=exit-code\nExecMainStatus=1\n"),
            subprocess.CompletedProcess([], 0, "Proxmox reboot blocked: running guests: 101\n"),
        ]
        output = io.StringIO()
        with patch.object(cluster_update, "_ssh_result", side_effect=responses) as ssh, \
             patch.object(cluster_update.time, "sleep") as sleep, \
             patch.object(cluster_update, "_read_boot_id", return_value="old"), redirect_stdout(output):
            with self.assertRaisesRegex(RuntimeError, "Reboot job failed.*journalctl"):
                cluster_update._reboot_and_wait(_config("192.0.2.10"), 30)
        request, status, journal = (shlex.split(call.args[1]) for call in ssh.call_args_list)
        self.assertEqual(request[-1], "--rolling-proxmox")
        unit = request[3] + ".service"
        self.assertEqual(status[:3], ["systemctl", "show", unit])
        self.assertEqual(journal[:3], ["journalctl", "-u", unit])
        self.assertIn("Proxmox reboot blocked: running guests: 101", output.getvalue())
        sleep.assert_not_called()

    def test_poll_requires_new_boot_id_after_losing_ssh(self):
        with patch.object(cluster_update, "_ssh_result", return_value=subprocess.CompletedProcess([], 0)), \
             patch.object(cluster_update.time, "sleep"), \
             patch.object(cluster_update, "_read_boot_id", side_effect=["old", None, "old", "new"]) as read:
            cluster_update._reboot_and_wait(_config("10.0.0.10"), 30)
        self.assertEqual(read.call_count, 4)

    def test_cluster_quorum_accounts_for_removing_local_votes(self):
        report = _maintenance_report()
        report.clustered = report.quorate = True
        for quorate, total, error in (("No", 3, "no longer confirmed quorate"),
                                      ("Yes", 2, "too few votes"), ("Yes", 3, None)):
            status = f"Quorate: {quorate}\nTotal votes: {total}\nQuorum: 2\n\n   0x00000001 1 pve1 (local)\n"
            with self.subTest(quorate=quorate, total=total), patch.object(cluster_update, "_maintenance_report", return_value=report), \
                 patch.object(cluster_update, "_rolling_policy"), \
                 patch.object(cluster_update, "_ssh_result", return_value=subprocess.CompletedProcess([], 0, status)):
                if error:
                    with self.assertRaisesRegex(RuntimeError, error):
                        cluster_update._preflight("pve1", _config("10.0.0.10"))
                else:
                    self.assertIs(cluster_update._preflight("pve1", _config("10.0.0.10")), report)
