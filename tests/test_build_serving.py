"""Approved serving metadata uses the ordinary prebuilt activation boundary."""

from __future__ import annotations

import copy
import errno
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from lib.atomic_io import rename_path_durable
from lib.builds.artifacts import create_artifact
from lib.builds.manifest import request_from_manifest
from lib.builds.setup_plan import prepare_delivery_plan
from lib.builds.target_activation import _bindings_manifest, _runtime_collisions
from lib.builds.target_policy import authorize_target_deployment, parse_target_policy, capabilities_for_principal
from lib.deployment import DeploymentOrchestrator
from lib.manifest_serving import parse_runtime, runtime_from_component
from lib.project_manifest import artifact_paths, parse_manifest
from tests.test_build_setup_plan import enrollment, capabilities
from tests.test_build_runtime import _elf64
from tests import test_build_target_activation as activation_tests


def service(exec_only=False, stun=3478):
    entry = {
        "name": "api", "type": "service", "domain": "{{domain}}", "path": "/v1",
        "port": "auto", "build": "go build ./...", "env": {"CGO_ENABLED": "0"},
        "health": "/up", "binary": ".basaltwater/bin/sampleapi",
        "runtime_env": {"APP_ADDR": "127.0.0.1:{{port}}",
                        "APP_DATABASE": "{{data_dir}}/sampleapi.db",
                        "SECURE_COOKIES": "true", "TRUST_PROXY": "true"},
        "sqlite_backup": "{{data_dir}}/sampleapi.db", "backup_retention": 14,
    }
    if exec_only:
        entry.pop("binary")
        entry.update(exec="{{release_dir}}/.basaltwater/bin/antistatic-server -host 127.0.0.1 "
                     "-port {{port}} -trust-proxy -trusted-proxy-cidrs 127.0.0.1/32,::1/128 "
                     f"-stun-port {stun}", runtime_env={"ANTISTATIC_DATA_DIR": "{{data_dir}}"},
                     health="/health", sqlite_backup=None, backup_retention=10,
                     release_check="{{release_dir}}/.basaltwater/bin/antistatic-server "
                                   "-check http://127.0.0.1:{{port}}",
                     public_udp=[{"port": 3478, "hostname": "stun.example.com"}] if stun else [])
    return entry


