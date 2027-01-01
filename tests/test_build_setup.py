"""Controller bootstrap/delivery/profile ordering and durable recovery boundary."""

from __future__ import annotations

from contextlib import ExitStack
import copy
from dataclasses import asdict, replace
import hashlib
import io
import json
import multiprocessing
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import traceback
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from lib import setup_common
from lib.builds import setup as build_setup
from lib.builds.admission import DeploymentAdmissionStore
from lib.builds.delivery import (
    ApplicationDeliveryReceipt, BuildDeliveryController, BuildFailure, DeliveryReceipt, DeliveryRecoveryRequired,
)
from lib.builds.protocol import encode_document, request_digest
from lib.builds.selection import BuilderSelection, SSHEndpoint
from lib.builds.setup_history import count_retained_attempts
from lib.builds.setup_recovery import inspect_build_setup_recovery
from lib.builds.setup_sources import PreparedSource
from lib.builds.target_client import TargetConnectionError
from lib.config import SetupConfig
from lib.operation_state import OperationStateStore
from lib.project_manifest import parse_manifest
from tests.test_build_delivery import BuildDeliveryFixture
from tests.test_build_setup_plan import capabilities, enrollment, manifest_data


_REAL_PREFLIGHT_TARGET = build_setup._preflight_target


class BuildSetupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = SetupConfig(
            host="target.example", username="agent", system_type="server_web", machine_type="vm",
            build_on="builder", build_target_enrollment=enrollment(),
            deploy_specs=[["example.com", "https://example.com/source.git"]], ssh_key="/private/key",
            ssh_access_sources=["192.0.2.10/32"],
        )
        self.endpoint = SSHEndpoint("target.example", "bw-target-fixed", "/private/key",
                                    "/private/known_hosts", "alice")
        self.builder_config = SetupConfig(host="builder.example", username="agent", system_type="server_lite")
        selected = BuilderSelection(self.builder_config, self.endpoint)
        self.events = []
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(build_setup, "resolve_saved_builder", return_value=selected))
        stack.enter_context(patch.object(build_setup, "resolve_target_endpoint", return_value=self.endpoint))
        self.probe = stack.enter_context(patch.object(build_setup, "_preflight_target"))
        self.routes = stack.enter_context(patch.object(build_setup, "preflight_conversion_routes"))
        self.storage_probe = stack.enter_context(patch.object(build_setup, "preflight_delivery_storage", return_value={}))
        stack.enter_context(patch.object(build_setup, "get_workspace_dir", return_value=str(self.root)))
        self.source = stack.enter_context(patch.object(build_setup, "_prepare_sources", side_effect=self.sources))
        self.capacity = stack.enter_context(patch.object(build_setup, "_check_workspace_capacity"))
        self.builder_constructor = stack.enter_context(patch.object(build_setup, "BuildHostClient"))
        self.target_constructor = stack.enter_context(patch.object(build_setup, "BuildTargetClient"))
        self.builder = self.builder_constructor.return_value.__enter__.return_value
        self.target = self.target_constructor.return_value.__enter__.return_value
        self.builder.capabilities.return_value = capabilities()
        self.deliver = stack.enter_context(patch.object(build_setup, "BuildDeliveryController")).return_value.deliver
        self.deliver.side_effect = self.delivered
        self.apply = Mock(side_effect=self.applied)

    def sources(self, _specs, destination):
        self.events.append("prepare")
        path = Path(destination) / "pinned.source"
        path.write_bytes(b"pinned bytes")
        path.chmod(0o600)
        return [PreparedSource("example.com", parse_manifest(manifest_data()), {
            "revision": "a" * 40, "snapshot_sha256": "b" * 64, "manifest_sha256": "c" * 64,
        }, str(path))]

    def applied(self, config, **kwargs):
        self.events.append("profile" if config.artifact_deployments else "bootstrap")
        guards = list(self.root.glob("build-setups/*/setup.json"))
        self.assertEqual(len(guards), 1)
        marker = OperationStateStore(str(guards[0])).load()
        self.assertEqual(marker.phase, "profile_applying" if kwargs else "bootstrapping")
        attempt = Path(marker.context["attempt"])
        prepared = json.loads((attempt / "prepared.json").read_text())
        self.assertEqual(prepared["plans"][0]["request"]["source"]["revision"], "a" * 40)
        self.assertTrue(Path(prepared["plans"][0]["source_path"]).is_file())
        return 0

    def delivered(self, plans):
        self.events.append("delivery")
        self.assertEqual(len(plans), 1)
        return DeliveryReceipt((ApplicationDeliveryReceipt(
            application="site", request_id=plans[0].request["request_id"], operation_id="d" * 32,
            generation=1, artifact_sha256="e" * 64, artifact_size=128,
        ),), "/retained/delivery/receipt.json")

    def test_deployments_without_udp_listeners_are_delivered_first(self):
        def plan(_manifest, *, destination, **_kwargs):
            runtime = {"runtime": {"public_udp": [{"port": 3478}]}} if destination == "owner.example" else {}
            return SimpleNamespace(deployment={"application": destination, "components": [runtime]})

        items = [SimpleNamespace(destination=name, manifest=None, source={}, source_path="", build_tools=(),
                                 minimum_go=None, tags_sha256=None) for name in ("owner.example", "old.example", "site.example")]
        self.source.side_effect = None
        self.source.return_value = items
        with patch.object(build_setup, "prepare_delivery_plan", side_effect=plan):
            plans = build_setup._plans(self.config, "/unused", {}, "deploy", "builder.example")
        self.assertEqual([item.deployment["application"] for item in plans],
                         ["old.example", "site.example", "owner.example"])

    def test_bootstrap_delivery_and_profile_preserve_controller_selection(self):
        before = copy.deepcopy(self.config)
        self.assertEqual(build_setup.run_build_setup(self.config, apply_setup=self.apply), 0)
        self.assertEqual(self.config, before)
        self.assertEqual(self.events, ["prepare", "bootstrap", "delivery", "profile"])
        bootstrap = self.apply.call_args_list[0].args[0]
        self.assertEqual(bootstrap.custom_steps, "bootstrap_build_target")
        self.assertIsNone(bootstrap.deploy_specs)
        self.assertIsNone(bootstrap.build_on)
        self.assertEqual(bootstrap.ssh_access_sources, self.config.ssh_access_sources)
        profile = self.apply.call_args_list[1].args[0]
        self.assertTrue(profile.artifact_deployments)
        self.assertIsNone(profile.build_on)
        self.assertIsNone(profile.build_target_enrollment)
        expected = self.apply.call_args_list[1].kwargs["expected_releases"]
        self.assertEqual(expected, [{"application": "site", "operation_id": "d" * 32,
                                     "generation": 1, "artifact_sha256": "e" * 64}])
        self.assertEqual(list(self.root.glob("build-setups/*/setup.json")), [])
        result = json.loads(next(self.root.glob("build-setups/*/setup.json.last.json")).read_text())
        self.assertEqual(result["outcome"], "succeeded")
        completion = next(self.root.glob("build-setups/*/*/profile-success.json"))
        inventory = json.loads((completion.parent / "conversion.json").read_bytes())
        self.assertEqual(inventory["applications"][0]["deployment_root"], "/srv/apps/administrator-owned")
        self.assertEqual(completion.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(completion.read_bytes()), {"schema": 1, "operation": result["operation"]})

    def test_profile_success_receipt_failure_retains_guard_and_completed_delivery(self):
        with patch.object(build_setup, "record_setup_success", side_effect=OSError("receipt unavailable")):
            with self.assertRaises(build_setup.BuildSetupRecoveryRequired) as caught:
                build_setup.run_build_setup(self.config, apply_setup=self.apply)
        marker = OperationStateStore(caught.exception.journal_path).load()
        self.assertEqual(marker.status, "recovery_required")
        self.assertEqual(marker.context["delivery_receipt"], "/retained/delivery/receipt.json")
        self.assertEqual(self.apply.call_count, 2)

    def seed_history(self, count):
        """Leave earlier attempts behind, alternating completed and replaced ones."""
        self.assertEqual(build_setup.run_build_setup(self.config, apply_setup=self.apply), 0)
        template = next(self.root.glob("build-setups/*/*/profile-success.json")).parent
        for index in range(1, count):
            path = template.with_name(f"{index:032x}")
            shutil.copytree(template, path)
            os.utime(path / "prepared.json", (index, index))
            if index % 2:
                (path / "profile-success.json").rename(path / "failure.json")
        return template.parent

    def test_full_history_is_archived_automatically_before_the_next_setup(self):
        host_root = self.seed_history(build_setup.MAX_RETAINED_ATTEMPTS + 3)
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(build_setup.run_build_setup(self.config, apply_setup=self.apply), 0)
        self.assertRegex(output.getvalue(), r"Archived \d+ older setup attempt\(s\)")
        self.assertEqual(count_retained_attempts(str(host_root)), 2)
        archived = list(host_root.glob("archived-*"))
        self.assertEqual(len(archived), build_setup.MAX_RETAINED_ATTEMPTS + 2)
        for path in archived:
            self.assertTrue((path / "prepared.json").is_file())
            self.assertFalse((path / "sources").exists())

    def test_retention_refuses_only_when_automatic_archiving_cannot_make_room(self):
        self.seed_history(1)
        self.apply.reset_mock()
        with patch.object(build_setup, "MAX_RETAINED_ATTEMPTS", 1), \
             self.assertRaisesRegex(ValueError, "after automatic cleanup"):
            build_setup.run_build_setup(self.config, apply_setup=self.apply)
        self.apply.assert_not_called()

    def test_bootstrap_freezes_inferred_lan_sources_without_network_mutation_options(self):
        self.config.host = "192.168.0.52"
        self.config.lan_access = True
        self.config.static_ipv4 = "192.168.0.52/20"
        bootstrap = build_setup._bootstrap_config(self.config)
        self.assertEqual(bootstrap.effective_access_sources(), self.config.effective_access_sources())
        self.assertIn("192.168.0.0/20", bootstrap.effective_access_sources())
        self.assertFalse(bootstrap.lan_access)
        self.assertIsNone(bootstrap.static_ipv4)

    def test_uncertain_bootstrap_delivery_or_profile_preserves_exact_inputs_and_blocks_reentry(self):
        self.deliver.side_effect = KeyboardInterrupt
        with self.assertRaises(build_setup.BuildSetupRecoveryRequired) as caught:
            build_setup.run_build_setup(self.config, apply_setup=self.apply)
        journal = caught.exception.journal_path
        marker = OperationStateStore(journal).load()
        self.assertEqual(marker.status, "recovery_required")
        attempt = Path(marker.context["attempt"])
        before = (attempt / "prepared.json").read_bytes()
        self.source.reset_mock()
        self.apply.reset_mock()
        with self.assertRaises(build_setup.BuildSetupRecoveryRequired):
            build_setup.run_build_setup(self.config, apply_setup=self.apply)
        self.source.assert_not_called()
        self.apply.assert_not_called()
        self.assertEqual((attempt / "prepared.json").read_bytes(), before)

    def test_nonzero_profile_retains_completed_delivery_evidence(self):
        self.apply.side_effect = [0, 1]
        with self.assertRaises(build_setup.BuildSetupRecoveryRequired) as caught:
            build_setup.run_build_setup(self.config, apply_setup=self.apply)
        marker = OperationStateStore(caught.exception.journal_path).load()
        self.assertEqual(marker.context["delivery_receipt"], "/retained/delivery/receipt.json")
        self.assertEqual(marker.context["expected_releases"][0]["operation_id"], "d" * 32)

    def test_setup_retry_uses_the_existing_stage_checkpoint_without_reenrolling(self):
        plans = []

        def stage_stopped(prepared):
            plans.extend(prepared)
            raise DeliveryRecoveryRequired("/private/delivery.json", staging_retryable=True)

        self.deliver.side_effect = stage_stopped
        with self.assertRaisesRegex(build_setup.BuildSetupRecoveryRequired, "--retry-build-setup") as caught:
            build_setup.run_build_setup(self.config, apply_setup=self.apply)
        journal = caught.exception.journal_path
        checkpoint = OperationStateStore(journal).load()
        attempt = Path(checkpoint.context["attempt"])
        self.events.clear()
        self.source.reset_mock()
        self.apply.reset_mock()
        self.probe.reset_mock()
        self.deliver.side_effect = lambda selected, **_: self.delivered(selected)
        retained_delivery = Mock(context={"applications": [{"status": "staging"}]})
        with patch.object(build_setup, "load_delivery_attempt", return_value=(plans, retained_delivery)):
            self.assertEqual(build_setup.run_build_setup(self.config, apply_setup=self.apply, retry_delivery=True), 0)
        self.deliver.assert_called_with(plans, resume=retained_delivery)
        self.probe.assert_called_once_with(self.config, self.endpoint, retry_delivery=True)
        self.source.assert_not_called()
        self.assertEqual(self.events, ["delivery", "profile"])
        self.assertEqual(list(attempt.parent.glob("*/prepared.json")), [attempt / "prepared.json"])
        self.assertFalse(Path(journal).exists())

    def test_storage_refusal_precedes_bootstrap_and_failure_codes_do_not_copy_output(self):
        self.storage_probe.side_effect = ValueError("target mount headroom shortfall")
        with self.assertRaisesRegex(ValueError, "headroom"):
            build_setup.run_build_setup(self.config, apply_setup=self.apply)
        self.apply.assert_not_called()
        self.deliver.assert_not_called()
        self.assertEqual(list(self.root.glob("build-setups/*/*/sources")), [])
        self.storage_probe.side_effect = None
        self.apply.side_effect = OSError(28, "sensitive command output")
        with self.assertRaises(build_setup.BuildSetupRecoveryRequired) as caught:
            build_setup.run_build_setup(self.config, apply_setup=self.apply)
        marker = OperationStateStore(caught.exception.journal_path).load()
        failure = Path(marker.context["attempt"]) / "failure.json"
        self.assertEqual(json.loads(failure.read_bytes()), dict(schema=1, phase="bootstrapping", failure="storage_exhausted"))
        self.assertNotIn("sensitive", str(caught.exception))
        self.assertEqual(failure.stat().st_mode & 0o777, 0o600)

    def test_delivery_ssh_failure_keeps_guard_and_reports_fixed_diagnostic(self):
        diagnostic = TargetConnectionError("Public-key authentication failed for bw-target-fixed@target.example.")

        def fail_delivery(_plans):
            raise DeliveryRecoveryRequired("/private/delivery.json") from diagnostic

        self.deliver.side_effect = fail_delivery
        with patch("sys.stdout", new_callable=io.StringIO) as stdout, \
             self.assertRaises(build_setup.BuildSetupRecoveryRequired) as caught:
            build_setup.run_build_setup(self.config, apply_setup=self.apply)
        self.assertIn(str(diagnostic), stdout.getvalue())
        self.assertEqual(self.events, ["prepare", "bootstrap"])
        marker = OperationStateStore(caught.exception.journal_path).load()
        self.assertEqual(marker.status, "recovery_required")
        failure = Path(marker.context["attempt"]) / "failure.json"
        self.assertEqual(json.loads(failure.read_bytes()),
                         dict(schema=1, phase="delivering", failure="ssh_connection_failed"))

    def test_delivery_build_failure_reports_validated_job_identity_and_reason(self):
        def fail_delivery(plans):
            plan = plans[0]
            failure = BuildFailure(plan.deployment["application"], plan.request["request_id"], "failed", "build_failed")
            raise DeliveryRecoveryRequired("/private/delivery.json", build_failure=failure) from None

        self.deliver.side_effect = fail_delivery
        with patch("sys.stdout", new_callable=io.StringIO) as stdout, \
             self.assertRaises(build_setup.BuildSetupRecoveryRequired) as caught:
            build_setup.run_build_setup(self.config, apply_setup=self.apply)
        plan = self.deliver.call_args.args[0][0]
        self.assertIn("Builder reported failed (build_failed)", stdout.getvalue())
        self.assertIn(f"{plan.deployment['application']} (request {plan.request['request_id']})", stdout.getvalue())
        self.assertIn("On the builder (builder.example)", stdout.getvalue())
        self.assertIn(f"sudo tail -n 12 /var/lib/basaltwater/build-host/logs/{plan.request['request_id']}.log",
                      stdout.getvalue())
        self.assertIn("If that log is missing", stdout.getvalue())
        self.assertIn("rerun the original command with --retry-build-setup", str(caught.exception))
        self.assertNotIn("--retry-build-setup", str(build_setup.BuildSetupRecoveryRequired(
            caught.exception.journal_path, phase="delivering", failure="operation_failed",
        )))
        self.assertEqual(self.events, ["prepare", "bootstrap"])
        marker = OperationStateStore(caught.exception.journal_path).load()
        self.assertEqual(marker.status, "recovery_required")
        failure = Path(marker.context["attempt"]) / "failure.json"
        self.assertEqual(json.loads(failure.read_bytes()), dict(schema=1, phase="delivering", failure="build_failed"))

    def test_live_route_refusal_precedes_bootstrap_in_dry_run_and_apply(self):
        self.routes.side_effect = ValueError("Conversion would remove the enabled Nginx route")
        for dry_run in (True, False):
            self.config.dry_run = dry_run
            with self.subTest(dry_run=dry_run), self.assertRaisesRegex(ValueError, "enabled Nginx route"):
                build_setup.run_build_setup(self.config, apply_setup=self.apply)
            self.assertFalse(list(self.root.glob("build-setups/*/setup.json")))
            self.assertFalse(list(self.root.glob("build-setups/*/*/sources")))
        self.apply.assert_not_called()
        self.deliver.assert_not_called()

    def test_bootstrap_failure_never_submits_and_retains_guard(self):
        self.apply.side_effect = [1]
        with self.assertRaises(build_setup.BuildSetupRecoveryRequired):
            build_setup.run_build_setup(self.config, apply_setup=self.apply)
        self.deliver.assert_not_called()
        self.assertEqual(self.apply.call_count, 1)

    def test_older_go_toolchain_refuses_before_bootstrap_in_dry_run_and_apply(self):
        self.source.side_effect = lambda *args: [replace(self.sources(*args)[0], minimum_go="1.27.4")]
        observed = self.builder.capabilities.return_value["tool_versions"]
        message = r"example\.com requires Go 1\.27\.4.*reports Go 1\.27\.3"
        for dry_run in (True, False):
            self.config.dry_run = dry_run
            observed["go"] = "go version go1.27.3 linux/amd64"
            with self.subTest(dry_run=dry_run), self.assertRaisesRegex(ValueError, message):
                build_setup.run_build_setup(self.config, apply_setup=self.apply)
            self.assertFalse(list(self.root.glob("build-setups/*/setup.json")))
            self.assertFalse(list(self.root.glob("build-setups/*/*/sources")))
        self.apply.assert_not_called()
        self.deliver.assert_not_called()
        self.config.dry_run = True
        observed["go"] = "go version go1.27.4 linux/amd64"
        self.assertEqual(build_setup.run_build_setup(self.config, apply_setup=self.apply), 0)

    def test_preflight_and_setup_uploads_reuse_one_resolved_root_transport(self):
        # Selection can resolve the default identity even when config has no key.
        self.config.ssh_key = None
        streamed = []
        master = Mock()
        master.poll.return_value = None
        response = {"uid": 0, "os": "debian", "version": "13", "architecture": "x86_64",
                    "setup_pending": False, "conversion_pending": False, "legacy_ssh": False,
                    "enrollment_schema": None, "ssh_peer": ["192.0.2.10"]}
        self.probe.side_effect = _REAL_PREFLIGHT_TARGET

        def upload(command, **_kwargs):
            streamed.append(command)
            return 0

        with patch("lib.ssh_control_session.SSHControlSession._start", autospec=True,
                   side_effect=lambda session, *_: setattr(session, "_process", master)) as start, \
             patch.object(build_setup.subprocess, "run", return_value=SimpleNamespace(
                 stdout=json.dumps(response).encode())) as probe, \
             patch.object(setup_common, "copy_project_files"), \
             patch.object(setup_common, "prepare_registration_payload", return_value=False), \
             patch.object(setup_common, "create_tar_from_dir", return_value=b"runtime"), \
             patch.object(setup_common, "_create_payload_archive", return_value=b"payload"), \
             patch.object(setup_common, "run_streamed", side_effect=upload), \
             patch("lib.ssh_utils.get_workspace_known_hosts_path", side_effect=AssertionError("ambient trust")), \
             patch("lib.ssh_utils.tempfile.gettempdir", return_value=str(self.root)), \
             patch("lib.ssh_utils.sys.stdin.isatty", return_value=True):
            self.assertEqual(build_setup.run_build_setup(
                self.config, apply_setup=setup_common._run_remote_setup_locked,
            ), 0)

        self.assertEqual(len(streamed), 2)
        start.assert_called_once()
        master.terminate.assert_called_once()
        control = start.call_args.args[3]
        self.assertFalse(Path(control).parent.exists())
        for command in [probe.call_args.args[0], *streamed]:
            self.assertEqual(command[:3], ["/usr/bin/ssh", "-S", control])
            self.assertIn("/dev/null", command)
            self.assertEqual(command[command.index("-i") + 1], self.endpoint.identity_file)
            self.assertEqual(command[command.index("-p") + 1], str(self.endpoint.port))
            self.assertEqual(command[-2], "root@target.example")
            for option in ("IdentitiesOnly=yes", "IdentityAgent=none", "ForwardAgent=no",
                           "ClearAllForwardings=yes", "ControlMaster=no", "ControlPath=none",
                           "ControlPersist=no", "StrictHostKeyChecking=yes", "BatchMode=yes",
                           "UserKnownHostsFile=/private/known_hosts", "ProxyCommand=/bin/false"):
                self.assertIn(option, command)
            self.assertEqual([part for part in command if part.startswith("ControlPath=")], ["ControlPath=none"])
        self.assertFalse(any(self.root.glob("basaltwater-ssh-*")))

    def test_dry_run_never_mutates_remote_or_creates_persistent_attempt(self):
        self.config.dry_run = True
        self.assertEqual(build_setup.run_build_setup(self.config, apply_setup=self.apply), 0)
        temporary = Path(self.source.call_args.args[1])
        self.assertEqual(temporary.parent, self.root)
        self.assertFalse(temporary.exists())
        self.apply.assert_not_called()
        self.deliver.assert_not_called()
        self.target.preflight.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])
        self.builder.capabilities.assert_called_once()
        self.probe.assert_called_once()
        self.assertEqual(self.builder.mock_calls, [call.capabilities()])
        self.assertEqual(self.target.mock_calls, [])

    def test_dry_run_cleans_workspace_temporary_directory_on_failure(self):
        self.config.dry_run = True
        for stage in (self.source, self.capacity):
            with self.subTest(stage=stage):
                stage.side_effect = ValueError("preparation failed")
                with self.assertRaisesRegex(ValueError, "preparation failed"):
                    build_setup.run_build_setup(self.config, apply_setup=self.apply)
                temporary = Path(self.source.call_args.args[1])
                self.assertEqual(temporary.parent, self.root)
                self.assertFalse(temporary.exists())
                self.assertEqual(list(self.root.iterdir()), [])
                stage.side_effect = self.sources if stage is self.source else None
        self.apply.assert_not_called()
        self.deliver.assert_not_called()
        self.assertEqual(self.target.mock_calls, [])

    def test_all_local_requirements_fail_before_bootstrap(self):
        for failure in (ValueError("source"), PermissionError("source")):
            with self.subTest(failure=failure):
                self.source.side_effect = failure
                with self.assertRaises(type(failure)):
                    build_setup.run_build_setup(self.config, apply_setup=self.apply)
        self.apply.assert_not_called()
        self.deliver.assert_not_called()
        self.assertFalse(list(self.root.glob("build-setups/*/setup.json")))

    def test_web_target_can_deliver_without_explicit_ssh_sources(self):
        self.config.ssh_access_sources = None
        self.assertEqual(build_setup.run_build_setup(self.config, apply_setup=self.apply), 0)
        self.assertTrue(self.builder_constructor.call_args.kwargs["reuse_connection"])
        self.assertTrue(self.target_constructor.call_args.kwargs["reuse_connection"])
        self.assertEqual(self.events, ["prepare", "bootstrap", "delivery", "profile"])
        for upload in self.apply.call_args_list:
            self.assertEqual(upload.args[0].effective_ssh_sources(), [])

    def test_insufficient_storage_and_duplicate_applications_refuse_before_bootstrap(self):
        self.capacity.side_effect = ValueError("insufficient capacity")
        with self.assertRaisesRegex(ValueError, "capacity"):
            build_setup.run_build_setup(self.config, apply_setup=self.apply)
        self.capacity.side_effect = None
        make_sources = self.sources
        self.source.side_effect = lambda *args: make_sources(*args) * 2
        with self.assertRaisesRegex(ValueError, "same target application"):
            build_setup.run_build_setup(self.config, apply_setup=self.apply)
        self.apply.assert_not_called()
        self.deliver.assert_not_called()

    def test_selected_builder_unavailable_never_falls_back(self):
        self.builder.capabilities.side_effect = RuntimeError("unavailable")
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            build_setup.run_build_setup(self.config, apply_setup=self.apply)
        self.apply.assert_not_called()
        self.source.assert_not_called()

    def test_directory_publication_sync_failure_prevents_remote_mutations(self):
        real_fsync = os.fsync
        synced = []

        def fsync(descriptor):
            path = os.readlink(f"/proc/self/fd/{descriptor}")
            synced.append(path)
            if path == str(self.root):
                raise OSError("directory publication uncertain")
            return real_fsync(descriptor)

        with patch.object(build_setup.os, "fsync", side_effect=fsync), \
             self.assertRaisesRegex(OSError, "publication uncertain"):
            build_setup.run_build_setup(self.config, apply_setup=self.apply)
        self.assertEqual(synced, [str(self.root)])
        self.source.assert_not_called()
        self.apply.assert_not_called()
        self.deliver.assert_not_called()

    def test_retry_syncs_existing_directory_after_prior_parent_sync_failure(self):
        path = self.root / "retry"
        synced = []

        def fsync(descriptor):
            synced.append(os.readlink(f"/proc/self/fd/{descriptor}"))
            if len(synced) == 2:
                raise OSError("parent sync failed")

        with patch.object(build_setup.os, "fsync", side_effect=fsync):
            with self.assertRaises(OSError):
                build_setup._private_directory(str(path))
            self.assertTrue(path.is_dir())
            build_setup._private_directory(str(path))
        self.assertEqual(synced, [str(path), str(self.root)] * 2)

    def test_unsupported_target_roles_and_explicit_toolchains_refuse_before_network(self):
        for changes in ({"enable_ssl": "yes"}, {"is_build_server": True}, {"install_go": True},
                        {"install_node_versions": True}, {"system_type": "workstation"},
                        {"disable_build_target": True}, {"host": "localhost"}):
            config = copy.deepcopy(self.config)
            for key, value in changes.items():
                setattr(config, key, value)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                build_setup.run_build_setup(config, apply_setup=self.apply)
        self.builder.capabilities.assert_not_called()
        self.apply.assert_not_called()

    def test_network_activation_refuses_before_bootstrap(self):
        for changes in ({"activate_network": True, "static_ipv4": "192.0.2.50/24"},):
            config = copy.deepcopy(self.config)
            for key, value in changes.items():
                setattr(config, key, value)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                build_setup.run_build_setup(config, apply_setup=self.apply)
            self.assertEqual(config.host, self.config.host)
        self.builder.capabilities.assert_not_called()
        self.probe.assert_not_called()
        self.source.assert_not_called()
        self.apply.assert_not_called()
        self.deliver.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_real_probe_uses_pinned_identity_no_agent_and_rejects_bad_state(self):
        value = {"uid": 0, "os": "debian", "version": "13", "architecture": "x86_64",
                 "setup_pending": False, "conversion_pending": False, "legacy_ssh": False, "enrollment_schema": None,
                 "conversion_snapshot_absent": True, "enrollment_absent": True, "ssh_peer": ["192.0.2.10"]}
        # Use the actual function rather than the orchestration fixture's mock.
        with patch.object(build_setup.subprocess, "run", return_value=SimpleNamespace(
                stdout=json.dumps(value).encode())) as run:
            _REAL_PREFLIGHT_TARGET(self.config, self.endpoint)
            argv = run.call_args.args[0]
            self.assertIn("IdentityAgent=none", argv)
            self.assertIn("StrictHostKeyChecking=yes", argv)
            self.assertIn("/private/known_hosts", " ".join(argv))
            self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
            for key, wrong, reason in (
                ("setup_pending", True, "unfinished setup operation"),
                ("conversion_pending", True, "unreadable conversion snapshot"),
                ("legacy_ssh", True, "legacy or unreadable build enrollment"),
                ("enrollment_schema", [], "legacy or unreadable build enrollment"),
                ("enrollment_schema", 2.0, "legacy or unreadable build enrollment"),
                ("version", "12", "requires a Debian"), ("uid", 1000, "root SSH access"),
                ("ssh_peer", [], "verify the controller's SSH source"),
                ("ssh_peer", ["198.51.100.2"], "include --ssh-access-source"),
                ("ssh_peer", ["invalid"], "SSH setup peer"),
                ("ssh_peer", "192.0.2.10", "verify the controller's SSH source"),
            ):
                run.return_value.stdout = json.dumps(dict(value, **{key: wrong})).encode()
                with self.subTest(key=key, wrong=wrong), self.assertRaisesRegex(ValueError, reason):
                    _REAL_PREFLIGHT_TARGET(self.config, self.endpoint)
            self.config.ssh_access_sources = None
            _REAL_PREFLIGHT_TARGET(self.config, self.endpoint)
            run.return_value.stdout = json.dumps(value).encode()
            _REAL_PREFLIGHT_TARGET(self.config, self.endpoint, resume_bootstrap=True)
            for changes in ({"enrollment_schema": 2}, {"enrollment_absent": False}, {"conversion_snapshot_absent": False}):
                run.return_value.stdout = json.dumps(value | changes).encode()
                with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "without enrollment or a conversion snapshot"):
                    _REAL_PREFLIGHT_TARGET(self.config, self.endpoint, resume_bootstrap=True)

            enrolled = value | {"enrollment_schema": 2, "enrollment_ready": True, "enrollment_absent": False,
                                "conversion_snapshot_absent": False, "conversion_pending": True,
                                "conversion_captured": True, "activation_pending": False,
                                "routing_sha256": hashlib.sha256(encode_document(
                                    build_setup.routing_for_config(self.config).document(),
                                )).hexdigest()}
            run.return_value.stdout = json.dumps(enrolled).encode()
            _REAL_PREFLIGHT_TARGET(self.config, self.endpoint, retry_delivery=True)
            for key, wrong, reason in (
                ("activation_pending", True, "without an unfinished activation"),
                ("enrollment_ready", False, "requires existing target enrollment"),
                ("conversion_captured", False, "unreadable conversion snapshot"),
                ("routing_sha256", "0" * 64, "installed serving policy differs"),
            ):
                run.return_value.stdout = json.dumps(enrolled | {key: wrong}).encode()
                with self.subTest(key=key), self.assertRaisesRegex(ValueError, reason):
                    _REAL_PREFLIGHT_TARGET(self.config, self.endpoint, retry_delivery=True)

    def test_cloudflare_probe_checks_saved_selection_without_exposing_tunnel_state(self):
        state = self.root / "tunnel-state.json"
        real_run = subprocess.run

        def run_probe(argv, **_kwargs):
            command = shlex.split(argv[-1])
            command[0] = sys.executable
            script = command.index("-c") + 1
            command[script] = command[script].replace("'/etc/cloudflared/tunnel-state.json'", repr(str(state)))
            command[script] = command[script].replace("/etc/basaltwater/", str(self.root / "etc") + "/")
            command[script] = command[script].replace("/var/lib/basaltwater/", str(self.root / "lib") + "/")
            result = real_run(command, capture_output=True, timeout=10, check=True)
            self.assertNotIn(b"private-tunnel-state", result.stdout)
            value = json.loads(result.stdout)
            value.update(uid=0, os="debian", version="13", architecture="x86_64", ssh_peer=["192.0.2.10"])
            return SimpleNamespace(stdout=json.dumps(value).encode())

        self.config.enable_cloudflare = True
        credentials = self.root / "private-tunnel-state-credentials.json"
        legacy = {
            "sites": [{"hostname": "www.example.com", "service": "http://localhost:80"}],
            "tunnel": {"name": "example", "id": "private-tunnel-state", "credentials_file": str(credentials)},
        }
        selected = dict(legacy, managed_hostnames=["www.example.com"], hostnames=[], allow_direct=True,
                        pending_activation=True, access_sources=["192.0.2.0/24", "2001:db8::1"])
        master = Mock()
        master.poll.return_value = None
        with patch.object(build_setup.subprocess, "run", side_effect=run_probe), \
             patch("lib.ssh_control_session.SSHControlSession._start", autospec=True,
                   side_effect=lambda session, *_: setattr(session, "_process", master)):
            with patch("sys.stdin.isatty", return_value=False), self.assertRaisesRegex(ValueError, "interactive terminal"):
                _REAL_PREFLIGHT_TARGET(self.config, self.endpoint)
            self.config.dry_run = True
            _REAL_PREFLIGHT_TARGET(self.config, self.endpoint)
            self.config.dry_run = False
            state.write_text(json.dumps(legacy), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "legacy Cloudflare.*--hostname DOMAIN"):
                _REAL_PREFLIGHT_TARGET(self.config, self.endpoint)
            state.write_text(json.dumps(selected), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "tunnel credentials file is unavailable"):
                _REAL_PREFLIGHT_TARGET(self.config, self.endpoint)
            credentials.write_text("{}", encoding="utf-8")
            _REAL_PREFLIGHT_TARGET(self.config, self.endpoint)
            self.probe.side_effect = _REAL_PREFLIGHT_TARGET
            for changes in (
                {"managed_hostnames": False}, {"tunnel": "private-tunnel-state"}, {"sites": None},
                {"sites": [{}]}, {"sites": [{"hostname": "www.example.com", "service": "https://localhost:443"}]},
                {"allow_direct": "true"}, {"pending_activation": 1}, {"access_sources": None},
                {"access_sources": ["192.0.2.0/33"]}, {"access_sources": [1]},
            ):
                state.write_text(json.dumps(selected | changes), encoding="utf-8")
                for dry_run in (True, False):
                    self.config.dry_run = dry_run
                    with self.subTest(keys=list(changes), dry_run=dry_run), self.assertRaisesRegex(
                        ValueError, "Cannot validate the target's saved Cloudflare tunnel state",
                    ):
                        build_setup.run_build_setup(self.config, apply_setup=self.apply)
            self.source.assert_not_called()
            self.apply.assert_not_called()
            self.deliver.assert_not_called()
            self.assertFalse((self.root / "build-setups").exists())
            self.config.enable_cloudflare = False
            _REAL_PREFLIGHT_TARGET(self.config, self.endpoint)
            snapshot = self.root / "lib" / "build-conversion.json"
            snapshot.parent.mkdir()
            os.mkfifo(snapshot, 0o600)
            with self.assertRaisesRegex(ValueError, "unreadable conversion snapshot"):
                _REAL_PREFLIGHT_TARGET(self.config, self.endpoint)
            snapshot.unlink()
            snapshot.write_text('{"state":"completed"}', encoding="utf-8")
            snapshot.chmod(0o600)
            enrollment = self.root / "etc" / "build-target" / ".managed.json"
            enrollment.parent.mkdir(parents=True)
            enrollment.symlink_to(snapshot)
            with self.assertRaisesRegex(ValueError, "unreadable build enrollment"):
                _REAL_PREFLIGHT_TARGET(self.config, self.endpoint)
            enrollment.unlink()
            enrollment.write_text('{"schema":2}', encoding="utf-8")
            enrollment.chmod(0o600)
            _REAL_PREFLIGHT_TARGET(self.config, self.endpoint)


