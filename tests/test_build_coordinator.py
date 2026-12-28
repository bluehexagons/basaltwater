"""Actual flock and durable markers, with host identities confined to a fixture."""

from __future__ import annotations

from contextlib import nullcontext
import fcntl
import io
import json
import os
from pathlib import Path
import tempfile
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lib.builds import coordinator
from lib.builds.jobs import BuildJobStore
from lib.setup_directories import directory_fd
from tests.test_build_inputs import build_request


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root.chmod(0o755)
        self.lock = self.root / "slot.lock"
        self.lock.touch()
        self.lock.chmod(0o660)
        self.enterContext(patch.object(coordinator, "_directory", side_effect=lambda: directory_fd(str(self.root))))
        original = os.fstat

        def root_stat(descriptor):
            info = original(descriptor)
            return SimpleNamespace(st_uid=0, st_gid=info.st_gid, st_mode=info.st_mode,
                                   st_nlink=info.st_nlink, st_size=info.st_size)

        self.enterContext(patch.object(coordinator.os, "fstat", side_effect=root_stat))
        self.enterContext(patch.object(coordinator.os, "geteuid", return_value=0))
        self.enterContext(patch.object(coordinator.grp, "getgrnam", return_value=SimpleNamespace(gr_gid=os.getgid())))

    def test_busy_producers_cannot_overlap_and_success_releases_durable_marker(self):
        with coordinator.host_slot():
            self.assertTrue(self.lock.read_bytes())
            with self.assertRaises(coordinator.CoordinatorBusy):
                with coordinator.host_slot():
                    self.fail("capacity overlapped")
        self.assertEqual(self.lock.read_bytes(), b"")
        with coordinator.host_slot():
            pass

    def test_install_preserves_capacity_inode_and_enables_shared_boot_recovery(self):
        inode = self.lock.stat().st_ino
        with patch.object(coordinator.os, "fchown"), \
             patch.object(coordinator, "DIRECTORY", str(self.root)), \
             patch("lib.unit_transaction.replace_units") as units:
            coordinator.ensure_coordinator()
        self.assertEqual(self.lock.stat().st_ino, inode)
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o755)
        self.assertEqual(units.call_args.kwargs["activate"], (coordinator.RECOVERY_SERVICE,))
        self.assertIn("Type=oneshot", units.call_args.args[0][coordinator.RECOVERY_SERVICE])
        self.assertIn("build_capacity_recovery.py", units.call_args.args[0][coordinator.RECOVERY_SERVICE])

    def test_ensure_coordinator_skips_replace_when_unit_is_loaded_active_and_unchanged(self):
        unit_text = (
            "[Unit]\nDescription=Recover confirmed reboot drain before Basaltwater builds\n"
            "After=local-fs.target\n\n[Service]\nType=oneshot\n"
            "ExecStart=/usr/bin/python3 -I /opt/basaltwater/common/service_tools/build_capacity_recovery.py\n"
            "User=root\nGroup=root\nWorkingDirectory=/\nUMask=0077\nRemainAfterExit=yes\n\n"
            "[Install]\nWantedBy=multi-user.target\n"
        )
        unit_path = "/etc/systemd/system/" + coordinator.RECOVERY_SERVICE
        active_props = subprocess.CompletedProcess(
            [], 0,
            f"LoadState=loaded\nActiveState=active\nUnitFileState=enabled\nFragmentPath={unit_path}\nNeedDaemonReload=no\n",
            "",
        )
        with patch.object(coordinator.os, "fchown"), \
             patch.object(coordinator, "DIRECTORY", str(self.root)), \
             patch("lib.unit_transaction.snapshot_unit_file", return_value={
                 "content": unit_text, "mode": 0o644, "uid": 0, "gid": os.getegid(),
             }), \
             patch.object(coordinator, "run", return_value=active_props), \
             patch("lib.unit_transaction.replace_units") as units:
            coordinator.ensure_coordinator()
        units.assert_not_called()

    def test_crash_marker_requires_recovery_instead_of_releasing_capacity(self):
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            with coordinator.host_slot():
                raise RuntimeError("interrupted")
        with self.assertRaisesRegex(ValueError, "recovery"):
            with coordinator.host_slot():
                self.fail("unconfirmed work was ignored")

    def test_interrupted_idle_poll_leaves_no_durable_marker(self):
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            with coordinator.host_slot(mark_work=False):
                self.assertEqual(self.lock.read_bytes(), b"")
                raise RuntimeError("interrupted")
        with coordinator.maintenance():
            pass

    def test_interrupted_build_still_leaves_deferred_marker(self):
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            with coordinator.host_slot(mark_work=False) as slot:
                coordinator.mark_slot(slot)
                raise RuntimeError("interrupted")
        self.assertEqual(self.lock.read_bytes(), coordinator.INTERRUPTED_LEASE)

    def test_setup_rechecks_armed_recovery_after_reboot_and_keeps_the_inode(self):
        inode = self.lock.stat().st_ino
        self.lock.write_bytes(coordinator.INTERRUPTED_LEASE)
        expected = "00000000-0000-0000-0000-000000000001"
        new_boot = "00000000-0000-0000-0000-000000000002"
        drain = self.root / "drain"
        with patch("lib.maintenance_lock._local_boot_id", side_effect=[expected, expected, new_boot, new_boot]), \
             patch.object(coordinator, "_assert_builder_work_settled") as settled:
            with self.assertRaisesRegex(ValueError, "Interrupted build lease"), coordinator.maintenance():
                self.fail("setup activated with an unknown outcome")
            coordinator.arm_interrupted_lease_recovery()
            self.assertTrue(drain.read_bytes().endswith(expected.encode() + b"\n"))
            with self.assertRaisesRegex(ValueError, "Reboot this builder"), coordinator.maintenance():
                self.fail("setup reused capacity in the same boot")
            settled.assert_called_once()
            settled.side_effect = ValueError("Running claim")
            with self.assertRaisesRegex(ValueError, "Running claim"), coordinator.maintenance():
                self.fail("setup discarded changed evidence")
            self.assertEqual(self.lock.read_bytes(), coordinator.INTERRUPTED_LEASE)
            settled.side_effect = None
            with coordinator.maintenance(release_drain=False):
                self.assertEqual(self.lock.read_bytes(), b"")
                self.assertTrue(coordinator.drained())
            self.assertEqual(self.lock.stat().st_ino, inode)
            self.assertEqual(drain.read_bytes(), b"")
            with coordinator.maintenance():
                pass
            self.assertFalse(coordinator.drained())

    def test_recovery_arm_preserves_active_unknown_and_already_typed_drains(self):
        drain = self.root / "drain"
        drain.touch(mode=0o600)
        with patch.object(coordinator, "_assert_builder_work_settled") as settled:
            self.lock.write_bytes(b"unknown lease")
            with self.assertRaisesRegex(ValueError, "recognized interrupted"):
                coordinator.arm_interrupted_lease_recovery()
            self.assertEqual(self.lock.read_bytes(), b"unknown lease")
            self.lock.write_bytes(b"")
            drain.unlink()
            with coordinator.host_slot():
                with self.assertRaises(coordinator.CoordinatorBusy), coordinator.arm_interrupted_lease_recovery():
                    self.fail("armed recovery for an active lease")
            self.lock.write_bytes(coordinator.INTERRUPTED_LEASE)
            existing = b"basaltwater-reboot:00000000-0000-0000-0000-000000000001\n"
            drain.write_bytes(existing)
            drain.chmod(0o600)
            with self.assertRaisesRegex(ValueError, "pending operation"):
                coordinator.arm_interrupted_lease_recovery()
            self.assertEqual(drain.read_bytes(), existing)
            settled.assert_not_called()

    def test_recovery_verifies_the_configured_job_store_and_scratch(self):
        scratch = self.root / "scratch"
        scratch.mkdir(mode=0o700)
        roots = {"scratch": str(scratch), "state": str(self.root / "state")}
        with patch("common.service_tools.build_host.load_config", return_value={"roots": roots}), \
             patch("lib.builds.jobs.BuildJobStore") as jobs, \
             patch("lib.builds.worker._private_root") as private, \
             directory_fd(str(scratch)) as descriptor:
            store = jobs.return_value
            store.worker.side_effect = nullcontext
            private.side_effect = lambda _path: nullcontext((str(scratch), descriptor))
            ledger = {"jobs": {"request": {"request_id": "a" * 32, "state": "running"}}}
            store.capacity_snapshot.return_value = (ledger, 123)
            with self.assertRaisesRegex(ValueError, "running claim"):
                coordinator._assert_builder_work_settled()
            ledger["jobs"]["request"]["state"] = "queued"
            orphan = scratch / "interrupted-request"
            orphan.mkdir()
            with self.assertRaisesRegex(ValueError, "scratch is not empty"):
                coordinator._assert_builder_work_settled()
            orphan.rmdir()
            coordinator._assert_builder_work_settled()
            self.assertEqual(jobs.call_args.args, (str(self.root / "state/jobs.json"),))
            self.assertEqual(private.call_args.args, (str(scratch),))

    def test_busy_maintenance_leaves_drain_and_can_be_retried_after_work_stops(self):
        with coordinator.host_slot():
            with self.assertRaises(coordinator.CoordinatorBusy):
                with coordinator.maintenance():
                    self.fail("active work was interrupted")
        self.assertTrue(coordinator.drained())
        with self.assertRaises(coordinator.CoordinatorBusy):
            with coordinator.host_slot():
                pass
        with coordinator.maintenance():
            self.assertTrue(coordinator.drained())
        self.assertFalse(coordinator.drained())

    def test_unsafe_inode_and_permissions_are_refused(self):
        self.lock.chmod(0o666)
        with self.assertRaises(ValueError):
            coordinator.open_slot()
        self.lock.unlink()
        self.lock.symlink_to(self.root / "missing")
        with self.assertRaises((OSError, ValueError)):
            coordinator.open_slot()

    def test_nested_setup_maintenance_retains_outer_ownership(self):
        with coordinator.maintenance():
            with coordinator.maintenance():
                self.assertTrue(coordinator.drained())
            self.assertTrue(coordinator.drained())
        self.assertFalse(coordinator.drained())

    def test_runtime_activation_leaves_drain_until_setup_completes(self):
        with coordinator.maintenance(release_drain=False):
            self.assertTrue(coordinator.drained())
        self.assertTrue(coordinator.drained())
        with self.assertRaises(coordinator.CoordinatorBusy):
            with coordinator.host_slot():
                self.fail("work started between activation and setup")
        with coordinator.maintenance():
            self.assertTrue(coordinator.drained())
        self.assertFalse(coordinator.drained())

    def test_setup_cannot_clear_pending_reboot_or_unknown_drain_intent(self):
        drain = self.root / "drain"
        drain.write_bytes(b"basaltwater-reboot:00000000-0000-0000-0000-000000000001\n")
        drain.chmod(0o600)
        for content in (drain.read_bytes(), b"unknown retained intent"):
            drain.write_bytes(content)
            with self.assertRaisesRegex(ValueError, "recovery"):
                with coordinator.maintenance():
                    self.fail("setup overlapped pending shutdown")
            self.assertEqual(drain.read_bytes(), content)

    def test_scheduled_maintenance_defers_to_builds_and_excludes_new_work(self):
        from lib import maintenance_lock as scheduled

        with patch.object(coordinator, "LOCK", str(self.lock)), patch.object(
                scheduled, "SETUP_LOCK_FILE", str(self.root / "setup.lock")):
            with coordinator.host_slot():
                with scheduled.maintenance_lock() as acquired:
                    self.assertFalse(acquired)
            with scheduled.maintenance_lock() as acquired:
                self.assertTrue(acquired)
                with self.assertRaises(coordinator.CoordinatorBusy):
                    with coordinator.host_slot():
                        self.fail("scheduled maintenance overlapped a build")

    def test_explicit_host_restart_refuses_busy_build_then_retains_reboot_drain(self):
        from lib import maintenance_lock as scheduled, setup_reboot

        with patch.object(coordinator, "LOCK", str(self.lock)), \
             patch.object(scheduled, "SETUP_LOCK_FILE", str(self.root / "setup.lock")), \
             patch.object(scheduled, "_local_boot_id", return_value="00000000-0000-0000-0000-000000000001"), \
             patch.object(setup_reboot, "can_restart_system", return_value=True), \
             patch.object(setup_reboot, "run") as reboot:
            with coordinator.host_slot():
                self.assertEqual(setup_reboot._restart_local_host(), 1)
            reboot.assert_not_called()

            def request(*_args, **_kwargs):
                self.assertTrue((self.root / "drain").read_bytes().startswith(b"basaltwater-reboot:"))
                with self.assertRaises(coordinator.CoordinatorBusy), coordinator.host_slot():
                    self.fail("build overlapped reboot")
                with scheduled.maintenance_lock() as acquired:
                    self.assertFalse(acquired)
                return subprocess.CompletedProcess([], 0, "", "")

            reboot.side_effect = request
            self.assertEqual(setup_reboot._restart_local_host(), 0)
            reboot.assert_called_once()
            self.assertTrue((self.root / "drain").exists())
            with self.assertRaises(coordinator.CoordinatorBusy), coordinator.host_slot():
                self.fail("build admitted after reboot request")

    def test_failed_explicit_reboot_retains_intent_and_returns_failure(self):
        from lib import maintenance_lock as scheduled, setup_reboot

        with patch.object(coordinator, "LOCK", str(self.lock)), \
             patch.object(scheduled, "SETUP_LOCK_FILE", str(self.root / "setup.lock")), \
             patch.object(scheduled, "_local_boot_id", return_value="00000000-0000-0000-0000-000000000001"), \
             patch.object(setup_reboot, "can_restart_system", return_value=True), \
             patch.object(setup_reboot, "run", return_value=subprocess.CompletedProcess([], 1, "", "refused")):
            self.assertEqual(setup_reboot._restart_local_host(), 1)
            self.assertTrue((self.root / "drain").exists())
            with self.assertRaises(coordinator.CoordinatorBusy), coordinator.host_slot():
                self.fail("failed reboot silently reopened capacity")

    def test_external_vm_power_preparation_requires_idle_and_retains_drain_after_reply(self):
        from lib import maintenance_lock as scheduled, setup_reboot

        with patch.object(coordinator, "LOCK", str(self.lock)), \
             patch.object(scheduled, "SETUP_LOCK_FILE", str(self.root / "setup.lock")), \
             patch.object(scheduled, "_local_boot_id", return_value="00000000-0000-0000-0000-000000000001"):
            with coordinator.host_slot():
                self.assertEqual(setup_reboot._prepare_local_vm_power(), 1)
            self.assertFalse(coordinator.drained())
            self.assertEqual(setup_reboot._prepare_local_vm_power(), 0)
            self.assertTrue(coordinator.drained())
            self.assertEqual(self.lock.read_bytes(), b"")
            with self.assertRaises(coordinator.CoordinatorBusy), coordinator.host_slot():
                self.fail("build started before the external power request")


class LegacyWorkerGuardTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.unit = self.root / "etc/systemd/system/basaltwater-build-host.service"
        self.unit.parent.mkdir(parents=True)
        self.unit.write_text("[Service]\nExecStart=installed-worker\n")
        self.query = self.enterContext(patch.object(coordinator, "run"))

    def test_active_transitional_and_uncertain_queries_refuse_without_stopping(self):
        for state in ("active", "activating", "deactivating", "reloading", "unknown", ""):
            for status in (0, 1):
                with self.subTest(state=state, status=status):
                    self.query.return_value = subprocess.CompletedProcess(
                        [], status, f"LoadState=loaded\nActiveState={state}\n", "",
                    )
                    with self.assertRaisesRegex(RuntimeError, "legacy managed build-host"):
                        coordinator.reject_active_legacy_worker(self.root)
        self.assertTrue(all(call.args[0][:2] == ["systemctl", "show"] for call in self.query.call_args_list))
        self.query.side_effect = subprocess.TimeoutExpired("systemctl", 30)
        with self.assertRaisesRegex(RuntimeError, "Cannot confirm"):
            coordinator.reject_active_legacy_worker(self.root)

    def test_confirmed_stopped_worker_permits_first_upgrade(self):
        for state in ("inactive", "failed"):
            self.query.return_value = subprocess.CompletedProcess([], 0, f"LoadState=loaded\nActiveState={state}\n", "")
            coordinator.reject_active_legacy_worker(self.root)

    def test_only_installed_worker_with_leased_execution_can_bypass_query(self):
        installed = self.root / "opt/basaltwater/common/service_tools/build_host.py"
        installed.parent.mkdir(parents=True)
        lock = self.root / coordinator.LOCK.lstrip("/")
        lock.parent.mkdir(parents=True)
        lock.touch()
        self.query.return_value = subprocess.CompletedProcess([], 0, "LoadState=loaded\nActiveState=active\n", "")
        for source in ("# host_slot run_next\n", "def run_worker():\n    run_next()\n", "invalid python!"):
            installed.write_text(source)
            with self.assertRaises(RuntimeError):
                coordinator.reject_active_legacy_worker(self.root)
        installed.write_text((Path(__file__).parents[1] / "common/service_tools/build_host.py").read_text())
        self.query.reset_mock()
        coordinator.reject_active_legacy_worker(self.root)
        self.query.assert_not_called()

    def test_pre_package_move_coordinated_worker_bypasses_legacy_refusal(self):
        installed = self.root / "opt/basaltwater/common/service_tools/build_host.py"
        installed.parent.mkdir(parents=True)
        pre_move = (Path(__file__).parents[1] / "common/service_tools/build_host.py").read_text().replace(
            "lib.builds.coordinator", "lib.build_coordinator",
        )
        installed.write_text(pre_move)
        self.query.return_value = subprocess.CompletedProcess([], 0, "LoadState=loaded\nActiveState=active\n", "")
        with self.assertRaisesRegex(RuntimeError, "legacy managed build-host"):
            coordinator.reject_active_legacy_worker(self.root)
        lock = self.root / coordinator.LOCK.lstrip("/")
        lock.parent.mkdir(parents=True)
        lock.touch()
        self.query.reset_mock()
        coordinator.reject_active_legacy_worker(self.root)
        self.query.assert_not_called()

    def test_relocated_worker_upgrade_restarts_only_active_pre_move_services(self):
        installed = self.root / "opt/basaltwater/common/service_tools/build_host.py"
        installed.parent.mkdir(parents=True)
        current_source = (Path(__file__).parents[1] / "common/service_tools/build_host.py").read_text()
        lock = self.root / coordinator.LOCK.lstrip("/")
        lock.parent.mkdir(parents=True)
        lock.touch()

        # Current lib.builds.coordinator installs need no extra systemctl calls.
        installed.write_text(current_source)
        with coordinator.relocated_worker_upgrade(self.root):
            pass
        self.query.assert_not_called()

        # Pre-move installs stop active build services before replacement and start them after.
        installed.write_text(current_source.replace("lib.builds.coordinator", "lib.build_coordinator"))
        admit_unit = self.root / "etc/systemd/system/basaltwater-build-webhook-admission.service"
        admit_unit.write_text("[Service]\nExecStart=admit\n")
        recv_unit = self.root / "etc/systemd/system/basaltwater-build-webhooks.service"
        recv_unit.write_text("[Service]\nExecStart=receive\n")
        states = {
            "basaltwater-build-host.service": dict(LoadState="loaded", ActiveState="active", MainPID="101"),
            "basaltwater-build-webhook-admission.service": dict(LoadState="loaded", ActiveState="active", MainPID="102"),
            "basaltwater-build-webhooks.service": dict(LoadState="loaded", ActiveState="inactive", MainPID="0"),
        }
        events = []

        def systemctl(command, **_kwargs):
            if command[1] == "show":
                service = command[2]
                return subprocess.CompletedProcess(
                    command, 0, "\n".join(f"{k}={v}" for k, v in states[service].items()) + "\n", "",
                )
            events.append(command)
            if command[1] == "stop":
                for service in command[2:]:
                    states[service].update(ActiveState="inactive", MainPID="0")
            elif command[1] == "start":
                for service in command[2:]:
                    states[service].update(ActiveState="active", MainPID="200")
            return subprocess.CompletedProcess(command, 0, "", "")

        self.query.side_effect = systemctl
        with patch("sys.stdout", new_callable=io.StringIO), coordinator.relocated_worker_upgrade(self.root):
            events.append("replace")
            self.assertEqual(states["basaltwater-build-host.service"]["ActiveState"], "inactive")
            self.assertEqual(states["basaltwater-build-webhook-admission.service"]["ActiveState"], "inactive")
        self.assertEqual(events, [
            ["systemctl", "stop", "basaltwater-build-host.service", "basaltwater-build-webhook-admission.service"],
            "replace",
            ["systemctl", "start", "basaltwater-build-host.service", "basaltwater-build-webhook-admission.service"],
        ])

        # Failed runtime activation with an intact tree restores the stopped services under drain.
        events.clear()
        with patch("sys.stdout", new_callable=io.StringIO), self.assertRaisesRegex(OSError, "disk full"):
            with coordinator.relocated_worker_upgrade(self.root):
                raise OSError("disk full")
        self.assertEqual(events, [
            ["systemctl", "stop", "basaltwater-build-host.service", "basaltwater-build-webhook-admission.service"],
            ["systemctl", "start", "basaltwater-build-host.service", "basaltwater-build-webhook-admission.service"],
        ])

        # A failed or unconfirmed stop never replaces source and restores every service.
        for failure in ("command", "unconfirmed"):
            with self.subTest(failure=failure):
                events.clear()

                def failed_stop(command, **kwargs):
                    if command[1] != "stop":
                        return systemctl(command, **kwargs)
                    events.append(command)
                    states["basaltwater-build-host.service"].update(ActiveState="inactive", MainPID="0")
                    if failure == "command":
                        raise RuntimeError("stop failed")
                    return subprocess.CompletedProcess(command, 0, "", "")

                self.query.side_effect = failed_stop
                with patch("sys.stdout", new_callable=io.StringIO), \
                     self.assertRaisesRegex(RuntimeError, "stop failed|Could not confirm"):
                    with coordinator.relocated_worker_upgrade(self.root):
                        self.fail("runtime replaced after a failed stop")
                self.assertEqual([event[1] for event in events], ["stop", "start"])
                self.assertEqual(states["basaltwater-build-host.service"]["ActiveState"], "active")
        self.query.side_effect = systemctl

        # If activation failed without a remaining entrypoint, do not restart broken services.
        events.clear()
        with patch("sys.stdout", new_callable=io.StringIO), self.assertRaisesRegex(OSError, "recovery incomplete"):
            with coordinator.relocated_worker_upgrade(self.root):
                installed.unlink()
                raise OSError("recovery incomplete")
        self.assertEqual(events, [
            ["systemctl", "stop", "basaltwater-build-host.service", "basaltwater-build-webhook-admission.service"],
        ])

    def _legacy_worker_fixture(self) -> tuple[Path, Path, dict[str, str]]:
        from lib.builds.jobs import BuildJobStore

        self.root.chmod(0o755)
        for relative in (
            "etc", "etc/systemd", "etc/systemd/system", "etc/basaltwater",
            "opt", "opt/basaltwater", "opt/basaltwater/common", "opt/basaltwater/common/service_tools",
            "var", "var/lib", "var/lib/basaltwater", "var/lib/basaltwater/build-host",
        ):
            directory = self.root / relative
            directory.mkdir(exist_ok=True)
            directory.chmod(0o755)
        self.unit.write_text(
            "[Service]\n"
            f"{coordinator._BUILD_HOST_EXEC_START}\n"
            "KillMode=control-group\n"
        )
        self.unit.chmod(0o644)
        installed = self.root / "opt/basaltwater/common/service_tools/build_host.py"
        installed.write_text(
            "def run_worker(config, *, config_path, once=False):\n"
            "    from lib.build_jobs import BuildJobStore\n"
            "    from lib.build_worker import run_next\n"
            "    run_next(BuildJobStore('jobs.json'))\n"
        )
        etc = self.root / "etc/basaltwater/build-host"
        etc.mkdir(exist_ok=True)
        etc.chmod(0o700)
        config = etc / "config.json"
        config.write_text(json.dumps({"roots": {"state": "/var/lib/basaltwater/build-host/state"}}))
        config.chmod(0o600)
        state_dir = self.root / "var/lib/basaltwater/build-host/state"
        state_dir.mkdir(exist_ok=True)
        state_dir.chmod(0o700)
        store = BuildJobStore(str(state_dir / "jobs.json"))
        with store.worker() as lease:
            self.assertIsNone(lease.claim())
        worker_lock = state_dir / store.worker_lock_name
        systemd_state = dict(
            LoadState="loaded", ActiveState="active", SubState="running", MainPID="456",
            FragmentPath=str(self.unit), DropInPaths="", NeedDaemonReload="no",
            KillMode="control-group",
        )
        return state_dir, worker_lock, systemd_state

    def test_stop_idle_legacy_worker_waits_for_lock_then_stops_under_lock(self):
        _state_dir, worker_lock, systemd_state = self._legacy_worker_fixture()
        waits = []

        with worker_lock.open("rb") as job_lock:
            fcntl.flock(job_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def wait(seconds):
                waits.append(seconds)
                fcntl.flock(job_lock, fcntl.LOCK_UN)

            def systemctl(command, **_kwargs):
                if command[1] == "stop":
                    self.assertEqual(command, ["systemctl", "stop", "basaltwater-build-host.service"])
                    self.assertEqual(waits, [1])
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(job_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    systemd_state.update(ActiveState="inactive", SubState="dead", MainPID="0")
                    return subprocess.CompletedProcess(command, 0, "", "")
                return subprocess.CompletedProcess(
                    command, 0, "\n".join(f"{k}={v}" for k, v in systemd_state.items()) + "\n", "",
                )

            self.query.side_effect = systemctl
            with patch.object(coordinator.time, "sleep", side_effect=wait), \
                 patch("sys.stdout", new_callable=io.StringIO):
                coordinator.reject_active_legacy_worker(self.root, stop_idle=True)
            self.assertEqual(systemd_state["ActiveState"], "inactive")
            fcntl.flock(job_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_stop_idle_legacy_worker_refuses_running_claim_unverified_unit_or_timeout(self):
        state_dir, worker_lock, systemd_state = self._legacy_worker_fixture()

        def systemctl(command, **_kwargs):
            self.assertEqual(command[1], "show")
            return subprocess.CompletedProcess(
                command, 0, "\n".join(f"{k}={v}" for k, v in systemd_state.items()) + "\n", "",
            )

        self.query.side_effect = systemctl
        with patch.dict(systemd_state, DropInPaths="/etc/systemd/system/custom.conf"), \
             self.assertRaisesRegex(RuntimeError, "Cannot verify the legacy managed build-host worker unit"):
            coordinator.reject_active_legacy_worker(self.root, stop_idle=True)
        with patch.dict(systemd_state, NeedDaemonReload="yes"), \
             self.assertRaisesRegex(RuntimeError, "Cannot verify the legacy managed build-host worker unit"):
            coordinator.reject_active_legacy_worker(self.root, stop_idle=True)
        with worker_lock.open("rb") as job_lock, patch.object(coordinator, "WAIT_SECONDS", 0):
            fcntl.flock(job_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(RuntimeError, "still busy"):
                coordinator.reject_active_legacy_worker(self.root, stop_idle=True)

        # A retained running claim must refuse without stopping the worker.
        from lib.builds.jobs import BuildJobStore
        from tests.test_build_jobs import build_request

        store = BuildJobStore(str(state_dir / "jobs.json"))
        store.submit(build_request(), owner="controller")
        with store.worker() as lease:
            self.assertIsNotNone(lease.claim())
        with self.assertRaisesRegex(RuntimeError, "retained running build claim"):
            coordinator.reject_active_legacy_worker(self.root, stop_idle=True)


class InterruptedBuildTests(unittest.TestCase):
    """Settle a real ledger claim whose worker is gone."""

    class RootOs:
        """Only the coordinator believes that it runs as root."""

        def __getattr__(self, name):
            return getattr(os, name)

        def geteuid(self):
            return 0

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.slot = self.root / "slot.lock"
        self.slot.write_bytes(coordinator.INTERRUPTED_LEASE)
        state = self.root / "state"
        state.mkdir(mode=0o700)
        self.store = BuildJobStore(str(state / "jobs.json"))
        self.request = build_request("a" * 32, b"source")
        self.store.submit(self.request, owner="controller")
        self.store.submit(build_request("b" * 32, b"source"), owner="controller")
        with self.store.worker() as lease:
            lease.claim()
        for name, replacement in {
            "lib.builds.coordinator.os": self.RootOs(),
            "lib.builds.coordinator.open_slot": lambda: os.open(self.slot, os.O_RDWR),
            "common.service_tools.build_host.load_config": lambda: {
                "roots": {"state": str(state), "scratch": str(self.root / "scratch")}},
        }.items():
            self.enterContext(patch(name, replacement))
        self.stopped = self.enterContext(patch("lib.builds.execution.require_stopped"))
        self.reclaim = self.enterContext(patch("lib.builds.scratch.reclaim_scratch"))

    def state(self, digit="a"):
        return self.store.status(digit * 32, owner="controller")["state"]

    def test_settled_build_is_uncertain_and_queued_work_remains(self):
        result = coordinator.settle_interrupted_build("a" * 32)
        self.assertEqual((result["state"], result["reason"]), ("uncertain", "worker_interrupted"))
        self.assertEqual([call.args[0] for call in self.stopped.call_args_list],
                         ["basaltwater-build-host.service", f"basaltwater-build-{'a' * 32}.service"])
        self.reclaim.assert_called_once_with(
            str(self.root / "scratch"), "a" * 32,
            size_bytes=self.request["limits"]["scratch_bytes"], work_stopped=True)
        self.assertEqual(self.state("b"), "queued")
        # Capacity needs its own recovery and a confirmed reboot.
        self.assertEqual(self.slot.read_bytes(), coordinator.INTERRUPTED_LEASE)
        with self.assertRaisesRegex(ValueError, "no interrupted running claim"):
            coordinator.settle_interrupted_build("a" * 32)

    def test_unconfirmed_work_or_scratch_keeps_the_claim(self):
        for failing in (self.stopped, self.reclaim):
            failing.side_effect = RuntimeError("still running")
            with self.assertRaisesRegex(RuntimeError, "still running"):
                coordinator.settle_interrupted_build("a" * 32)
            self.assertEqual(self.state(), "running")
            failing.side_effect = None
        with patch.object(BuildJobStore, "_save", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                coordinator.settle_interrupted_build("a" * 32)
        self.assertEqual(self.state(), "running")
        self.assertEqual(coordinator.settle_interrupted_build("a" * 32)["state"], "uncertain")

    def test_active_capacity_worker_or_unknown_input_is_refused(self):
        with open(self.slot, "rb") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            with self.assertRaises(coordinator.CoordinatorBusy):
                coordinator.settle_interrupted_build("a" * 32)
        with self.store.worker(), self.assertRaisesRegex(RuntimeError, "already leased"):
            coordinator.settle_interrupted_build("a" * 32)
        for request_id, message in (("b" * 32, "no interrupted running claim"), ("../state", "Invalid build request")):
            with self.assertRaisesRegex(ValueError, message):
                coordinator.settle_interrupted_build(request_id)
        self.slot.write_bytes(b"unknown")
        with self.assertRaisesRegex(ValueError, "recognized interrupted"):
            coordinator.settle_interrupted_build("a" * 32)
        self.reclaim.assert_not_called()
        self.assertEqual(self.state(), "running")