class ServingTests(unittest.TestCase):
    def plan(self, entry, grant=True):
        manifest = parse_manifest({"version": 1, "build_runtimes": ["go"], "components": [entry]})
        configured = enrollment()
        routes = configured["policy"]["applications"]["site"]["components"]
        routes.pop("web")
        if grant:
            routes["api"]["runtime"] = runtime_from_component(manifest.components[0])
        plan = prepare_delivery_plan(
            manifest, destination="example.com", source={"revision": "b" * 40,
            "snapshot_sha256": "c" * 64, "manifest_sha256": "d" * 64},
            source_path="/tmp/absent.snapshot", request_id="a" * 32, idempotency_key="e" * 32,
            target_enrollment=configured, target_principal="alice", builder_capabilities=capabilities())
        checked = authorize_target_deployment(configured["policy"], principal="alice", application="site",
                                              request=plan.request, deployment=plan.deployment)
        return manifest, plan, checked, configured

    def test_ordinary_manifests_preserve_runtime_through_real_prebuilt_activation(self):
        for entry, cross_device in ((service(), False), (service(True), False), (service(True, 0), True)):
            with self.subTest(entry=entry, cross_device=cross_device), tempfile.TemporaryDirectory() as temporary:
                original, plan, checked, _ = self.plan(entry)
                _, reconstructed = _bindings_manifest(checked["bindings"], plan.request, "alice")
                expected = original.components[0]
                actual = reconstructed.components[0]
                for field in ("exec", "runtime_env", "sqlite_backup", "backup_retention", "public_udp", "health",
                              "release_check"):
                    self.assertEqual(getattr(actual, field), getattr(expected, field))
                self.assertEqual(plan.request, request_from_manifest(original, request_id="a" * 32,
                                 project="approved-source", source=plan.request["source"],
                                 platform=plan.request["platform"], limits=plan.request["limits"]))
                self.assertNotIn("runtime", plan.request["components"][0])
                root = Path(temporary)
                workspace = root / "workspace"
                binary = workspace / artifact_paths(expected)[0]
                binary.parent.mkdir(parents=True)
                binary.write_bytes(_elf64())
                binary.chmod(0o755)
                bundle = root / "release.bundle"
                artifact = create_artifact(str(workspace), plan.request, str(bundle))
                staging = root / "staging"
                staging.mkdir(mode=0o700)
                units = root / "units"
                units.mkdir()
                response = MagicMock()
                response.__enter__.return_value.status = 200
                manager = DeploymentOrchestrator(base_dir=str(root / "apps"), deploy_user="root", deploy_group="root")

                def rename(source, destination):
                    if cross_device and Path(source).parent.parent == staging:
                        raise OSError(errno.EXDEV, "cross-device fixture")
                    rename_path_durable(source, destination)

                with patch("lib.deployment.SYSTEMD_UNIT_DIR", str(units)), patch(
                    "lib.deployment.run", return_value=MagicMock(returncode=0, stdout="", stderr="")
                ), patch("lib.unit_transaction.run", return_value=MagicMock(returncode=0, stdout="")), patch.object(
                    manager, "_get_used_ports", return_value=set()
                ), patch.object(manager, "_find_free_port", return_value=8123), patch(
                    "lib.deployment.create_managed_service"
                ) as install, patch("lib.deployment.run_release_check") as release_check, patch("lib.deployment.open_loopback", return_value=response) as health, patch(
                    "lib.deployment.rename_path_durable", side_effect=rename
                ), patch.object(manager, "_copy_deployment_source", wraps=manager._copy_deployment_source) as copy_tree:
                    manager.deploy_prebuilt(reconstructed, str(bundle), plan.request, artifact["sha256"],
                                            None, "/app", "https://example.com/source.git", staging_root=str(staging),
                                            target_platform=plan.request["platform"])
                self.assertEqual(copy_tree.call_count, int(cross_device))
                if entry.get("release_check"):
                    release_check.assert_called_once()
                    self.assertEqual(release_check.call_args.args[1],
                                     f"{root}/apps/app/.basaltwater/bin/antistatic-server "
                                     f"-check http://127.0.0.1:{health.call_args.args[0].full_url.split(':')[2].split('/')[0]}")
                else:
                    release_check.assert_not_called()
                self.assertEqual(list(staging.iterdir()), [])
                self.assertEqual(health.call_args.args[0].full_url, "http://127.0.0.1:8123" + entry["health"])
                env = install.call_args.kwargs["runtime_env"]
                if expected.exec:
                    self.assertIn("-port 8123", install.call_args.args[1])
                    self.assertIn("-stun-port " + ("3478" if expected.public_udp else "0"), install.call_args.args[1])
                    self.assertIn("ANTISTATIC_DATA_DIR", env)
                else:
                    self.assertEqual(env["APP_ADDR"], "127.0.0.1:8123")
                    self.assertTrue(env["APP_DATABASE"].endswith("/data/sampleapi.db"))
                    self.assertEqual(env["SECURE_COOKIES"], "true")

    def test_runtime_requires_exact_grant_and_affects_binding_digest(self):
        with self.assertRaisesRegex(PermissionError, "the grant has no runtime settings"):
            self.plan(service(), grant=False)
        _, plan, checked, configured = self.plan(service())
        changed = copy.deepcopy(plan.deployment)
        changed["components"][0]["runtime"]["backup_retention"] = 13
        with self.assertRaisesRegex(PermissionError, r"'site' \(changed settings: backup_retention\)"):
            authorize_target_deployment(configured["policy"], principal="alice", application="site",
                                        request=plan.request, deployment=changed)
        configured["policy"]["applications"]["site"]["components"]["api"]["runtime"]["backup_retention"] = 13
        other = authorize_target_deployment(configured["policy"], principal="alice", application="site",
                                           request=plan.request, deployment=changed)
        self.assertNotEqual(checked["bindings_sha256"], other["bindings_sha256"])
        self.assertNotIn("runtime", capabilities_for_principal(configured["policy"], principal="alice")["applications"]["site"]["components"][0])
        with self.assertRaises(PermissionError):
            _bindings_manifest(checked["bindings"], plan.request, "bob")

    def test_changed_manifest_runtime_reports_destination_settings_and_update_flag(self):
        _, plan, _, configured = self.plan(service(True, stun=0))
        changed = service(True)
        changed["runtime_env"]["ANTISTATIC_DATA_DIR"] = "{{data_dir}}/private-value"
        with self.assertRaises(PermissionError) as caught:
            prepare_delivery_plan(
                parse_manifest({"version": 1, "components": [changed]}), destination="example.com",
                source=plan.request["source"], source_path="/absent", request_id="a" * 32,
                idempotency_key="b" * 32, target_enrollment=configured, target_principal="alice",
                builder_capabilities=capabilities(), build_tools=("go",),
            )
        message = str(caught.exception)
        self.assertTrue(message.startswith("example.com: Target component 'api' runtime is not approved"))
        self.assertIn("changed settings: exec, public_udp, runtime_env)", message)
        self.assertIn("--build-target-auto", message)
        self.assertNotIn("private-value", message)
        self.assertNotIn("-stun-port", message)

    def test_runtime_rejects_unsafe_commands_paths_expansion_and_secret_bindings(self):
        values = [{"exec": command} for command in (
            "/bin/sh", "{{release_dir}}/bin/python3", "{{release_dir}}/../outside",
            "'{{release_dir}}/bin/api'", "{{release_dir}}/bin/api --value $TOKEN",
            "{{release_dir}}/bin/api --value %n", '{{release_dir}}/bin/api "unterminated',
        )] + [{"working_dir": path} for path in (
            "/etc", "{{release_dir}}/../other", "{{data_dir}}/{{path}}", "{{release_dir}}//bin",
        )] + [{"env_file": "/etc/secret"}, {"secret": "name"}, {"port": True},
              {"sqlite_backup": "/tmp/app.db"}, {"runtime_env": {"VALUE": "{{env_file}}"}},
              {"runtime_env": {"VALUE": "%n"}},
              {"runtime_env": {"STUN": "{{udp_3478}}"}, "public_udp": [{"port": 3478}]}]
        for value in values:
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_runtime(value)

    def test_policy_and_retained_manifests_reject_udp_and_port_conflicts(self):
        original, _, _, configured = self.plan(service(True))
        with self.assertRaisesRegex(ValueError, "declared by both"):
            _runtime_collisions([original, original])
        grant = copy.deepcopy(configured["policy"]["applications"]["site"])
        grant["deployment_root"] = "/srv/apps/other"
        grant["components"]["api"]["domain"] = "other.example"
        configured["policy"]["applications"]["other"] = grant
        with self.assertRaisesRegex(ValueError, "UDP ports: 3478 is declared by 'other/api' and 'site/api'.*public-udp=off"):
            parse_target_policy(configured["policy"])
        for application in configured["policy"]["applications"].values():
            application["components"]["api"]["runtime"].update(public_udp=[], port=8123)
        with self.assertRaisesRegex(ValueError, "service ports: 8123 is declared by 'other/api' and 'site/api'"):
            parse_target_policy(configured["policy"])
        original.components[0].public_udp = []
        original.components[0].port = 8123
        with self.assertRaisesRegex(ValueError, "service port"):
            _runtime_collisions([original], {8123})

    def test_retained_runtime_replay_and_conflicts_precede_release_changes(self):
        fixture = activation_tests.TargetReleaseActivationTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        first, request = fixture.inputs(service=True)
        runtime = parse_runtime({"runtime_env": {"DATA": "{{data_dir}}"},
                                 "public_udp": [{"port": 3478}]})
        first["components"][0]["runtime"] = runtime
        fixture.activate(first, request)
        before = fixture.evidence()
        fixture.deploy.reset_mock()
        fixture.activator.reconcile_installed()
        self.assertEqual(fixture.manifests[-1].components[0].runtime_env, {"DATA": "{{data_dir}}"})
        self.assertEqual(fixture.evidence()["state/releases.json"], before["state/releases.json"])
        before = fixture.evidence()
        fixture.deploy.reset_mock()
        fixture.publish.reset_mock()
        other, job = fixture.inputs("other", service=True, domain="other.example")
        other["components"][0]["runtime"] = copy.deepcopy(runtime)
        with self.assertRaisesRegex(ValueError, "declared by both"):
            fixture.activate(other, job)
        fixture.deploy.assert_not_called()
        fixture.publish.assert_not_called()
        self.assertEqual(fixture.evidence(), before)

    def test_udp_listener_moves_once_its_previous_owner_releases_it(self):
        fixture = activation_tests.TargetReleaseActivationTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        # Replacing a running service deploys inside the paused-Nginx callback.
        fixture.publish.side_effect = lambda *_args, while_paused=None, **_kwargs: while_paused and while_paused()
        listener = parse_runtime({"public_udp": [{"port": 3478}]})
        old, request = fixture.inputs(service=True)
        old["components"][0]["runtime"] = listener
        fixture.activate(old, request)
        new, job = fixture.inputs("other", service=True, domain="other.example")
        new["components"][0]["runtime"] = copy.deepcopy(listener)
        released = copy.deepcopy(old)
        released["components"][0]["runtime"] = parse_runtime({})
        fixture.activate(released, request, generation=2)
        fixture.activate(new, job, generation=3)
        self.assertEqual([item.port for item in fixture.udp.call_args.args[0]], [3478])
