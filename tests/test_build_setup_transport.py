"""Public setup selection and transient expected-release transport."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import basaltwater
from lib import setup_common
from lib.builds import (
    enrollment_cli as build_enrollment_cli,
    selection as build_selection,
    setup as build_setup,
)
from lib.builds.client import BuildHostConnectionError, BuildHostRemoteError, BuildSubmissionUnconfirmed
from lib.builds.delivery import ApplicationDeliveryReceipt, BuildDeliveryController, DeliveryReceipt
from lib.builds.protocol import request_digest
from lib.builds.selection import SSHEndpoint
from lib.builds.setup_history import _success as validate_setup_success
from lib.builds.setup_sources import PreparedSource, _plans
from lib.builds.setup_state import require_no_pending_build_setup
from lib.cache import get_cache_path_for_host, load_setup_command, save_setup_command
from lib.config import SetupConfig
from lib.operation_state import OperationStateStore
from lib.project_manifest import parse_manifest
from tests.test_build_selection import enrollment as builder_enrollment
from tests.test_build_setup_plan import capabilities, enrollment, manifest_data
import remote_setup


EXPECTED = [{"application": "site", "operation_id": "a" * 32,
             "generation": 1, "artifact_sha256": "b" * 64}]


class SavedBuilderPatchTransportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parser, _, _ = basaltwater.create_basaltwater_parser()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.old = "https://example.com/site.git#tag=v1"
        self.updated = "https://example.com/site.git#tag=v2"
        self.sibling = "https://example.com/sibling.git#tag=v1"
        policy = enrollment()
        sibling = copy.deepcopy(policy["policy"]["applications"]["site"])
        sibling["deployment_root"] = "/srv/apps/sibling"
        for component in sibling["components"].values():
            component["domain"] = "sibling.example"
        policy["policy"]["applications"]["sibling"] = sibling
        self.config = SetupConfig(
            host="target.example", username="agent", system_type="server_web", machine_type="vm",
            build_on="BUILDS", build_target_enrollment=policy,
            ssh_access_sources=["192.0.2.10/32"],
            deploy_specs=[["EXAMPLE.COM./", self.old], ["sibling.example", self.sibling]],
        )
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, {"BASALTWATER_WORKSPACE": str(self.root)}))
        stack.enter_context(patch("sys.stdout", new_callable=io.StringIO))
        stack.enter_context(patch("lib.system_utils.get_local_timezone", return_value="UTC"))
        # Keep real CLI validation while isolating credential reads and writes.
        stack.enter_context(patch.object(setup_common, "prepare_runtime_config", side_effect=copy.deepcopy))
        stack.enter_context(patch.object(basaltwater, "store_cli_credentials"))
        stack.enter_context(patch.object(basaltwater, "print_service_access_summary"))
        stack.enter_context(patch.object(build_selection, "_endpoint", side_effect=lambda config, _keys, prefix, _workspace:
            SSHEndpoint(config.host, prefix + "fixture", "/unused/key", "/unused/known_hosts", next(iter(_keys)))))
        stack.enter_context(patch.object(build_setup, "_preflight_target"))
        stack.enter_context(patch.object(build_setup, "preflight_conversion_routes"))
        stack.enter_context(patch.object(build_setup, "preflight_delivery_storage", return_value={}))
        stack.enter_context(patch.object(build_setup, "strict_ssh_transport"))
        stack.enter_context(patch.object(build_setup, "_check_workspace_capacity"))
        self.sources = stack.enter_context(patch.object(build_setup, "_prepare_sources", side_effect=self.prepare_sources))
        self.builder = stack.enter_context(patch.object(build_setup, "BuildHostClient"))
        self.builder.return_value.__enter__.return_value.capabilities.return_value = capabilities()
        self.target = stack.enter_context(patch.object(build_setup, "BuildTargetClient"))
        self.delivery = stack.enter_context(patch.object(build_setup, "BuildDeliveryController"))
        self.delivery.return_value.deliver.side_effect = self.deliver
        self.apply = stack.enter_context(patch.object(setup_common, "_run_remote_setup_locked", return_value=0))
        for name in ("subprocess.Popen", "subprocess.run", "socket.socket", "socket.getaddrinfo"):
            stack.enter_context(patch(name, side_effect=AssertionError("Unexpected system/remote action: " + name)))
        for host, name in (("builder.example", "builds"), ("next-builder.example", "next-builds")):
            save_setup_command(SetupConfig(
                host=host, username="agent", system_type="server_lite", machine_type="vm",
                friendly_name=name, is_build_server=True, build_host_enrollment=builder_enrollment(),
            ))
        save_setup_command(self.config)

    def prepare_sources(self, specs, destination):
        # Simulated pinned source results at the Git boundary; retain the real
        # destination/source parser and delivery planner on either side.
        prepared = []
        for index, (target, _url, ref, _public_udp) in enumerate(_plans(specs)):
            path = Path(destination) / f"{index}.snapshot"
            path.write_bytes(b"fixture snapshot")
            path.chmod(0o600)
            prepared.append(PreparedSource(
                target, parse_manifest(manifest_data()),
                {"revision": ("2" if ref == "refs/tags/v2" else "1") * 40,
                 "snapshot_sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "manifest_sha256": "c" * 64}, str(path),
            ))
        return prepared

    def deliver(self, plans):
        return DeliveryReceipt(tuple(ApplicationDeliveryReceipt(
            application=plan.deployment["application"], request_id=plan.request["request_id"],
            operation_id=str(index + 1) * 32, generation=1, artifact_sha256="d" * 64,
            artifact_size=128,
        ) for index, plan in enumerate(plans)), "/retained/receipt.json")

    def patch_args(self, *options):
        return self.parser.parse_args(["patch", "target.example", "agent", *options])

    def save_ordinary_profile(self):
        previous = SetupConfig(
            host=self.config.host, username=self.config.username, system_type="server_web",
            machine_type="vm", deploy_specs=copy.deepcopy(self.config.deploy_specs),
        )
        save_setup_command(previous, start_time=1, end_time=2, success=True)
        return Path(get_cache_path_for_host(previous.host))

    def test_failed_conversion_keeps_saved_profile_and_can_be_retried(self):
        cache = self.save_ordinary_profile()
        previous = cache.read_bytes()
        policy = self.root / "target-policy.json"
        policy.write_text(json.dumps(self.config.build_target_enrollment), encoding="utf-8")
        args = self.parser.parse_args([
            "setup", "server_web", self.config.host, self.config.username, "--machine", "vm",
            "--build-on", "BUILDS", "--build-target-policy", str(policy),
            "--deploy", "example.com", self.updated, "--deploy", "sibling.example", self.sibling,
        ])

        def refuse(*_args):
            self.assertEqual(cache.read_bytes(), previous)
            raise ValueError("Cannot validate target preflight")

        with patch.object(build_setup, "_preflight_target", side_effect=refuse):
            self.assertEqual(basaltwater.run_setup_command(args), 1)
        self.assertIn("Error: Cannot validate target preflight\n", sys.stdout.getvalue())
        self.assertEqual(cache.read_bytes(), previous)
        self.apply.assert_not_called()
        self.assertFalse((self.root / "build-setups").exists())
        failed = [record for path in self.root.glob("history/*.json")
                  if not (record := json.loads(path.read_bytes()))["success"]]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["args"]["build_on"], "BUILDS")
        complete = OperationStateStore.complete

        def check_saved_profile(store, operation_id):
            self.assertEqual(load_setup_command(self.config.host).build_on, "BUILDS")
            return complete(store, operation_id)

        with patch.object(OperationStateStore, "complete", autospec=True,
                          side_effect=check_saved_profile) as finish:
            self.assertEqual(basaltwater.run_setup_command(args), 0, sys.stdout.getvalue())
        finish.assert_called_once()
        self.assertEqual(load_setup_command(self.config.host).build_on, "BUILDS")

    def test_profile_publication_failure_retains_build_guard(self):
        cache = Path(get_cache_path_for_host(self.config.host))
        previous = cache.read_bytes()

        def save(config, start_time=None, end_time=None, success=None, **options):
            if success:
                self.assertTrue(list(self.root.glob("build-setups/*/setup.json")))
                raise OSError("fixture cache failure")
            save_setup_command(config, start_time, end_time, success, **options)

        with patch.object(basaltwater, "save_setup_command", side_effect=save):
            self.assertEqual(basaltwater.run_patch_command(self.patch_args(
                "--deploy", "example.com", self.updated,
            )), 1, sys.stdout.getvalue())
        self.assertEqual(self.apply.call_count, 2)
        self.assertEqual(cache.read_bytes(), previous)
        self.assertIn("phase=profile_saving", sys.stdout.getvalue())
        journal = next(self.root.glob("build-setups/*/setup.json"))
        marker = OperationStateStore(str(journal)).load()
        self.assertEqual(marker.status, "recovery_required")
        self.assertTrue((Path(marker.context["attempt"]) / "profile-success.json").is_file())

    def test_public_bootstrap_resume_reuses_the_guard_and_exact_plans(self):
        cache = self.save_ordinary_profile()
        previous = cache.read_bytes()
        policy = self.root / "target-policy.json"
        policy.write_text(json.dumps(self.config.build_target_enrollment), encoding="utf-8")
        command = ["setup", "server_web", self.config.host, self.config.username, "--machine", "vm",
                   "--build-on", "BUILDS", "--build-target-policy", str(policy), "--cloudflare",
                   "--deploy", "example.com", self.updated, "--deploy", "sibling.example", self.sibling]
        self.apply.side_effect = [1]
        self.assertEqual(basaltwater.run_setup_command(self.parser.parse_args(command)), 1)
        journal = next(self.root.glob("build-setups/*/setup.json"))
        marker = OperationStateStore(str(journal)).load()
        original_journal = journal.read_bytes()
        attempt = Path(marker.context["attempt"])
        original_plans = json.loads((attempt / "prepared.json").read_bytes())["plans"]
        self.delivery.return_value.deliver.assert_not_called()
        self.assertEqual(cache.read_bytes(), previous)
        self.apply.reset_mock(side_effect=True)
        self.sources.reset_mock()

        resume = [*command, "--resume-build-bootstrap"]
        self.assertEqual(basaltwater.run_setup_command(self.parser.parse_args([*resume, "--timezone", "Etc/GMT+1"])), 1)
        self.assertIn("requires the original setup configuration", sys.stdout.getvalue())
        with patch.object(build_setup, "_preflight_target", side_effect=ValueError("Target already enrolled")) as probe:
            self.assertEqual(basaltwater.run_setup_command(self.parser.parse_args(resume)), 1)
            self.assertTrue(probe.call_args.kwargs["resume_bootstrap"])
        self.assertEqual(journal.read_bytes(), original_journal)
        self.apply.assert_not_called()
        self.sources.assert_not_called()

        snapshot = Path(original_plans[0]["source_path"])
        original_snapshot = snapshot.read_bytes()
        snapshot.write_bytes(b"different source")
        self.assertEqual(basaltwater.run_setup_command(self.parser.parse_args(resume)), 1)
        self.assertIn("Pinned snapshot does not match the request", sys.stdout.getvalue())
        self.assertEqual(journal.read_bytes(), original_journal)
        self.apply.assert_not_called()
        snapshot.write_bytes(original_snapshot)

        self.assertEqual(basaltwater.run_setup_command(self.parser.parse_args(resume)), 0, sys.stdout.getvalue())
        self.assertEqual(self.apply.call_count, 2)
        self.sources.assert_not_called()
        self.assertFalse(journal.exists())
        completed = validate_setup_success(json.loads((attempt / "profile-success.json").read_bytes()))
        self.assertEqual(completed.operation_id, marker.operation_id)
        self.assertEqual(completed.phases, ("bootstrapping", "recovery_required", "bootstrapping",
                                            "delivering", "profile_applying"))
        delivered = self.delivery.return_value.deliver.call_args.args[0]
        for plan, original in zip(delivered, original_plans, strict=True):
            self.assertEqual(plan.request, original["request"])
            self.assertEqual(plan.deployment, original["deployment"])
            self.assertEqual(plan.idempotency_key, original["idempotency_key"])
        self.assertEqual(load_setup_command(self.config.host).build_on, "BUILDS")

    def test_public_retry_after_failed_build_reuses_target_and_repins_sources(self):
        self.exercise_delivery_retry(interrupted_submission=False)

    def test_public_retry_after_unadmitted_submission_reuses_target(self):
        self.exercise_delivery_retry(interrupted_submission=True)

    def test_public_retry_repins_after_the_acknowledged_queue_entry_expires(self):
        self.exercise_delivery_retry(interrupted_submission=False, queued=True)

    def exercise_delivery_retry(self, *, interrupted_submission, queued=False):
        cache = self.save_ordinary_profile()
        previous = cache.read_bytes()
        policy = self.root / "target-policy.json"
        policy.write_text(json.dumps(self.config.build_target_enrollment), encoding="utf-8")
        command = ["setup", "server_web", self.config.host, self.config.username, "--machine", "vm",
                   "--build-on", "BUILDS", "--build-target-policy", str(policy),
                   "--deploy", "example.com", self.updated, "--deploy", "sibling.example", self.sibling]
        builder = self.builder.return_value.__enter__.return_value
        target = self.target.return_value.__enter__.return_value
        admissions = {}
        original = []

        def build_failure(plans):
            original.extend(plans)
            identity = plans[0].request
            job = {key: identity[key] for key in ("request_id", "project", "source", "platform", "limits")}
            job.update(sequence=1, state="failed", reason="build_failed", cancel_requested=False,
                       created_at=1, expires_at=100, started_at=2, finished_at=3, artifact=None)
            if interrupted_submission:
                builder.submit.side_effect = BuildSubmissionUnconfirmed(identity["request_id"], BuildHostRemoteError("rejected"))
            elif queued:
                builder.submit.return_value = job | dict(state="queued", reason=None, started_at=None, finished_at=None)
                builder.status.side_effect = BuildHostConnectionError("Fixture lost connection during the queue wait")
                builder.status.return_value = job | dict(state="expired", reason="queue_expired", started_at=None, finished_at=100)
            else:
                builder.submit.return_value = builder.status.return_value = job
            target.preflight.side_effect = lambda app: next(
                {"application": app, "project": plan.request["project"], "platform": plan.request["platform"],
                 "limits": {}, "routes": [{key: item[key] for key in ("name", "type", "domain", "path")}
                                          for item in plan.deployment["components"]]}
                for plan in plans if plan.deployment["application"] == app)

            def reserve(*, application, request, **_kwargs):
                op = str(len(admissions) + 1) * 32
                record = dict(operation_id=op, application=application, project=request["project"], generation=1,
                              bindings_sha256="a" * 64, source=request["source"],
                              input=dict(request_id=request["request_id"], request_sha256=request_digest(request)),
                              state="reserved", effective_status="reserved", expired=False, superseded=False,
                              created_at=1, expires_at=100)
                admissions[op] = record
                return dict(record)

            target.reserve.side_effect = reserve
            builder.timeout = target.timeout = 10
            workspace = self.delivery.call_args.kwargs["workspace"]
            return BuildDeliveryController(builder=builder, target=target, workspace=workspace,
                                           sleeper=lambda _delay: None).deliver(plans)

        self.delivery.return_value.deliver.side_effect = build_failure
        with patch("lib.builds.delivery._check_workspace_capacity"):
            self.assertEqual(basaltwater.run_setup_command(self.parser.parse_args(command)), 1)
        if interrupted_submission:
            self.assertIn("stopped (outcome unconfirmed, service code rejected)", sys.stdout.getvalue())
        elif queued:
            self.assertIn("failure=build_wait_interrupted", sys.stdout.getvalue())
            builder.status.side_effect = None
        else:
            self.assertIn("failure=build_failed", sys.stdout.getvalue())
        self.assertEqual(cache.read_bytes(), previous)
        self.assertEqual(self.apply.call_count, 1)
        target.stage.assert_not_called()
        target.activate.assert_not_called()

        journal = next(self.root.glob("build-setups/*/setup.json"))
        marker = OperationStateStore(str(journal)).load()
        original_journal = journal.read_bytes()
        retry = self.parser.parse_args([*command, "--retry-build-setup"])
        ids = list(admissions)
        original_attempts = set(journal.parent.glob("*/prepared.json"))
        probe = patch.object(build_setup, "require_unadmitted_request")
        require_absence = probe.start()
        self.addCleanup(probe.stop)
        if interrupted_submission:
            require_absence.side_effect = ValueError("Builder has retained input evidence")
            self.assertEqual(basaltwater.run_setup_command(retry), 1)
            self.assertIn("retained input evidence", sys.stdout.getvalue())
            self.assertEqual(journal.read_bytes(), original_journal)
            target.cancel.assert_not_called()
            require_absence.side_effect = None

        target.status.side_effect = lambda op: dict(admissions[op])
        with patch.object(build_setup, "preflight_delivery_storage", side_effect=ValueError("Replacement storage shortfall")):
            self.assertEqual(basaltwater.run_setup_command(retry), 1)
        self.assertIn("Replacement storage shortfall", sys.stdout.getvalue())
        target.cancel.assert_not_called()
        self.assertEqual(journal.read_bytes(), original_journal)
        self.assertEqual(set(journal.parent.glob("*/prepared.json")), original_attempts)

        # Refuse before cancelling anything if even one admission could have activated.
        target.status.side_effect = lambda op: dict(admissions[op]) | (
            {"state": "completed"} if op == ids[-1] else {})
        self.assertEqual(basaltwater.run_setup_command(retry), 1)
        self.assertIn("did not confirm every recorded admission", sys.stdout.getvalue())
        target.cancel.assert_not_called()
        self.assertEqual(journal.read_bytes(), original_journal)

        def cancel(op):
            admissions[op].update(state="cancelled", effective_status="cancelled")
            if op == ids[0]:
                raise OSError("Fixture lost cancellation acknowledgement")
            return dict(admissions[op])

        target.status.side_effect = lambda op: dict(admissions[op]) | {"expired": True}
        target.cancel.side_effect = cancel
        self.assertEqual(basaltwater.run_setup_command(retry), 1)
        self.assertEqual(journal.read_bytes(), original_journal)
        self.assertEqual(cache.read_bytes(), previous)
        self.assertEqual(set(journal.parent.glob("*/prepared.json")), original_attempts)

        def new_sources(specs, destination):
            prepared = self.prepare_sources(specs, destination)
            prepared[0].source["revision"] = "3" * 40
            return prepared

        self.sources.side_effect = new_sources
        self.delivery.return_value.deliver.side_effect = self.deliver
        self.assertEqual(basaltwater.run_setup_command(retry), 0, sys.stdout.getvalue())
        self.assertEqual(self.apply.call_count, 2)  # One bootstrap, then one final profile.
        self.assertEqual([call.args[0] for call in target.cancel.call_args_list], ids)
        if interrupted_submission:
            self.assertEqual(require_absence.call_args.args[1], original[0].request["request_id"])
            builder.status.assert_not_called()
        else:
            require_absence.assert_not_called()
        updated = self.delivery.return_value.deliver.call_args.args[0]
        self.assertEqual(updated[0].request["source"]["revision"], "3" * 40)
        self.assertNotEqual(updated[0].request["request_id"], original[0].request["request_id"])
        self.assertNotEqual(updated[0].idempotency_key, original[0].idempotency_key)
        self.assertFalse(journal.exists())
        proof, = list(journal.parent.glob("*/profile-success.json"))
        self.assertEqual(validate_setup_success(json.loads(proof.read_bytes())).operation_id, marker.operation_id)
        self.assertEqual(load_setup_command(self.config.host).build_on, "BUILDS")

    def test_interrupted_conversion_blocks_saved_deploy_and_explicit_deselection(self):
        cache = self.save_ordinary_profile()
        previous = cache.read_bytes()
        policy = self.root / "target-policy.json"
        policy.write_text(json.dumps(self.config.build_target_enrollment), encoding="utf-8")
        self.apply.side_effect = [0, 1]
        self.assertEqual(basaltwater.run_patch_command(self.patch_args(
            "--build-on", "BUILDS", "--build-target-policy", str(policy),
        )), 1, sys.stdout.getvalue())
        journal = next(self.root.glob("build-setups/*/setup.json"))
        marker = journal.read_bytes()
        self.assertIn("phase=profile_applying", sys.stdout.getvalue())
        self.assertEqual(cache.read_bytes(), previous)
        self.apply.reset_mock()
        self.builder.reset_mock()
        self.sources.reset_mock()

        for command, args in (
            (basaltwater.run_setup_command, ["setup", "server_web", self.config.host, self.config.username]),
            (basaltwater.run_patch_command, ["patch", "TARGET.EXAMPLE.", self.config.username, "--no-build-on"]),
            (basaltwater.run_deploy_command, ["deploy", self.config.host, "--yes"]),
        ):
            with self.subTest(command=args[0]), patch.object(basaltwater, "store_cli_credentials") as credentials:
                sys.stdout.seek(0)
                sys.stdout.truncate()
                self.assertEqual(command(self.parser.parse_args(args)), 1, sys.stdout.getvalue())
                self.assertIn(str(journal), sys.stdout.getvalue())
                credentials.assert_not_called()
        self.apply.assert_not_called()
        self.builder.assert_not_called()
        self.sources.assert_not_called()
        self.assertEqual(journal.read_bytes(), marker)
        self.assertEqual(cache.read_bytes(), previous)

    def test_public_setup_provisions_builder_then_web_vm_using_saved_selection(self):
        self.provision_builder_and_web(flags_only=False)

    def test_two_flags_only_setup_commands_and_saved_redeploy_need_no_policy_files(self):
        self.provision_builder_and_web(flags_only=True)
        with patch.object(build_enrollment_cli, "prepare_setup_sources",
                          side_effect=AssertionError("Saved deployment must reuse enrollment")):
            args = self.parser.parse_args(["deploy", "fresh-web", "--yes"])
            self.assertEqual(basaltwater.run_deploy_command(args), 0, sys.stdout.getvalue())

    def test_full_setup_rerun_reuses_existing_custom_target_grants(self):
        legacy = Path(get_cache_path_for_host("192.0.2.25"))
        legacy.write_text(json.dumps({
            "host": "192.0.2.25", "system_type": "server_web", "name": "Old web",
            "args": {"username": "agent", "api_subdomain": None, "install_ruby": False,
                     "reset_migrations": False},
        }), encoding="utf-8")
        original = legacy.read_bytes()
        with patch.object(build_enrollment_cli, "prepare_setup_sources") as policy_sources:
            args = self.parser.parse_args([
                "setup", "server_web", self.config.host, self.config.username, "--machine", "vm",
                "--build-on", "BUILDS", "--deploy", "example.com", self.updated,
                "--deploy", "sibling.example", self.sibling,
            ])
            self.assertEqual(basaltwater.run_setup_command(args), 0, sys.stdout.getvalue())
        policy_sources.assert_not_called()
        self.assertEqual(load_setup_command(self.config.host).build_target_enrollment,
                         self.config.build_target_enrollment)
        self.assertEqual(self.apply.call_args_list[0].args[0].build_target_enrollment,
                         self.config.build_target_enrollment)
        self.assertEqual(legacy.read_bytes(), original)

    def test_setup_cli_reports_selected_retired_builder_cache_without_traceback(self):
        builder = Path(get_cache_path_for_host("builder.example"))
        record = json.loads(builder.read_bytes())
        record["args"]["install_ruby"] = False
        builder.write_text(json.dumps(record), encoding="utf-8")
        args = self.parser.parse_args([
            "setup", "server_web", self.config.host, self.config.username, "--machine", "vm",
            "--build-on", "BUILDS", "--deploy", "example.com", self.old,
        ])
        with patch("sys.stderr", new_callable=io.StringIO) as stderr:
            self.assertEqual(basaltwater._dispatch_command(args, self.parser), 1)
        self.assertIn(str(builder), stderr.getvalue())
        self.assertIn("Retired setup fields", stderr.getvalue())
        self.apply.assert_not_called()
        self.builder.assert_not_called()

    def test_setup_cli_reports_builder_connection_failure_and_preserves_saved_profile(self):
        cache = self.save_ordinary_profile()
        previous = cache.read_bytes()
        policy = self.root / "target-policy.json"
        policy.write_text(json.dumps(self.config.build_target_enrollment), encoding="utf-8")
        args = self.parser.parse_args([
            "setup", "server_web", self.config.host, self.config.username, "--machine", "vm",
            "--build-on", "BUILDS", "--build-target-policy", str(policy),
            "--deploy", "example.com", self.updated, "--deploy", "sibling.example", self.sibling,
        ])
        message = (
            "Could not open a verified SSH connection to bw-build-fixture@builder.example. "
            "Public-key authentication failed."
        )
        self.builder.return_value.__enter__.return_value.capabilities.side_effect = BuildHostConnectionError(message)

        self.assertEqual(basaltwater._dispatch_command(args, self.parser), 1)
        self.assertIn(f"Error: {message}\n", sys.stdout.getvalue())
        self.assertEqual(cache.read_bytes(), previous)
        self.assertFalse((self.root / "build-setups").exists())
        self.sources.assert_not_called()
        self.apply.assert_not_called()

    def test_full_setup_rerun_can_still_override_generated_limits(self):
        self.provision_builder_and_web(flags_only=True)
        saved = load_setup_command("fresh-web")
        with patch.object(build_enrollment_cli, "prepare_setup_sources",
                          side_effect=self.prepare_sources) as policy_sources:
            args = self.parser.parse_args([
                "setup", "server_web", saved.host, saved.username, "--machine", "vm",
                "--build-on", "fresh-builds", "--deploy", "example.com", self.old,
                "--key", str(self.root / "controller-key"), "--build-max-records", "256",
            ])
            self.assertEqual(basaltwater.run_setup_command(args), 0, sys.stdout.getvalue())
        policy_sources.assert_called_once()
        expected = {**saved.build_target_enrollment, "max_records": 256}
        self.assertEqual(load_setup_command(saved.host).build_target_enrollment, expected)

    def test_flags_only_project_and_target_patches_keep_saved_siblings(self):
        self.provision_builder_and_web(flags_only=True)
        self.sources.reset_mock()
        self.delivery.return_value.deliver.reset_mock()
        with patch.object(build_enrollment_cli, "prepare_setup_sources",
                          side_effect=self.prepare_sources) as policies:
            args = self.parser.parse_args([
                "patch", "fresh-builds", "--build-project", "sibling.example", self.sibling,
                "--build-max-records", "256",
            ])
            self.assertEqual(basaltwater.run_patch_command(args), 0, sys.stdout.getvalue())
            builder = load_setup_command("fresh-builds")
            projects = builder.build_host_enrollment["policy"]["principals"]["deploy"]["projects"]
            self.assertEqual(len(projects), 2)
            self.assertTrue(builder.is_build_server)
            self.assertEqual(builder.build_host_enrollment["max_records"], 256)
            observed = capabilities()
            observed["projects"] = projects
            self.builder.return_value.__enter__.return_value.capabilities.return_value = observed
            args = self.parser.parse_args([
                "patch", "fresh-web", "--build-target-auto",
                "--deploy", "sibling.example", self.sibling,
            ])
            self.assertEqual(basaltwater.run_patch_command(args), 0, sys.stdout.getvalue())
            self.assertEqual(policies.call_count, 2)
            self.assertEqual(policies.call_args.args[0], [
                ["example.com", self.old], ["sibling.example", self.sibling],
            ])
        saved = load_setup_command("fresh-web")
        self.assertEqual(saved.build_on, "fresh-builds")
        self.assertEqual(set(saved.build_target_enrollment["policy"]["applications"]), set(projects))
        self.assertEqual(self.sources.call_args.args[0], saved.deploy_specs)
        self.assertEqual(len(self.delivery.return_value.deliver.call_args.args[0]), 2)

    def test_flags_only_source_failure_precedes_provisioning_credentials_and_saved_state(self):
        key = self.root / "key"
        key.write_text("fixture", encoding="utf-8")
        key.chmod(0o600)
        companion = Path(str(key) + ".pub")
        companion.write_text(enrollment()["keys"]["alice"], encoding="utf-8")
        companion.chmod(0o644)
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        with patch.object(build_enrollment_cli, "prepare_setup_sources", side_effect=ValueError("source failed")) as sources, \
             patch("lib.proxmox.vm.provision_vm") as provision, \
             patch.object(basaltwater, "store_cli_credentials") as credentials, \
             patch.object(basaltwater, "save_setup_command") as save:
            args = self.parser.parse_args([
                "setup", "server_lite", "192.0.2.53", "agent", "--machine", "vm",
                "--provision-on", "192.0.2.10", "--key", str(key), "--build-server",
                "--memory", "4G", "--storage", "root", "local-lvm", "80G",
                "--build-project", "example.com", self.old,
            ])
            self.assertEqual(basaltwater.run_setup_command(args), 1)
            sources.assert_called_once()
            provision.assert_not_called()
            credentials.assert_not_called()
            save.assert_not_called()
        self.assertEqual({path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}, before)
        self.apply.assert_not_called()

    def provision_builder_and_web(self, *, flags_only):
        target_policy = enrollment()
        builder_policy = builder_enrollment()
        builder_policy["keys"] = target_policy["keys"]
        grant = copy.deepcopy(builder_policy["policy"]["principals"]["alice"]["projects"]["site"])
        grant["runtimes"] = ["go", "node", "python"]
        builder_policy["policy"]["principals"] = {
            "alice": {"projects": {"approved-source": grant}},
        }
        if not flags_only:
            for name, policy in (("builder", builder_policy), ("target", target_policy)):
                path = self.root / f"{name}.json"
                path.write_text(json.dumps(policy), encoding="utf-8")
                path.chmod(0o600)
        key = self.root / "controller-key"
        key.write_text("opaque fixture; no real private key", encoding="utf-8")
        key.chmod(0o600)
        public_key = Path(str(key) + ".pub")
        public_key.write_text(target_policy["keys"]["alice"] + "\n", encoding="utf-8")
        public_key.chmod(0o644)
        provisioning = [
            "--machine", "vm", "--provision-on", "192.0.2.10",
            "--image-storage", "images", "--storage", "root", "local-lvm", "80G",
            "--disk-ssd", "root", "--password", "fixture", "--key", str(key),
        ]
        events = []
        with patch("lib.proxmox.vm.provision_vm", side_effect=lambda config, **_:
                   events.append(("provision", config.host))) as provision, \
             patch.object(basaltwater, "ensure_guest_ipv4_route"), \
             patch.object(basaltwater, "register_proxmox_setup_host"), \
             patch.object(build_enrollment_cli, "prepare_setup_sources",
                          side_effect=self.prepare_sources) as policy_sources:
            args = self.parser.parse_args([
                "setup", "server_lite", "192.0.2.53", "agent", *provisioning,
                "--name", "fresh-builds", "--memory", "4G", "--cores", "4",
                "--build-server", *(["--build-project", "example.com", self.old] if flags_only else
                                     ["--build-host-policy", str(self.root / "builder.json")]),
                "--go", "--node",
            ])
            self.assertEqual(basaltwater.run_setup_command(args), 0, sys.stdout.getvalue())
            self.apply.assert_called_once()
            builder = load_setup_command("fresh-builds")
            self.assertEqual(builder.host, "192.0.2.53")
            self.assertTrue(builder.is_build_server)
            self.assertTrue(builder.install_go)
            self.assertTrue(builder.install_node)
            if not flags_only:
                self.assertEqual(builder.build_host_enrollment, builder_policy)
            observed = capabilities()
            principal = next(iter(builder.build_host_enrollment["keys"]))
            observed["projects"] = builder.build_host_enrollment["policy"]["principals"][principal]["projects"]
            self.builder.return_value.__enter__.return_value.capabilities.return_value = observed
            self.builder.assert_not_called()
            self.apply.reset_mock()

            def apply(config, **_):
                events.append(("apply", config.custom_steps))
                return 0

            self.apply.side_effect = apply
            web_provisioning = ["20G" if token == "80G" else token for token in provisioning]
            args = self.parser.parse_args([
                "setup", "server_web", "192.0.2.54", "agent", *web_provisioning,
                "--name", "fresh-web", "--memory", "1G", "--cores", "2",
                "--ssh-access-source", "192.0.2.10/32", "--build-on", "fresh-builds",
                *([] if flags_only else ["--build-target-policy", str(self.root / "target.json")]),
                "--deploy", "example.com", self.old,
            ])
            self.assertEqual(basaltwater.run_setup_command(args), 0, sys.stdout.getvalue())
            self.assertEqual(policy_sources.call_count, 2 if flags_only else 0)
            for call in policy_sources.call_args_list:
                self.assertFalse(Path(call.args[1]).exists())
        self.assertEqual(events, [
            ("provision", "192.0.2.53"), ("provision", "192.0.2.54"),
            ("apply", "bootstrap_build_target"), ("apply", None),
        ])
        self.assertEqual([call.args[0].machine_type for call in provision.call_args_list], ["vm", "vm"])
        self.assertEqual(self.builder.call_args.kwargs["host"], "192.0.2.53")
        self.sources.assert_called_once()
        self.delivery.return_value.deliver.assert_called_once()
        saved = load_setup_command("fresh-web")
        self.assertEqual(saved.build_on, "fresh-builds")
        if not flags_only:
            self.assertEqual(saved.build_target_enrollment, target_policy)
        else:
            self.assertFalse((self.root / "builder.json").exists())
            self.assertFalse((self.root / "target.json").exists())
            self.assertEqual(saved.build_target_enrollment["keys"], {"deploy": target_policy["keys"]["alice"]})
            self.assertEqual(set(saved.build_target_enrollment["policy"]["applications"]), set(observed["projects"]))
        self.assertFalse(saved.install_go)
        self.assertFalse(saved.install_node)
        profile = self.apply.call_args.args[0]
        self.assertIsNone(profile.build_on)
        self.assertIsNone(profile.build_target_enrollment)
        self.assertTrue(profile.artifact_deployments)
        self.assertEqual(self.apply.call_args.kwargs["expected_releases"], [
            {"application": next(iter(saved.build_target_enrollment["policy"]["applications"])), "operation_id": "1" * 32,
             "generation": 1, "artifact_sha256": "d" * 64},
        ])
        journal = next(self.root.glob("build-setups/*/setup.json.last.json"))
        self.assertEqual(json.loads(journal.read_text())["outcome"], "succeeded")
        self.assertIsNone(OperationStateStore(str(journal).removesuffix(".last.json")).load())

    def test_public_patch_then_reloaded_saved_deploy_delivers_only_updated_source(self):
        self.assertEqual(basaltwater.run_patch_command(self.patch_args(
            "--deploy", "example.com, EXAMPLE.COM./", self.updated,
            "--deploy", "example.com/", self.updated,
        )), 0)
        saved = load_setup_command("target.example")
        self.assertEqual(saved.build_on, "BUILDS")
        self.assertEqual(saved.deploy_specs, [
            ["sibling.example", self.sibling], ["example.com", self.updated],
        ])
        self.assertEqual(self.builder.call_args.kwargs["host"], "builder.example")
        self.sources.assert_called_once()
        self.apply.reset_mock()
        self.sources.reset_mock()
        self.delivery.return_value.deliver.reset_mock()
        legacy = Path(get_cache_path_for_host("legacy.example"))
        legacy.write_text(json.dumps({
            "host": "legacy.example", "system_type": "server_web",
            "args": {"username": "agent", "install_ruby": False},
        }), encoding="utf-8")
        original = legacy.read_bytes()
        with patch("sys.stderr", new_callable=io.StringIO) as stderr:
            args = self.parser.parse_args(["deploy", ".example", "--yes"])
            self.assertEqual(basaltwater.run_deploy_command(args), 1)
        self.assertIn("Retired setup fields", stderr.getvalue())
        self.apply.assert_not_called()
        self.sources.assert_not_called()
        args = self.parser.parse_args(["deploy", "target.example", "--yes"])
        self.assertEqual(basaltwater.run_deploy_command(args), 0)
        self.assertEqual(legacy.read_bytes(), original)
        self.assertEqual(self.sources.call_args.args[0], saved.deploy_specs)
        plans = self.delivery.return_value.deliver.call_args.args[0]
        self.assertEqual({plan.deployment["application"]: plan.request["source"]["revision"]
                          for plan in plans}, {"site": "2" * 40, "sibling": "1" * 40})
        self.assertEqual(self.apply.call_count, 2)
        bootstrap, profile = self.apply.call_args_list
        self.assertEqual(bootstrap.args[0].custom_steps, "bootstrap_build_target")
        self.assertIsNone(bootstrap.args[0].deploy_specs)
        self.assertIsNone(profile.args[0].build_on)
        self.assertTrue(profile.args[0].artifact_deployments)
        self.assertIsNone(profile.args[0].build_target_enrollment)
        self.assertEqual(profile.kwargs["expected_releases"], [
            {"application": plan.deployment["application"], "operation_id": str(index + 1) * 32,
             "generation": 1, "artifact_sha256": "d" * 64}
            for index, plan in enumerate(plans)
        ])
        journal = next(self.root.glob("build-setups/*/setup.json.last.json"))
        self.assertEqual(json.loads(journal.read_text())["outcome"], "succeeded")
        self.assertIsNone(OperationStateStore(str(journal).removesuffix(".last.json")).load())

    def test_public_explicit_builder_switch_replaces_source_using_new_selection(self):
        self.assertEqual(basaltwater.run_patch_command(self.patch_args(
            "--build-on", "NEXT-BUILDS", "--deploy", "EXAMPLE.COM/", self.updated,
        )), 0)
        saved = load_setup_command("target.example")
        self.assertEqual(saved.build_on, "NEXT-BUILDS")
        self.assertEqual(saved.deploy_specs, [["sibling.example", self.sibling], ["example.com", self.updated]])
        self.assertEqual(self.builder.call_args.kwargs["host"], "next-builder.example")

    def test_public_conflicting_replacements_refuse_before_source_or_transport(self):
        self.assertEqual(basaltwater.run_patch_command(self.patch_args(
            "--deploy", "EXAMPLE.COM/, sibling.example", self.updated,
            "--deploy", "example.com.", self.old,
        )), 1)
        self.sources.assert_not_called()
        self.builder.assert_not_called()
        self.target.assert_not_called()
        self.delivery.assert_not_called()
        self.apply.assert_not_called()
        self.assertEqual(load_setup_command("target.example").deploy_specs, self.config.deploy_specs)
        self.assertFalse((self.root / "build-setups").exists())

    def test_public_no_build_on_retains_standard_pair_merge_and_transport(self):
        self.assertEqual(basaltwater.run_patch_command(self.patch_args(
            "--no-build-on", "--deploy", "EXAMPLE.COM./", self.updated,
        )), 0)
        saved = load_setup_command("target.example")
        self.assertIsNone(saved.build_on)
        self.assertFalse(saved.artifact_deployments)
        self.assertEqual(saved.deploy_specs, [*self.config.deploy_specs, ["EXAMPLE.COM./", self.updated]])
        self.builder.assert_not_called()
        self.sources.assert_not_called()
        self.apply.assert_called_once()
        self.assertFalse(self.apply.call_args.args[0].artifact_deployments)

    def test_unsupported_patch_preserves_saved_setup_and_credentials(self):
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        for options in (("--node",), ("--go",)):
            for dry_run in (False, True):
                with self.subTest(options=options, dry_run=dry_run), \
                     patch.object(basaltwater, "store_cli_credentials") as credentials, \
                     patch.object(basaltwater, "save_setup_command") as save:
                    self.assertEqual(basaltwater.run_patch_command(self.patch_args(
                        *options, *(["--dry-run"] if dry_run else []),
                    )), 1)
                    credentials.assert_not_called()
                    save.assert_not_called()
                self.assertEqual(
                    {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}, before,
                )
        self.sources.assert_not_called()
        self.builder.assert_not_called()
        self.target.assert_not_called()
        self.apply.assert_not_called()

    def test_unsupported_saved_deploy_preserves_setup_and_credentials(self):
        self.config.install_go = True
        save_setup_command(self.config)
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        with patch.object(basaltwater, "store_cli_credentials") as credentials, \
             patch.object(basaltwater, "save_setup_command") as save:
            args = self.parser.parse_args(["deploy", "target.example", "--yes"])
            self.assertEqual(basaltwater.run_deploy_command(args), 1)
        credentials.assert_not_called()
        save.assert_not_called()
        self.assertEqual({path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}, before)
        self.sources.assert_not_called()
        self.builder.assert_not_called()
        self.apply.assert_not_called()


class BuildSetupTransportTests(unittest.TestCase):
    def config(self, **kwargs):
        return SetupConfig(host="target.example", username="agent", system_type="server_web",
                           machine_type="vm", **kwargs)

    def test_unsupported_setup_refuses_before_provisioning_or_saving(self):
        parser, _, _ = basaltwater.create_basaltwater_parser()
        with tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {"BASALTWATER_WORKSPACE": temporary}))
            stack.enter_context(patch("sys.stdout", new_callable=io.StringIO))
            stack.enter_context(patch("lib.system_utils.get_local_timezone", return_value="UTC"))
            provision = stack.enter_context(patch("lib.proxmox.vm.provision_vm"))
            start = stack.enter_context(patch("lib.proxmox.vm.ensure_vm_running"))
            credentials = stack.enter_context(patch.object(basaltwater, "store_cli_credentials"))
            save = stack.enter_context(patch.object(basaltwater, "save_setup_command"))
            apply = stack.enter_context(patch.object(basaltwater, "run_remote_setup"))
            policy = Path(temporary) / "target.json"
            policy.write_text(json.dumps(enrollment()))
            for options in (("--node",), ("--go",), ("--ssl",), ()):
                for dry_run in (False, True):
                    with self.subTest(options=options, dry_run=dry_run):
                        args = parser.parse_args([
                            "setup", "server_web", "192.0.2.52", "agent",
                            "--provision-on", "192.0.2.10", "--build-on", "builder",
                            "--deploy", "example.com", "https://example.com/source.git",
                            *(["--build-target-policy", str(policy)] if options else []),
                            *options, *(["--dry-run"] if dry_run else []),
                        ])
                        self.assertEqual(basaltwater.run_setup_command(args), 1)
            provision.assert_not_called()
            start.assert_not_called()
            credentials.assert_not_called()
            save.assert_not_called()
            apply.assert_not_called()

    def test_toolchain_runtime_preparation_checks_selection_before_credentials(self):
        config = self.config(build_on="builder", install_go=True,
                             build_target_enrollment=enrollment(),
                             deploy_specs=[["example.com", "https://example.com/source.git"]])
        with patch.object(setup_common, "prepare_runtime_config") as credentials, \
             self.assertRaisesRegex(ValueError, "toolchain"):
            setup_common.prepare_validated_runtime_config(config, None)
        credentials.assert_not_called()

    def test_selected_builder_runs_inside_existing_target_lock_without_recursive_hook(self):
        owned = False

        @contextmanager
        def lock(kind, target):
            nonlocal owned
            self.assertEqual((kind, target), ("setup-target", "target.example"))
            owned = True
            try:
                yield
            finally:
                owned = False

        def build(config, *, apply_setup, publish_profile):
            self.assertTrue(owned)
            self.assertIs(apply_setup, primitive)
            self.assertEqual(config.build_on, "builder")
            self.assertIsNone(publish_profile)
            return 0

        with patch.object(setup_common, "resource_lock", side_effect=lock), \
             patch.object(setup_common, "_run_remote_setup_locked") as primitive, \
             patch("lib.builds.setup.run_build_setup", side_effect=build) as build_call:
            self.assertEqual(setup_common.run_remote_setup(self.config(build_on="builder")), 0)
        primitive.assert_not_called()
        build_call.assert_called_once()
        self.assertFalse(owned)

    def test_standard_setup_and_dry_run_selection_keep_their_boundaries(self):
        with patch.object(setup_common, "resource_lock") as lock, \
             patch.object(setup_common, "_run_remote_setup_locked", return_value=0) as primitive, \
             patch("lib.builds.setup.run_build_setup", return_value=0) as build:
            ordinary = self.config()
            self.assertEqual(setup_common.run_remote_setup(ordinary), 0)
            primitive.assert_called_once_with(ordinary)
            build.assert_not_called()
            lock.reset_mock()
            dry = self.config(build_on="builder", dry_run=True)
            self.assertEqual(setup_common.run_remote_setup(dry), 0)
            lock.assert_not_called()
            build.assert_called_once_with(dry, apply_setup=primitive, publish_profile=None)

    def test_selected_builder_failure_never_enters_standard_setup(self):
        with patch.object(setup_common, "resource_lock"), \
             patch("lib.builds.setup.run_build_setup", side_effect=ValueError("missing builder")), \
             patch("sys.stdout", new_callable=io.StringIO) as stdout, \
             patch.object(setup_common, "_run_remote_setup_locked") as primitive:
            self.assertEqual(setup_common.run_remote_setup(self.config(build_on="missing")), 1)
        self.assertEqual(stdout.getvalue(), "Error: missing builder\n")
        primitive.assert_not_called()

    def test_locked_remote_setup_refuses_even_an_unreadable_build_marker(self):
        with tempfile.TemporaryDirectory() as temporary, \
             patch.dict(os.environ, {"BASALTWATER_WORKSPACE": temporary}), \
             patch("sys.stdout", new_callable=io.StringIO), \
             patch.object(setup_common, "_run_remote_setup_locked") as primitive:
            journal = Path(require_no_pending_build_setup("target.example"))
            journal.parent.mkdir(parents=True)
            journal.symlink_to("missing")
            self.assertEqual(setup_common.run_remote_setup(self.config()), 1)
            self.assertIn(str(journal), sys.stdout.getvalue())
            self.assertTrue(journal.is_symlink())
        primitive.assert_not_called()

    def test_expectations_use_private_args_payload_and_are_not_saved_configuration(self):
        config = self.config(artifact_deployments=True, dry_run=True)
        with patch.object(setup_common, "get_ssh_control_path", return_value="/unused"), \
             patch.object(setup_common, "copy_project_files"), \
             patch.object(setup_common, "prepare_registration_payload", return_value=False), \
             patch.object(setup_common, "_write_remote_args_file",
                          wraps=setup_common._write_remote_args_file) as write, \
             patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(setup_common._run_remote_setup_locked(config, expected_releases=EXPECTED), 0)
        tokens = write.call_args.args[1]
        index = tokens.index("--artifact-releases-json")
        self.assertEqual(json.loads(tokens[index + 1]), EXPECTED)
        self.assertNotIn("artifact_releases_json", config.to_dict())
        self.assertNotIn("--artifact-releases-json", config.to_remote_args())
        with self.assertRaisesRegex(ValueError, "artifact profile replay"):
            setup_common._run_remote_setup_locked(self.config(), expected_releases=EXPECTED)

    def tokens(self, *extra):
        args = setup_common._expand_remote_args(self.config(artifact_deployments=True).to_remote_args())
        return ["remote_setup.py", *args, "--artifact-releases-json", json.dumps(EXPECTED), *extra]

    def test_remote_guard_covers_the_entire_profile_before_any_step_or_setup_marker(self):
        owned = False

        @contextmanager
        def guard(config, expected):
            nonlocal owned
            self.assertTrue(config.artifact_deployments)
            self.assertEqual(expected, EXPECTED)
            self.assertIsNone(config.build_target_enrollment)
            owned = True
            try:
                yield
            finally:
                owned = False

        def run(config, _args):
            self.assertTrue(owned)
            self.assertNotIn("artifact_releases_json", config.to_dict())
            return 0

        with patch.object(sys, "argv", self.tokens()), \
             patch("lib.cachyos.is_cachyos", return_value=False), \
             patch("common.build_target_refresh.expected_artifact_setup", side_effect=guard), \
             patch.object(remote_setup, "_run_configured_setup", side_effect=run) as apply:
            self.assertEqual(remote_setup._run_main(), 0)
        apply.assert_called_once()
        self.assertFalse(owned)

    def test_stale_expectation_or_malformed_json_refuses_before_profile(self):
        with patch.object(sys, "argv", self.tokens()), \
             patch("lib.cachyos.is_cachyos", return_value=False), \
             patch("common.build_target_refresh.expected_artifact_setup",
                   side_effect=RuntimeError("stale generation")), \
             patch.object(remote_setup, "_run_configured_setup") as apply:
            with self.assertRaisesRegex(RuntimeError, "stale generation"):
                remote_setup._run_main()
        apply.assert_not_called()

        tokens = self.tokens()
        tokens[-1] = '[{"application":"site","application":"other"}]'
        with patch.object(sys, "argv", tokens), \
             patch("lib.cachyos.is_cachyos", return_value=False), \
             patch.object(remote_setup, "_run_configured_setup") as apply:
            with self.assertRaisesRegex(ValueError, "duplicate"):
                remote_setup._run_main()
        apply.assert_not_called()

    def test_nonzero_profile_cannot_finish_conversion_scope(self):
        from contextlib import nullcontext

        with patch.object(sys, "argv", self.tokens()), \
             patch("lib.cachyos.is_cachyos", return_value=False), \
             patch("common.build_target_refresh.expected_artifact_setup", return_value=nullcontext()), \
             patch.object(remote_setup, "_run_configured_setup", return_value=1), \
             self.assertRaisesRegex(RuntimeError, "did not complete"):
            remote_setup._run_main()

    def test_hidden_expected_input_cannot_change_enrollment_or_run_ordinary_profile(self):
        for mode in ("disable", "ordinary"):
            tokens = self.tokens(*(["--disable-build-target"] if mode == "disable" else []))
            if mode == "ordinary":
                tokens.remove("--artifact-deployments")
            with self.subTest(mode=mode), patch.object(sys, "argv", tokens), \
                 patch("lib.cachyos.is_cachyos", return_value=False), \
                 patch.object(remote_setup, "_run_configured_setup") as apply, \
                 self.assertRaises(ValueError):
                remote_setup._run_main()
            apply.assert_not_called()


if __name__ == "__main__":
    unittest.main()