@unittest.skipUnless("fork" in multiprocessing.get_all_start_methods(), "Requires POSIX fork and SIGKILL")
class BuildSetupControllerCrashTests(BuildDeliveryFixture, unittest.TestCase):
    def test_sigkill_after_target_completion_before_controller_acknowledgement(self) -> None:
        # One crash window through real setup, delivery, operation and admission
        # stores. Only source preparation, transport and activation effects are
        # simulated; SIGKILL cannot run the controllers' exception handlers.
        self.plans = [replace(plan, source_path=str(plan.source_path)) for plan in self.plans]
        workspace = self.root / "setup"
        workspace.mkdir(mode=0o700)
        config = SetupConfig(
            host="target.example", username="agent", system_type="server_web", machine_type="vm",
            build_on="builder", build_target_enrollment=enrollment(),
            deploy_specs=[["example.com", "https://example.com/source.git"]], ssh_key="/private/key",
            ssh_access_sources=["192.0.2.10/32"],
        )
        endpoint = SSHEndpoint("target.example", "bw-target-fixed", "/private/key",
                               "/private/known_hosts", "alice")
        selected = BuilderSelection(SetupConfig(
            host="builder.example", username="agent", system_type="server_lite",
        ), endpoint)
        host_root = workspace / "build-setups" / hashlib.sha256(config.host.encode()).hexdigest()
        sibling = host_root / ("f" * 32)
        sibling.mkdir(mode=0o700, parents=True)
        # Explicit modes avoid inheriting an unsafe test runner umask.
        host_root.parent.chmod(0o700)
        host_root.chmod(0o700)
        (sibling / "receipt.json").write_bytes(b"retained sibling evidence\n")
        setup_journal = host_root / "setup.json"
        with OperationStateStore(str(setup_journal)).ownership() as store:
            previous = store.begin("build_setup", config.host, "profile_applying")
            store.complete(previous.operation_id)
        prior_evidence = Path(str(setup_journal) + ".last.json").read_bytes()
        target_root = self.root / "target"
        target_root.mkdir(mode=0o700)
        admission_path = target_root / "admission.json"
        admissions = DeploymentAdmissionStore(admission_path, clock=lambda: 1000)

        def public(record):
            return {key: record[key] for key in (
                "operation_id", "application", "project", "generation", "bindings_sha256", "source",
                "created_at", "expires_at", "state", "effective_status", "expired", "superseded",
            )} | {"input": {key: record[key] for key in ("request_id", "request_sha256")}}

        def reserve(**fields):
            self.before_mutation("reserve", fields["application"])
            record = admissions.reserve(
                fields["application"], fields["request"], owner=endpoint.principal,
                idempotency_key=fields["idempotency_key"], bindings_sha256="c" * 64,
                ttl_seconds=fields["ttl_seconds"],
            )
            self.admissions[record["operation_id"]] = record
            return public(record)

        context = multiprocessing.get_context("fork")
        ready, notify = context.Pipe(duplex=False)
        gate, release = context.Pipe(duplex=False)
        for connection in (ready, notify, gate, release):
            self.addCleanup(connection.close)

        def activate(**fields):
            result = admissions.activate(
                fields["operation_id"], fields["generation"], fields["request"], fields["artifact_sha256"],
                owner=endpoint.principal, bindings_sha256="c" * 64,
                action=lambda: self.activate(**fields),
            )
            if fields["deployment"]["application"] == self.plans[-1].deployment["application"]:
                # activate() returned only after saving completed and releasing
                # the target lock. Hold its response outside the controller.
                notify.send({"journal": self.controller.journal_path, "fields": fields, "result": result,
                             "events": self.events, "setup_calls": apply.call_count})
                gate.recv()
                raise AssertionError("Crash gate must never release the acknowledgement")
            return result

        def controller(**kwargs):
            self.workspace = Path(kwargs["workspace"])
            self.controller = BuildDeliveryController(**kwargs, clock=lambda: 0)
            return self.controller

        def child():
            ready.close()
            release.close()
            try:
                build_setup.run_build_setup(config, apply_setup=apply)
                notify.send({"error": "Controller unexpectedly returned"})
            except BaseException:
                notify.send({"error": traceback.format_exc()})
            finally:
                notify.close()
                gate.close()

        def snapshot(root=self.root):
            return {str(path.relative_to(root)): (
                path.stat().st_ino, path.stat().st_mode,
                path.stat().st_mtime_ns, path.stat().st_ctime_ns,
                path.read_bytes() if path.is_file() else None,
            ) for path in root.rglob("*")}

        retained_sibling = snapshot(sibling)
        apply = Mock(return_value=0)
        self.target.reserve.side_effect = reserve
        self.target.status.side_effect = lambda operation: public(admissions.status(operation, owner=endpoint.principal))
        self.target.activate.side_effect = activate
        with ExitStack() as stack:
            # These guards also apply in the forked controller. Pipe(duplex=False)
            # uses anonymous pipes, so no socket or executable is required.
            for name in ("subprocess.run", "socket.socket", "socket.getaddrinfo"):
                stack.enter_context(patch(name, side_effect=AssertionError("Host/network operation forbidden")))
            stack.enter_context(patch.object(build_setup, "resolve_saved_builder", return_value=selected))
            stack.enter_context(patch.object(build_setup, "resolve_target_endpoint", return_value=endpoint))
            probe = stack.enter_context(patch.object(build_setup, "_preflight_target"))
            stack.enter_context(patch.object(build_setup, "preflight_conversion_routes"))
            stack.enter_context(patch.object(build_setup, "preflight_delivery_storage", return_value={}))
            stack.enter_context(patch.object(build_setup, "_conversion_inventory", return_value={}))
            stack.enter_context(patch.object(build_setup, "get_workspace_dir", return_value=str(workspace)))
            prepare = stack.enter_context(patch.object(build_setup, "_plans", return_value=self.plans))
            builder_client = stack.enter_context(patch.object(build_setup, "BuildHostClient"))
            target_client = stack.enter_context(patch.object(build_setup, "BuildTargetClient"))
            builder_client.return_value.__enter__.return_value = self.builder
            target_client.return_value.__enter__.return_value = self.target
            stack.enter_context(patch.object(build_setup, "BuildDeliveryController", side_effect=controller))
            process = context.Process(target=child)
            process.start()
            notify.close()
            gate.close()
            try:
                self.assertTrue(ready.poll(15), "Controller did not reach the durable target completion gate")
                message = ready.recv()
                self.assertNotIn("error", message, message.get("error"))
                fields = message["fields"]
                # Independently reopen the target ledger BEFORE killing the
                # controller; the signal follows durable completion, not time.
                fresh_target = DeploymentAdmissionStore(admission_path, clock=lambda: 1000)
                completed = fresh_target.status(fields["operation_id"], owner=endpoint.principal)
                self.assertEqual(completed["state"], "completed")
                self.assertEqual(completed["result"], message["result"])
                delivery_journal = Path(message["journal"])
                attempt = delivery_journal.parent.parent
                prepared_path = attempt / "prepared.json"
                prepared = json.loads(prepared_path.read_bytes())
                self.assertEqual(prepared, json.loads(encode_document({
                    "schema": 1, "plans": [asdict(plan) for plan in self.plans],
                })))
                setup = OperationStateStore(str(setup_journal)).load()
                self.assertEqual((setup.phase, setup.status), ("delivering", "in_progress"))
                self.assertEqual(setup.context["attempt"], str(attempt))
                self.assertEqual(setup.context["prepared_sha256"], hashlib.sha256(encode_document(prepared)).hexdigest())
                delivery = OperationStateStore(str(delivery_journal)).load()
                self.assertEqual((delivery.phase, delivery.status), ("activating", "in_progress"))
                first, last = delivery.context["applications"]
                self.assertEqual(first["status"], "completed")
                self.assertEqual(first["activation_receipt"]["status"], "completed")
                self.assertEqual(last["status"], "activating")
                self.assertNotIn("activation_receipt", last)
                self.assertEqual(last["request_id"], fields["request"]["request_id"])
                self.assertEqual(last["request_sha256"], request_digest(fields["request"]))
                self.assertEqual(last["source"], fields["request"]["source"])
                self.assertEqual(last["idempotency_key"], self.plans[-1].idempotency_key)
                for key in ("operation_id", "generation", "artifact_sha256", "bindings_sha256"):
                    self.assertEqual(last[key], completed[key])
                self.assertEqual(last["artifact_size"], self.artifacts[last["request_id"]][1]["size"])
                bundle = delivery_journal.parent / ("artifact-" + last["request_id"] + ".bundle")
                self.assertEqual(hashlib.sha256(bundle.read_bytes()).hexdigest(), last["artifact_sha256"])
                self.assertEqual([event for event, _ in message["events"]].count("activate"), 2)
                self.assertEqual(message["setup_calls"], 1)  # Bootstrap only, no final profile.
                retained = snapshot()
                process.kill()
                process.join(10)
                self.assertEqual(process.exitcode, -signal.SIGKILL)
            finally:
                if process.is_alive():
                    process.kill()
                    process.join(10)
                process.close()

            # New controller/store objects must acquire the released locks and
            # refuse from the retained guards before any mutation or new IDs.
            self.builder.reset_mock()
            self.target.reset_mock()
            # Offline inspection preserves the lost acknowledgement window:
            # target completion above is independent evidence, never inferred
            # from the controller's locally saved activating intent.
            inspected = inspect_build_setup_recovery(setup_journal)
            self.assertEqual(inspect_build_setup_recovery(setup_journal), inspected)
            self.assertEqual(inspected["remote_state"], "unobserved")
            self.assertEqual(inspected["payload_contents"], "unverified")
            saved_first, unresolved_last = inspected["applications"]
            self.assertEqual(saved_first["local_status"], "completed")
            self.assertEqual(saved_first["activation_acknowledgement"], first["activation_receipt"])
            self.assertEqual(unresolved_last["local_status"], "activating")
            self.assertEqual(unresolved_last["unresolved_intent"], "activate")
            self.assertIsNone(unresolved_last["activation_acknowledgement"])
            for key in ("request_id", "request_sha256", "source", "idempotency_key",
                        "operation_id", "generation", "artifact_sha256", "artifact_size", "bindings_sha256"):
                self.assertEqual(unresolved_last[key], last[key])
            self.assertEqual(snapshot(), retained)
            with self.assertRaises(build_setup.BuildSetupRecoveryRequired) as caught:
                build_setup.run_build_setup(config, apply_setup=apply)
            self.assertEqual(caught.exception.journal_path, str(setup_journal))
            apply.assert_not_called()
            prepare.assert_not_called()
            probe.assert_not_called()
            self.assertEqual(self.builder.mock_calls, [])
            self.assertEqual(self.target.mock_calls, [])
            self.builder.reset_mock()
            fresh_controller = BuildDeliveryController(
                builder=self.builder, target=self.target, workspace=delivery_journal.parent,
            )
            with self.assertRaises(DeliveryRecoveryRequired):
                fresh_controller.deliver(self.plans)
            self.assertEqual(self.builder.mock_calls, [])
            self.assertEqual(self.target.mock_calls, [])
            # Explicit identical replay is a separate target-store operation;
            # it returns the cache without running any activation effect.
            fresh_target = DeploymentAdmissionStore(admission_path, clock=lambda: 1000)
            self.assertEqual(fresh_target.status(fields["operation_id"], owner=endpoint.principal), completed)
            action = Mock(side_effect=AssertionError("Completed activation must use its cached result"))
            replay = fresh_target.activate(
                fields["operation_id"], fields["generation"], fields["request"], fields["artifact_sha256"],
                owner=endpoint.principal, bindings_sha256=completed["bindings_sha256"], action=action,
            )
            self.assertEqual(replay, message["result"])
            action.assert_not_called()
            self.assertEqual(snapshot(), retained)
            self.assertEqual(snapshot(sibling), retained_sibling)
            self.assertEqual(Path(str(setup_journal) + ".last.json").read_bytes(), prior_evidence)


if __name__ == "__main__":
    unittest.main()
