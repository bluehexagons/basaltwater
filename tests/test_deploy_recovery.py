"""Fault injection for release activation, persistence and interruption."""

from __future__ import annotations

import errno
from itertools import product
import json
import os
import sqlite3
from pathlib import Path
import tempfile
import unittest
from unittest.mock import ANY, patch
from subprocess import CompletedProcess

from lib.atomic_io import exchange_paths
from lib.deployment import DeploymentOrchestrator
from lib.unit_transaction import UnitRecoveryError
from lib.operation_state import OperationStateError, OperationStateStore
from lib.project_manifest import parse_manifest
from lib.remote_utils import CommandTimeoutError
from lib.systemd_service import generate_managed_service


def two_renames(first, second):
    """Stand in for a filesystem that cannot swap two directories."""
    return False


SWAPS = (exchange_paths, two_renames)


class TestDeploymentUnitOwnership(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.base = self.root / 'www'
        self.source = self.root / 'source'
        self.source.mkdir()
        (self.source / 'index.html').write_text('new')
        self.units = self.root / 'units'
        self.units.mkdir()
        self.orchestrator = DeploymentOrchestrator(base_dir=str(self.base))
        self.dest = self.base / 'foo'
        self.dest.mkdir(parents=True)
        (self.dest / 'index.html').write_text('old')
        self.runner = patch('lib.deployment.run', side_effect=lambda command, **kwargs:
                            CompletedProcess(command, 0, '', ''))
        self.run = self.runner.start()
        self.addCleanup(self.runner.stop)
        mocked = patch('lib.deployment.SYSTEMD_UNIT_DIR', str(self.units))
        mocked.start()
        self.addCleanup(mocked.stop)
        build = patch.object(self.orchestrator, '_ensure_build_user')
        self.build_user = build.start()
        self.addCleanup(build.stop)
        state = patch('lib.deployment.inspect_unit_state', return_value={
            'LoadState': 'loaded', 'ActiveState': 'active', 'UnitFileState': 'enabled',
        })
        state.start()
        self.addCleanup(state.stop)
        self.foreign_name = self.write_unit('foo-bar', 'api')
        self.foreign_path = self.units / (self.foreign_name + '.service')
        self.foreign_content = self.foreign_path.read_bytes()

    def write_unit(self, app, component):
        manifest = parse_manifest({'version': 1, 'components': [{
            'name': component, 'type': 'service', 'domain': 'example.test',
            'exec': '/bin/true', 'port': 8123,
        }]})
        release = str(self.base / app)
        name, user = self.orchestrator._service_identity(release, manifest.components[0])
        content = generate_managed_service(
            name, '/bin/true', release, user, user,
            description=f'basaltwater.json service: {component}',
            writable_paths=[self.orchestrator._component_data_dir(release, manifest.components[0])],
        )
        (self.units / (name + '.service')).write_text(content)
        return name

    def test_stale_cleanup_only_retires_services_owned_by_this_release(self):
        own_name = self.write_unit('foo', 'api')
        manifest = parse_manifest({'version': 1, 'components': [{
            'name': 'site', 'type': 'static', 'domain': 'example.test', 'output': '.',
        }]})

        def cleanup(name, *, record_additional_runtime):
            (self.units / (name + '.service')).unlink()

        with patch.object(self.orchestrator, '_stop_app_unit', return_value=True) as stop, patch(
            'lib.deployment.cleanup_service', side_effect=cleanup,
        ) as remove:
            self.orchestrator.deploy_manifest(manifest, str(self.source), None, '/foo',
                                              'https://example.test/foo.git', 'new', keep_source=True)
        stop.assert_called_once_with(own_name)
        remove.assert_called_once_with(own_name, record_additional_runtime=ANY)
        self.assertEqual(self.foreign_path.read_bytes(), self.foreign_content)
        self.assertEqual((self.dest / 'index.html').read_text(), 'new')

    def test_static_deployment_does_not_mistake_shared_prefix_for_ownership(self):
        self.orchestrator.deploy_from_archive(str(self.source), None, '/foo', 'https://example.test/foo.git', 'new')
        self.assertEqual(self.foreign_path.read_bytes(), self.foreign_content)
        self.assertEqual((self.dest / 'index.html').read_text(), 'new')

    def test_colliding_service_name_is_rejected_before_build_or_service_changes(self):
        manifest = parse_manifest({'version': 1, 'components': [{
            'name': 'bar-api', 'type': 'service', 'domain': 'example.test',
            'exec': '/bin/true', 'port': 8123,
        }]})
        incoming_name, _user = self.orchestrator._service_identity(str(self.dest), manifest.components[0])
        self.assertEqual(incoming_name, self.foreign_name)
        with patch.object(self.orchestrator, '_install_service_component') as install, patch.object(
            self.orchestrator, '_stop_app_unit', return_value=True,
        ) as stop:
            with self.assertRaisesRegex(RuntimeError, 'owned by this deployment'):
                self.orchestrator.deploy_manifest(manifest, str(self.source), None, '/foo',
                                                  'https://example.test/foo.git', 'new', keep_source=True)
        self.build_user.assert_not_called()
        install.assert_not_called()
        stop.assert_not_called()
        self.run.assert_not_called()
        self.assertEqual(self.foreign_path.read_bytes(), self.foreign_content)
        self.assertEqual((self.dest / 'index.html').read_text(), 'old')

    def test_failed_release_rollback_preserves_other_applications_units(self):
        manifest = parse_manifest({'version': 1, 'components': [{
            'name': 'site', 'type': 'static', 'domain': 'example.test', 'output': '.',
        }]})
        with patch('lib.deploy_utils.write_json_atomic', side_effect=OSError('metadata failed')), patch(
            'lib.deployment.cleanup_service',
        ) as cleanup:
            with self.assertRaisesRegex(OSError, 'metadata failed'):
                self.orchestrator.deploy_manifest(manifest, str(self.source), None, '/foo',
                                                  'https://example.test/foo.git', 'new', keep_source=True)
        cleanup.assert_not_called()
        self.assertEqual(self.foreign_path.read_bytes(), self.foreign_content)
        self.assertEqual((self.dest / 'index.html').read_text(), 'old')

    def test_persistent_paths_prove_ownership_with_external_working_directory(self):
        own_name = self.write_unit('foo', 'worker')
        unit = self.units / (own_name + '.service')
        unit.write_text(unit.read_text().replace(f'WorkingDirectory={self.dest}', 'WorkingDirectory=/opt/runtime'))
        self.assertEqual(self.orchestrator._app_unit_names(str(self.dest)), {own_name})

    def test_unmanaged_name_collision_is_rejected_even_with_matching_working_directory(self):
        own_name = self.write_unit('foo', 'api')
        unit = self.units / (own_name + '.service')
        unit.write_text(unit.read_text().replace('Description=basaltwater.json service: api', 'Description=operator service'))
        manifest = parse_manifest({'version': 1, 'components': [{
            'name': 'api', 'type': 'service', 'domain': 'example.test', 'exec': '/bin/true', 'port': 8123,
        }]})
        self.assertEqual(self.orchestrator._app_unit_names(str(self.dest)), set())
        with self.assertRaisesRegex(RuntimeError, 'owned by this deployment'):
            self.orchestrator._assert_manifest_unit_ownership(manifest, str(self.dest))

    def test_matching_activators_are_rejected_before_build_or_service_changes(self):
        own_name = self.write_unit('foo', 'api')
        service = {'name': 'api', 'type': 'service', 'domain': 'example.test',
                   'exec': '/bin/true', 'port': 8123}
        static = {'name': 'site', 'type': 'static', 'domain': 'example.test', 'output': '.'}
        for kind, component in (('timer', static), ('path', static), ('socket', service)):
            with self.subTest(kind=kind):
                activator = self.units / f'{own_name}.{kind}'
                activator.write_text('operator-owned activator')
                old_service = (self.units / f'{own_name}.service').read_bytes()
                manifest = parse_manifest({'version': 1, 'components': [component]})
                try:
                    with patch.object(self.orchestrator, '_stop_app_unit') as stop, patch.object(
                        self.orchestrator, '_install_service_component',
                    ) as install, patch('lib.deployment.cleanup_service') as cleanup:
                        with self.assertRaisesRegex(RuntimeError, 'activator'):
                            self.orchestrator.deploy_manifest(
                                manifest, str(self.source), None, '/foo',
                                'https://example.test/foo.git', 'new', keep_source=True,
                            )
                    stop.assert_not_called()
                    install.assert_not_called()
                    cleanup.assert_not_called()
                    self.build_user.assert_not_called()
                    self.run.assert_not_called()
                    self.assertEqual(activator.read_text(), 'operator-owned activator')
                    self.assertEqual((self.units / f'{own_name}.service').read_bytes(), old_service)
                    self.assertEqual((self.dest / 'index.html').read_text(), 'old')
                finally:
                    activator.unlink()


class TestReleaseRecovery(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.base = self.root / "www"
        self.source = self.root / "source"
        self.source.mkdir()
        (self.source / "index.html").write_text("new")
        self.dest = self.base / "example_com"
        self.dest.mkdir(parents=True)
        (self.dest / "index.html").write_text("old")
        self.orchestrator = DeploymentOrchestrator(base_dir=str(self.base))
        self.state = self.base / ".basaltwater_shared" / "example_com"
        unit_dir = self.root / 'systemd'
        unit_dir.mkdir()
        units = patch('lib.deployment.SYSTEMD_UNIT_DIR', str(unit_dir))
        units.start()
        self.addCleanup(units.stop)
        self.manifest = parse_manifest({"version": 1, "components": [{
            "name": "site", "type": "static", "domain": "example.com", "output": ".",
        }]})
        self.run = patch("lib.deployment.run", side_effect=lambda command, **kwargs:
                         CompletedProcess(command, 3 if "is-active" in command else 0, "", ""))
        self.run.start()
        self.addCleanup(self.run.stop)
        inspection = patch('lib.unit_transaction.run', side_effect=lambda command, **kwargs:
                           CompletedProcess(command, 0,
                               'LoadState=loaded\nActiveState=inactive\nSubState=dead\nUnitFileState=enabled', ''))
        inspection.start()
        self.addCleanup(inspection.stop)
        self.units = patch.object(self.orchestrator, "_app_unit_snapshots", return_value={})
        self.units.start()
        self.addCleanup(self.units.stop)
        inventory = patch.object(self.orchestrator, "_app_unit_names", return_value=set())
        inventory.start()
        self.addCleanup(inventory.stop)

    def deploy(self, *, manifest=False, keep_source=True):
        args = (str(self.source), "example.com", "/", "https://example.test/site.git", "new")
        if manifest:
            return self.orchestrator.deploy_manifest(self.manifest, *args, keep_source=keep_source)
        return self.orchestrator.deploy_from_archive(*args)

    def test_static_metadata_failure_restores_last_release(self):
        with patch("lib.deploy_utils.write_json_atomic", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.deploy()
        self.assertEqual((self.dest / "index.html").read_text(), "old")
        self.assertFalse((self.state / "static-operation.json").exists())
        self.assertEqual(list(self.base.glob("*.failed-*")), [])

    def test_static_deploy_refuses_to_overwrite_a_managed_service_release(self):
        with patch.object(self.orchestrator, "_app_unit_names", return_value={"app-example_com-api"}), patch(
            "lib.deployment.run",
        ) as command:
            with self.assertRaisesRegex(RuntimeError, "retire those services"):
                self.deploy()
        self.assertEqual((self.dest / "index.html").read_text(), "old")
        command.assert_not_called()
        self.assertFalse((self.state / "static-operation.json").exists())

    def test_static_first_release_metadata_failure_removes_failed_activation(self):
        (self.dest / "index.html").unlink()
        self.dest.rmdir()
        with patch("lib.deploy_utils.write_json_atomic", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.deploy()
        self.assertFalse(self.dest.exists())
        self.assertFalse((self.state / "static-operation.json").exists())

    def test_activation_rename_failure_recovers_displaced_release(self):
        # After a swap, the failed rename would have named the old release's backup.
        rename = os.rename
        for manifest, swap in product((False, True), SWAPS):
            with self.subTest(manifest=manifest, swap=swap.__name__):
                failures = ["activation failed"]

                def fail(source, target):
                    if ".build-" in str(source) and failures:
                        raise OSError(failures.pop())
                    return rename(source, target)

                with patch("lib.deployment.exchange_paths", swap), patch("lib.deployment.os.rename", side_effect=fail):
                    with self.assertRaisesRegex(OSError, "activation failed"):
                        self.deploy(manifest=manifest)
                self.assertEqual((self.dest / "index.html").read_text(), "old")
                self.assertEqual(list(self.dest.parent.glob(".example_com.*")), [])
                self.assertEqual(list(self.state.glob("*-operation.json")), [])

    def test_unnamed_backup_is_recorded_when_a_swapped_release_cannot_be_restored(self):
        rename = os.rename

        def fail(source, target):
            if ".build-" in str(source):
                raise OSError("backup unavailable")
            return rename(source, target)

        for manifest in (False, True):
            with self.subTest(manifest=manifest):
                with patch("lib.deployment.os.rename", side_effect=fail):
                    with self.assertRaisesRegex(RuntimeError, "recovery was incomplete"):
                        self.deploy(manifest=manifest)
                store = OperationStateStore(str(self.state / f"{'manifest' if manifest else 'static'}-operation.json"))
                record = store.load()
                self.assertEqual(record.status, "recovery_required")
                previous = Path(record.context["backup_path"])
                self.assertEqual((previous / "index.html").read_text(), "old")
                self.assertNotEqual(previous.stat().st_ino, record.context["release_inode"])
                self.assertEqual(Path(record.context["failed_path"]).stat().st_ino, record.context["release_inode"])
                previous.rename(self.dest)  # Reconcile as an operator would before the next case.
                os.unlink(store.path)

    def test_activation_sync_failure_after_rename_restores_previous_tree(self):
        from lib.atomic_io import rename_path_durable
        for manifest, swap in product((False, True), SWAPS):
            with self.subTest(manifest=manifest, swap=swap.__name__):
                def rename(source, destination):
                    rename_path_durable(source, destination)
                    if ".build-" in source:
                        raise OSError("activation fsync failed")

                with patch("lib.deployment.rename_path_durable", side_effect=rename), patch(
                    "lib.deployment.exchange_paths", swap,
                ), patch.object(self.orchestrator, "_restore_app_units"):
                    with self.assertRaisesRegex(OSError, "activation fsync failed"):
                        self.deploy(manifest=manifest)
                self.assertEqual((self.dest / "index.html").read_text(), "old")
                marker = "manifest-operation.json" if manifest else "static-operation.json"
                self.assertFalse((self.state / marker).exists())

    def test_static_failed_restore_retains_both_trees_and_blocks_manifest(self):
        rename = os.rename

        def fail(source, target):
            if ".previous-" in str(source):
                raise OSError("restore failed")
            return rename(source, target)

        with patch("lib.deploy_utils.write_json_atomic", side_effect=OSError("disk full")), patch(
            "lib.deployment.os.rename", side_effect=fail,
        ):
            with self.assertRaisesRegex(RuntimeError, "recovery was incomplete"):
                self.deploy()
        record = OperationStateStore(str(self.state / "static-operation.json")).load()
        self.assertEqual(record.status, "recovery_required")
        self.assertEqual((Path(record.context["backup_path"]) / "index.html").read_text(), "old")
        self.assertEqual((Path(record.context["failed_path"]) / "index.html").read_text(), "new")
        with self.assertRaisesRegex(OperationStateError, "Unfinished static_deploy"):
            self.deploy(manifest=True)

    def test_rollback_marker_write_failure_still_attempts_release_restore(self):
        transition = OperationStateStore.transition
        for manifest in (False, True):
            with self.subTest(manifest=manifest):
                def fail(store, operation_id, phase, **kwargs):
                    if phase in {"rolling-back", "recovery"}:
                        raise OSError("marker storage unavailable")
                    return transition(store, operation_id, phase, **kwargs)

                with patch.object(OperationStateStore, "transition", fail), patch(
                    "lib.deploy_utils.write_json_atomic", side_effect=OSError("metadata unavailable"),
                ), patch.object(self.orchestrator, "_restore_app_units"):
                    with self.assertRaisesRegex(RuntimeError, "recovery was incomplete"):
                        self.deploy(manifest=manifest)
                self.assertEqual((self.dest / "index.html").read_text(), "old")
                filename = "manifest-operation.json" if manifest else "static-operation.json"
                self.assertTrue((self.state / filename).exists())
                store = OperationStateStore(str(self.state / filename))
                store.complete(store.load().operation_id, outcome="rolled_back")

    def test_full_disk_after_activation_restores_the_release_without_new_directories(self):
        real_write, real_mkdtemp = OperationStateStore._write, tempfile.mkdtemp

        def full():
            # The new tree holds the last free space wherever it was moved.
            return any((path / "index.html").read_text() == "new"
                       for path in self.base.iterdir() if (path / "index.html").exists())

        def write(store, record):
            if full() and record.phase not in {"staging", "building", "activating"}:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_write(store, record)

        def mkdtemp(*args, **kwargs):
            if full():
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_mkdtemp(*args, **kwargs)

        for manifest in (False, True):
            with self.subTest(manifest=manifest), patch.object(OperationStateStore, "_write", write), patch(
                "tempfile.mkdtemp", mkdtemp,
            ), patch.object(self.orchestrator, "_restore_app_units") as restore:
                with self.assertRaisesRegex(OSError, "No space left"):
                    self.deploy(manifest=manifest)
                self.assertEqual(restore.called, manifest)
                self.assertEqual((self.dest / "index.html").read_text(), "old")
                self.assertEqual(list(self.state.glob("*-operation.json")), [])
                self.assertEqual(list(self.base.glob(".example_com.*")), [])
        self.deploy()
        self.assertEqual((self.dest / "index.html").read_text(), "new")

    def test_static_interruption_retains_staging_and_blocks_both_entrypoints(self):
        with patch.object(self.orchestrator, "_copy_deployment_source", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.deploy()
        record = OperationStateStore(str(self.state / "static-operation.json")).load()
        self.assertEqual(record.phase, "staging")
        self.assertTrue(Path(record.context["staging_path"]).is_dir())
        for manifest in (False, True):
            with self.subTest(manifest=manifest), self.assertRaises(OperationStateError):
                self.deploy(manifest=manifest)
        self.assertEqual((self.dest / "index.html").read_text(), "old")

    def test_manifest_interruption_retains_staging_and_blocks_static(self):
        with patch.object(self.orchestrator, "_run_component_build", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.deploy(manifest=True)
        record = OperationStateStore(str(self.state / "manifest-operation.json")).load()
        self.assertTrue(Path(record.context["staging_path"]).is_dir())
        with self.assertRaisesRegex(OperationStateError, "Unfinished manifest_deploy"):
            self.deploy()

    def test_manifest_metadata_failure_restores_port_state(self):
        self.state.mkdir(parents=True)
        ports = self.state / "manifest-ports.json"
        for previous in (None, {"previous": 8123}):
            with self.subTest(previous=previous):
                if previous is not None:
                    ports.write_text(json.dumps(previous))
                with patch("lib.deploy_utils.write_json_atomic", side_effect=OSError("disk full")), patch.object(
                    self.orchestrator, "_restore_app_units",
                ):
                    with self.assertRaisesRegex(OSError, "disk full"):
                        self.deploy(manifest=True)
                self.assertEqual(json.loads(ports.read_text()) if ports.exists() else None, previous)
                self.assertEqual((self.dest / "index.html").read_text(), "old")
                self.assertFalse((self.state / "manifest-operation.json").exists())

    def test_manifest_stop_timeout_restarts_previous_service(self):
        snapshot = {"old-api": {"state": {"ActiveState": "active"}}}
        with patch.object(self.orchestrator, "_app_unit_snapshots", return_value=snapshot), patch.object(
            self.orchestrator, "_stop_app_unit", side_effect=CommandTimeoutError("systemctl stop old-api", 1),
        ), patch.object(self.orchestrator, "_restart_app_units") as restart:
            with self.assertRaises(CommandTimeoutError):
                self.deploy(manifest=True)
        restart.assert_called_once_with(["old-api"])
        self.assertEqual((self.dest / "index.html").read_text(), "old")
        self.assertFalse((self.state / "manifest-operation.json").exists())

    def test_source_cleanup_failure_preserves_successful_manifest(self):
        from lib import deployment
        remove = deployment.shutil.rmtree

        def fail(path, *args, **kwargs):
            if path == str(self.source):
                raise OSError("source busy")
            return remove(path, *args, **kwargs)

        with patch("lib.deployment.shutil.rmtree", side_effect=fail):
            self.deploy(manifest=True, keep_source=False)
        self.assertEqual((self.dest / "index.html").read_text(), "new")
        self.assertTrue(self.source.exists())
        self.assertFalse((self.state / "manifest-operation.json").exists())

    def test_manifest_restore_sync_failure_still_restores_service_units(self):
        from lib.atomic_io import rename_path_durable

        def rename(source, destination):
            rename_path_durable(source, destination)
            if ".previous-" in source:
                raise OSError("restore sync failed")

        with (
            patch("lib.deployment.rename_path_durable", side_effect=rename),
            patch("lib.deploy_utils.write_json_atomic", side_effect=OSError("metadata failed")),
            patch.object(self.orchestrator, "_restore_app_units") as restore,
        ):
            with self.assertRaisesRegex(RuntimeError, "recovery was incomplete"):
                self.deploy(manifest=True)
        self.assertEqual((self.dest / "index.html").read_text(), "old")
        restore.assert_called_once_with(str(self.dest), {})
        self.assertTrue((self.state / "manifest-operation.json").exists())

    def test_release_flush_failure_restores_tree_before_discarding_backup(self):
        for manifest in (False, True):
            with self.subTest(manifest=manifest):
                with patch("lib.deployment.fsync_tree", side_effect=OSError("release flush failed")), patch.object(
                    self.orchestrator, "_restore_app_units",
                ):
                    with self.assertRaisesRegex(OSError, "release flush failed"):
                        self.deploy(manifest=manifest)
                self.assertEqual((self.dest / "index.html").read_text(), "old")
                marker = "manifest-operation.json" if manifest else "static-operation.json"
                self.assertFalse((self.state / marker).exists())

    def test_failed_port_restore_retains_rejected_release(self):
        self.state.mkdir(parents=True)
        ports = self.state / "manifest-ports.json"
        ports.write_text('{"previous": 8123}')
        from lib.atomic_io import write_json_atomic

        def write(path, value, **kwargs):
            if path == str(ports) and value == {"previous": 8123}:
                raise OSError("port restoration failed")
            return write_json_atomic(path, value, **kwargs)

        with (
            patch("lib.deployment.write_json_atomic", side_effect=write),
            patch("lib.deploy_utils.write_json_atomic", side_effect=OSError("metadata failed")),
            patch.object(self.orchestrator, "_restore_app_units"),
        ):
            with self.assertRaisesRegex(RuntimeError, "recovery was incomplete"):
                self.deploy(manifest=True)
        record = OperationStateStore(str(self.state / "manifest-operation.json")).load()
        self.assertEqual((Path(record.context["failed_path"]) / "index.html").read_text(), "new")
        self.assertEqual((self.dest / "index.html").read_text(), "old")

    def test_failed_rollback_completion_retains_rejected_release_and_marker(self):
        with patch.object(OperationStateStore, "complete", side_effect=OSError("completion failed")), patch.object(
            self.orchestrator, "_restore_app_units",
        ):
            with self.assertRaisesRegex(OSError, "completion failed"):
                self.deploy(manifest=True)
        record = OperationStateStore(str(self.state / "manifest-operation.json")).load()
        self.assertEqual((Path(record.context["failed_path"]) / "index.html").read_text(), "new")
        self.assertEqual((self.dest / "index.html").read_text(), "old")

    def test_nested_unit_recovery_keeps_manifest_marker_after_tree_restoration(self):
        self.manifest = parse_manifest({"version": 1, "components": [{
            "name": "api", "type": "service", "domain": "example.com",
            "exec": "/bin/true", "port": 8123,
        }]})
        unit_marker = self.root / "unit-operation.json"
        unit_store = OperationStateStore(str(unit_marker))
        record = unit_store.begin("unit-replacement", "units", "staging")
        unit_store.transition(record.operation_id, "rollback-failed", status="recovery_required")
        unit_store.close()
        with (
            patch.object(self.orchestrator, "_install_service_component", side_effect=UnitRecoveryError(
                str(unit_marker), str(self.root / "unit-backup"),
            )),
            patch.object(self.orchestrator, "_restore_app_units") as restore,
        ):
            with self.assertRaisesRegex(RuntimeError, "Systemd rollback needs recovery"):
                self.deploy(manifest=True)
        restore.assert_called_once_with(str(self.dest), {})
        self.assertEqual((self.dest / "index.html").read_text(), "old")
        manifest_record = OperationStateStore(str(self.state / "manifest-operation.json")).load()
        self.assertEqual(manifest_record.status, "recovery_required")
        self.assertTrue(Path(manifest_record.context["failed_path"]).is_dir())
        self.assertEqual(unit_store.load().operation_id, record.operation_id)
        with self.assertRaises(OperationStateError):
            self.deploy(manifest=True)

    def test_reporting_failure_after_commit_cannot_undo_activation(self):
        def output(message):
            if "Manifest deployed" in message or "Repository deployed" in message:
                raise BrokenPipeError("output disconnected")

        for manifest in (False, True):
            with self.subTest(manifest=manifest):
                with patch("builtins.print", side_effect=output), patch.object(
                    self.orchestrator, "_restore_app_units",
                ) as restore:
                    with self.assertRaises(BrokenPipeError):
                        self.deploy(manifest=manifest)
                self.assertEqual((self.dest / "index.html").read_text(), "new")
                restore.assert_not_called()

    def test_source_and_release_overlap_is_rejected_before_mutation(self):
        for source in (self.dest, self.base, self.dest / "nested"):
            source.mkdir(exist_ok=True)
            for manifest in (False, True):
                with self.subTest(source=source, manifest=manifest):
                    args = (str(source), "example.com", "/", "https://example.test/site.git", "new")
                    with self.assertRaisesRegex(ValueError, "overlap"):
                        if manifest:
                            self.orchestrator.deploy_manifest(self.manifest, *args)
                        else:
                            self.orchestrator.deploy_from_archive(*args)
                    self.assertEqual((self.dest / "index.html").read_text(), "old")
                    self.assertFalse(self.state.exists())

    def test_reserved_state_destination_is_rejected_before_lock_or_mutations(self):
        shared = self.base / '.basaltwater_shared'
        other_data = shared / 'other-app' / 'api' / 'data'
        other_data.mkdir(parents=True)
        database = other_data / 'database'
        database.write_bytes(b'preserve application state')
        before = sorted(str(path.relative_to(shared)) for path in shared.rglob('*'))
        with patch.object(self.orchestrator, '_open_deployment_lock') as lock, patch(
            'lib.deployment.run',
        ) as command, patch('lib.deployment.rename_path_durable') as rename:
            for manifest in (False, True):
                with self.subTest(manifest=manifest):
                    args = (str(self.source), None, '/.basaltwater_shared',
                            'https://example.test/site.git', 'new')
                    with self.assertRaisesRegex(ValueError, 'deployment state'):
                        if manifest:
                            self.orchestrator.deploy_manifest(self.manifest, *args)
                        else:
                            self.orchestrator.deploy_from_archive(*args)
            lock.assert_not_called()
            command.assert_not_called()
            rename.assert_not_called()
        self.assertEqual(database.read_bytes(), b'preserve application state')
        self.assertEqual(sorted(str(path.relative_to(shared)) for path in shared.rglob('*')), before)

    def test_source_special_file_is_rejected_before_copying_its_contents(self):
        os.mkfifo(self.source / "pipe")
        for manifest in (False, True):
            with self.subTest(manifest=manifest):
                with self.assertRaisesRegex(ValueError, "must be regular"):
                    self.deploy(manifest=manifest)
                self.assertEqual((self.dest / "index.html").read_text(), "old")
                marker = "manifest-operation.json" if manifest else "static-operation.json"
                self.assertFalse((self.state / marker).exists())

    def test_symlink_release_is_rejected_without_changing_link_target(self):
        (self.dest / "index.html").unlink()
        self.dest.rmdir()
        self.dest.symlink_to(self.source, target_is_directory=True)
        for manifest in (False, True):
            with self.subTest(manifest=manifest), self.assertRaisesRegex(ValueError, "not a link"):
                self.deploy(manifest=manifest)
        self.assertEqual((self.source / "index.html").read_text(), "new")

    def test_one_unit_restore_failure_does_not_skip_other_services(self):
        state = {"LoadState": "loaded", "ActiveState": "active", "UnitFileState": "enabled"}
        file = {"content": "old unit", "mode": 0o644, "uid": os.getuid(), "gid": os.getgid()}
        snapshots = {name: {"file": file, "state": state} for name in ("old-api", "old-worker")}
        units = self.root / "units"
        units.mkdir()
        from lib.atomic_io import write_text_atomic

        def write(path, **kwargs):
            if path.endswith("old-api.service"):
                raise OSError("unit restoration failed")
            write_text_atomic(path, **kwargs)

        with (
            patch("lib.deployment.SYSTEMD_UNIT_DIR", str(units)),
            patch("lib.deployment.write_text_atomic", side_effect=write),
            patch("lib.deployment.inspect_unit_state", return_value=state),
            patch.object(self.orchestrator, "_app_unit_names", return_value=set(snapshots)),
            patch.object(self.orchestrator, "_restart_app_units") as restart,
        ):
            with self.assertRaisesRegex(RuntimeError, "recovery was incomplete"):
                self.orchestrator._restore_app_units(str(self.dest), snapshots)
        self.assertEqual((units / "old-worker.service").read_text(), "old unit")
        restart.assert_called_once_with(["old-worker"])

    def test_new_unit_cleanup_failure_does_not_skip_old_service_restoration(self):
        state = {"LoadState": "loaded", "ActiveState": "active", "UnitFileState": "enabled"}
        snapshots = {"old-api": {"state": state, "file": {"content": "old unit"}}}
        with (
            patch("lib.deployment.write_text_atomic") as write,
            patch("lib.deployment.cleanup_service", side_effect=OSError("cleanup failed")),
            patch("lib.deployment.inspect_unit_state", return_value=state),
            patch.object(self.orchestrator, "_app_unit_names", return_value={"new-api", "old-api"}),
            patch.object(self.orchestrator, "_restart_app_units") as restart,
        ):
            with self.assertRaisesRegex(RuntimeError, "cleanup failed"):
                self.orchestrator._restore_app_units(str(self.dest), snapshots)
        write.assert_called_once()
        restart.assert_called_once_with(["old-api"])

    def test_service_restart_timeout_does_not_skip_remaining_units(self):
        def run(command, **kwargs):
            if command == "systemctl restart first.service":
                raise CommandTimeoutError(command, 1)
            return CompletedProcess(command, 0, "", "")

        with patch("lib.deployment.run", side_effect=run) as command:
            with self.assertRaisesRegex(RuntimeError, "first.service recovery failed"):
                self.orchestrator._restart_app_units(["first", "second"])
        self.assertIn("systemctl restart second.service", [call.args[0] for call in command.call_args_list])

    def test_failed_tree_restore_does_not_restart_old_units_against_new_release(self):
        from lib.atomic_io import rename_path_durable

        def rename(source, destination):
            if ".previous-" in source or ".failed-" in destination:
                raise OSError("restoration unavailable")
            rename_path_durable(source, destination)

        with (
            patch("lib.deployment.rename_path_durable", side_effect=rename),
            patch("lib.deploy_utils.write_json_atomic", side_effect=OSError("metadata failed")),
            patch.object(self.orchestrator, "_restore_app_units") as restore,
        ):
            with self.assertRaisesRegex(RuntimeError, "recovery was incomplete"):
                self.deploy(manifest=True)
        restore.assert_not_called()
        self.assertEqual((self.dest / "index.html").read_text(), "new")


class TestManifestQuiescence(unittest.TestCase):
    """Exercise real unit snapshots, SQLite backup and release rollback offline."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / 'source'
        self.source.mkdir()
        (self.source / 'index.html').write_text('new')
        self.base = self.root / 'www'
        self.dest = self.base / 'example_com'
        self.dest.mkdir(parents=True)
        (self.dest / 'index.html').write_text('old')
        self.metadata = self.dest / '.deploy_metadata.json'
        self.metadata.write_text('{"git_url":"old-url","commit_hash":"old"}')
        self.old_metadata = self.metadata.read_bytes()
        self.orchestrator = DeploymentOrchestrator(base_dir=str(self.base))
        self.manifest = parse_manifest({'version': 1, 'components': [{
            'name': 'api', 'type': 'service', 'domain': 'example.com',
            'exec': '/bin/true', 'port': 8090,
            'sqlite_backup': '{{data_dir}}/app.sqlite3',
        }]})
        component = self.manifest.components[0]
        self.name, user = self.orchestrator._service_identity(str(self.dest), component)
        self.units = self.root / 'units'
        self.units.mkdir()
        self.unit_path = self.units / (self.name + '.service')
        self.old_unit = generate_managed_service(
            self.name, '/bin/true', str(self.dest), user, user,
            description='basaltwater.json service: api',
            writable_paths=[self.orchestrator._component_data_dir(str(self.dest), component)],
        )
        self.unit_path.write_text(self.old_unit)
        self.unit_path.chmod(0o640)
        self.state_dir = Path(self.orchestrator._get_persistent_root(self.dest.name))
        data = Path(self.orchestrator._component_data_dir(str(self.dest), component))
        data.mkdir(parents=True)
        with sqlite3.connect(data / 'app.sqlite3') as database:
            database.execute('CREATE TABLE demo (value INTEGER)')
            database.execute('INSERT INTO demo VALUES (7)')
        self.ports = self.state_dir / 'manifest-ports.json'
        self.ports.write_text('{"api":8123}')
        self.unit_state = {
            'LoadState': 'loaded', 'ActiveState': 'activating',
            'SubState': 'auto-restart', 'UnitFileState': 'enabled',
        }
        self.commands = []
        self.leave_restart_armed = False
        self.runtime_enabled = False
        for target in ('lib.deployment.run', 'lib.unit_transaction.run'):
            runner = patch(target, side_effect=self.run_command)
            runner.start()
            self.addCleanup(runner.stop)
        units = patch('lib.deployment.SYSTEMD_UNIT_DIR', str(self.units))
        units.start()
        self.addCleanup(units.stop)
        build = patch.object(self.orchestrator, '_ensure_build_user')
        build.start()
        self.addCleanup(build.stop)
        ports = patch.object(self.orchestrator, '_get_used_ports', return_value=set())
        ports.start()
        self.addCleanup(ports.stop)
        install = patch.object(self.orchestrator, '_install_service_component', side_effect=self.install)
        install.start()
        self.addCleanup(install.stop)

    def run_command(self, command, **kwargs):
        self.commands.append(command)
        if isinstance(command, list):
            if command[:2] == ['systemctl', 'show']:
                self.assertEqual(command[2], self.name + '.service')
                return CompletedProcess(command, 0, '\n'.join(
                    f'{key}={value}' for key, value in self.unit_state.items()), '')
            command = ' '.join(command)
        if command == f'systemctl stop {self.name}.service':
            if not self.leave_restart_armed:
                self.unit_state.update(ActiveState='inactive', SubState='dead')
        elif command == f'systemctl restart {self.name}.service':
            self.assertEqual((self.dest / 'index.html').read_text(), 'old')
            self.assertEqual(self.unit_path.read_text(), self.old_unit)
            self.unit_state.update(ActiveState='active', SubState='running')
        elif command == f'systemctl disable {self.name}.service':
            self.unit_state['UnitFileState'] = 'enabled-runtime' if self.runtime_enabled else 'disabled'
        elif command == f'systemctl disable --runtime {self.name}.service':
            self.runtime_enabled = False
            if self.unit_state['UnitFileState'] == 'enabled-runtime':
                self.unit_state['UnitFileState'] = 'disabled'
        elif command == f'systemctl enable {self.name}.service':
            self.unit_state['UnitFileState'] = 'enabled'
        elif command == f'systemctl enable --runtime {self.name}.service':
            self.runtime_enabled = True
            if self.unit_state['UnitFileState'] == 'disabled':
                self.unit_state['UnitFileState'] = 'enabled-runtime'
        code = 0
        if 'is-active' in command and self.unit_state['ActiveState'] != 'active':
            code = 3
        return CompletedProcess(command, code, '', '')

    def install(self, *args):
        self.assertEqual((self.dest / 'index.html').read_text(), 'new')
        self.unit_path.write_text(self.old_unit.replace('ExecStart=/bin/true', 'ExecStart=/bin/false'))
        self.unit_path.chmod(0o644)
        self.unit_state.update(ActiveState='active', SubState='running')

    def deploy(self):
        return self.orchestrator.deploy_manifest(
            self.manifest, str(self.source), 'example.com', '/', 'new-url', 'new', keep_source=True,
        )

    def test_retrying_unit_is_stopped_before_sqlite_open_and_release_renames(self):
        from lib.atomic_io import rename_path_durable

        connect = sqlite3.connect
        events = []

        def open_database(*args, **kwargs):
            self.assertEqual(self.unit_state['ActiveState'], 'inactive')
            self.assertIn(f'systemctl stop {self.name}.service', self.commands)
            events.append('database')
            return connect(*args, **kwargs)

        def rename(source, destination):
            self.assertEqual(self.unit_state['ActiveState'], 'inactive')
            events.append('rename')
            rename_path_durable(source, destination)

        def swap(first, second):
            self.assertEqual(self.unit_state['ActiveState'], 'inactive')
            events.append('swap')
            return exchange_paths(first, second)

        with patch('lib.deployment.sqlite3.connect', side_effect=open_database), patch(
            'lib.deployment.rename_path_durable', side_effect=rename,
        ), patch('lib.deployment.exchange_paths', side_effect=swap):
            self.deploy()
        self.assertEqual(events[:2], ['database', 'database'])
        self.assertIn('swap', events)
        backups = list((self.state_dir / 'api' / 'backups').glob('*.sqlite3'))
        self.assertEqual(len(backups), 1)
        with sqlite3.connect(backups[0]) as database:
            self.assertEqual(database.execute('SELECT value FROM demo').fetchone(), (7,))
        self.assertEqual((self.dest / 'index.html').read_text(), 'new')

    def test_stop_that_leaves_restart_armed_blocks_backup_and_release_swap(self):
        self.leave_restart_armed = True
        with patch.object(self.orchestrator, '_backup_component_sqlite') as backup, patch(
            'lib.deployment.rename_path_durable',
        ) as rename:
            with self.assertRaisesRegex(RuntimeError, 'recovery was incomplete'):
                self.deploy()
        backup.assert_not_called()
        rename.assert_not_called()
        self.assertEqual((self.dest / 'index.html').read_text(), 'old')
        self.assertEqual(self.metadata.read_bytes(), self.old_metadata)
        record = OperationStateStore(str(self.state_dir / 'manifest-operation.json')).load()
        self.assertEqual(record.status, 'recovery_required')

    def test_backup_failure_restores_prior_running_state_without_swapping_release(self):
        for active, substate in (('active', 'running'), ('activating', 'auto-restart')):
            with self.subTest(active=active):
                self.commands.clear()
                self.unit_state.update(ActiveState=active, SubState=substate)
                with patch('lib.deployment.sqlite3.connect', side_effect=sqlite3.OperationalError('backup failed')), patch(
                    'lib.deployment.rename_path_durable',
                ) as rename:
                    with self.assertRaisesRegex(sqlite3.OperationalError, 'backup failed'):
                        self.deploy()
                rename.assert_not_called()
                self.assertEqual((self.dest / 'index.html').read_text(), 'old')
                self.assertEqual(self.metadata.read_bytes(), self.old_metadata)
                self.assertEqual(self.unit_state['ActiveState'], 'active' if active == 'active' else 'inactive')
                self.assertEqual(f'systemctl restart {self.name}.service' in self.commands, active == 'active')
                self.assertFalse((self.state_dir / 'manifest-operation.json').exists())

    def test_metadata_write_failure_restores_release_units_ports_and_running_state(self):
        for active, substate in (('active', 'running'), ('inactive', 'dead'), ('activating', 'auto-restart')):
            with self.subTest(active=active):
                self.commands.clear()
                self.unit_state.update(ActiveState=active, SubState=substate)
                with patch('lib.deploy_utils.write_json_atomic', side_effect=OSError('disk full')) as write:
                    with self.assertRaisesRegex(OSError, 'disk full'):
                        self.deploy()
                write.assert_called_once_with(str(self.metadata), {'git_url': 'new-url', 'commit_hash': 'new'})
                self.assertEqual((self.dest / 'index.html').read_text(), 'old')
                self.assertEqual(self.metadata.read_bytes(), self.old_metadata)
                self.assertEqual(self.unit_path.read_text(), self.old_unit)
                self.assertEqual(self.unit_path.stat().st_mode & 0o777, 0o640)
                self.assertEqual(json.loads(self.ports.read_text()), {'api': 8123})
                self.assertEqual(self.unit_state['ActiveState'], 'active' if active == 'active' else 'inactive')
                self.assertEqual(self.unit_state['UnitFileState'], 'enabled')
                self.assertEqual(f'systemctl restart {self.name}.service' in self.commands, active == 'active')
                self.assertFalse((self.state_dir / 'manifest-operation.json').exists())
                self.assertEqual(list(self.base.glob('.*.failed-*')), [])

    def test_failed_deploy_restores_both_enablement_scopes_of_a_retired_unit(self):
        self.runtime_enabled = True
        self.unit_state.update(ActiveState='active', SubState='running')
        self.manifest = parse_manifest({'version': 1, 'components': [{
            'name': 'site', 'type': 'static', 'domain': 'example.com', 'output': '.',
        }]})

        def run(command, **kwargs):
            if command == ['systemctl', 'disable', '--runtime', self.name + '.service']:
                store = OperationStateStore(str(self.state_dir / 'manifest-operation.json'))
                snapshot_path = Path(store.load().context['unit_snapshot_path'])
                snapshots = json.loads(snapshot_path.read_text())
                self.assertTrue(snapshots[self.name]['also_runtime_enabled'])
            return self.run_command(command, **kwargs)

        def fail_metadata(*args):
            self.assertFalse(self.unit_path.exists())
            self.assertFalse(self.runtime_enabled)
            raise OSError('metadata write failed')

        with (
            patch('lib.systemd_service.SYSTEMD_DIR', str(self.units)),
            patch('lib.unit_transaction.run', side_effect=run),
            patch('lib.deploy_utils.write_json_atomic', side_effect=fail_metadata),
        ):
            with self.assertRaisesRegex(OSError, 'metadata write failed'):
                self.deploy()
        self.assertEqual((self.dest / 'index.html').read_text(), 'old')
        self.assertEqual(self.unit_path.read_text(), self.old_unit)
        self.assertEqual(self.unit_state['ActiveState'], 'active')
        self.assertEqual(self.unit_state['UnitFileState'], 'enabled')
        self.assertTrue(self.runtime_enabled)
        self.assertFalse((self.state_dir / 'manifest-operation.json').exists())


class TestSQLiteBackupDurability(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.orchestrator = DeploymentOrchestrator(base_dir=str(self.root))
        self.component = parse_manifest({"version": 1, "components": [{
            "name": "api", "type": "service", "domain": "example.com",
            "exec": "/bin/true", "port": 8123,
            "sqlite_backup": "{{data_dir}}/app.sqlite3", "backup_retention": 1,
        }]}).components[0]
        self.dest = str(self.root / "app")
        data = Path(self.orchestrator._component_data_dir(self.dest, self.component))
        data.mkdir(parents=True)
        with sqlite3.connect(data / "app.sqlite3") as database:
            database.execute("CREATE TABLE demo (value INTEGER)")
            database.execute("INSERT INTO demo VALUES (7)")
        self.backups = Path(self.orchestrator._component_shared_dir(self.dest, self.component)) / "backups"
        self.backups.mkdir()
        self.old = self.backups / "api_old.sqlite3"
        self.old.write_bytes(b"previous archive")
        os.utime(self.old, (4102444800, 4102444800))
        runner = patch("lib.deployment.run", side_effect=lambda command, **kwargs: CompletedProcess(command, 0, "", ""))
        runner.start()
        self.addCleanup(runner.stop)

    def backup(self):
        self.orchestrator._backup_component_sqlite(self.component, self.dest, None)

    def test_database_filename_characters_are_not_interpreted_as_sqlite_uri_syntax(self):
        data = Path(self.orchestrator._component_data_dir(self.dest, self.component))
        original = data / 'app.sqlite3'
        for filename in ('app?query.sqlite3', 'app#fragment.sqlite3', 'app%20.sqlite3'):
            with self.subTest(filename=filename):
                database_path = data / filename
                original.rename(database_path)
                self.component.sqlite_backup = '{{data_dir}}/' + filename
                try:
                    self.backup()
                    latest = list(self.backups.glob('*.sqlite3'))
                    self.assertEqual(len(latest), 1)
                    with sqlite3.connect(latest[0]) as database:
                        self.assertEqual(database.execute('SELECT value FROM demo').fetchone(), (7,))
                finally:
                    database_path.rename(original)

    def test_flush_and_durable_publish_precede_pruning_and_keep_newest_data(self):
        from lib.atomic_io import remove_file_durable, rename_path_durable
        sync = os.fsync
        events = []

        def flush(descriptor):
            events.append("flush")
            sync(descriptor)

        def publish(source, destination):
            self.assertIn("flush", events)
            rename_path_durable(source, destination)
            events.append("publish")

        def prune(path):
            self.assertIn("publish", events)
            remove_file_durable(path)

        with patch("lib.deployment.os.fsync", side_effect=flush), patch(
            "lib.deployment.rename_path_durable", side_effect=publish,
        ), patch("lib.deployment.remove_file_durable", side_effect=prune):
            self.backup()
        remaining = list(self.backups.glob("*.sqlite3"))
        self.assertEqual(len(remaining), 1)
        self.assertNotEqual(remaining[0], self.old)
        with sqlite3.connect(remaining[0]) as database:
            self.assertEqual(database.execute("SELECT value FROM demo").fetchone(), (7,))

    def test_file_sync_failure_preserves_older_archives(self):
        with patch("lib.deployment.os.fsync", side_effect=OSError("file sync failed")):
            with self.assertRaisesRegex(OSError, "file sync failed"):
                self.backup()
        self.assertEqual(self.old.read_bytes(), b"previous archive")
        self.assertEqual(list(self.backups.glob("*.sqlite3")), [self.old])

    def test_directory_sync_failure_after_publish_preserves_older_archives(self):
        from lib.atomic_io import rename_path_durable

        def publish(source, destination):
            rename_path_durable(source, destination)
            raise OSError("directory sync failed after rename")

        with patch("lib.deployment.rename_path_durable", side_effect=publish):
            with self.assertRaisesRegex(OSError, "directory sync failed"):
                self.backup()
        self.assertEqual(self.old.read_bytes(), b"previous archive")
        self.assertEqual(len(list(self.backups.glob("*.sqlite3"))), 2)
