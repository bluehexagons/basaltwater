"""Setup orchestration ordering, offline admission and durable ownership."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager, nullcontext, redirect_stdout
from dataclasses import replace
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import sys

from lib.config import SetupConfig
from lib.headscale.config import merge_headscale_settings
from lib.headscale.management import ManagementBinding
from lib.headscale.registry import HeadscaleServer, list_servers, mutate_servers
from lib.headscale.setup import preflight_setup, run_setup
from lib.headscale.transport import SSHBinding
from lib.setup_common import run_remote_setup


class SetupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = temp.name
        Path(temp.name).chmod(0o700)
        self.server = HeadscaleServer("e23c52b1-1e80-4f91-9a68-f15c530c1d21", "mesh",
                                      "https://vpn.example.com", "managed")
        mutate_servers(self.workspace, lambda records: ([self.server], None))
        self.config = SetupConfig(host="worker.example.com", username="agent", system_type="server_lite",
            ssh_key="/private/root_key", tailscale_server="mesh", tailscale_server_id=self.server.id,
            tailscale_login_server=self.server.url, tailscale_tags=["tag:dns"], unbound=True)
        self.authority = ManagementBinding(self.server.id, self.server.url,
            SSHBinding("control.example.com", "/private/control_key", "/private/known_hosts"))
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(redirect_stdout(io.StringIO()))
        self.credentials = self.stack.enter_context(patch("lib.headscale.setup._credentials"))
        self.resolve = self.stack.enter_context(patch("lib.headscale.setup.resolve_management", return_value=self.authority))
        self.journal = self.stack.enter_context(patch("lib.headscale.setup.inspect_enrollment", return_value=None))
        self.events = []
        self.enroll = self.stack.enter_context(patch("lib.headscale.setup.enroll_machine",
            side_effect=lambda *a, **k: self.events.append("enroll") or {"node": {}}))
        self.backup = self.stack.enter_context(patch("lib.headscale.setup._keep_backup"))
        self.certify = self.stack.enter_context(patch("lib.headscale.setup.certify_machine",
            side_effect=lambda *a, **k: self.events.append("certify") or {"name": "worker.mesh.example.com", "reason": None}))
        self.bind = self.stack.enter_context(patch("lib.headscale.setup.bind_management"))
        self.reach = self.stack.enter_context(patch("lib.headscale.setup.check_reachability", return_value=[]))

    def prepare(self, config, **kwargs):
        self.assertEqual(kwargs, {"client_preparation": True})
        self.assertIsNone(config.unbound)
        self.assertIsNone(config.deploy_specs)
        self.events.append("prepare")
        return 0

    def final(self, config):
        self.assertIs(config, self.config)
        self.assertTrue(config.unbound)
        self.events.append("final")
        return 0

    def run_flow(self, **kwargs):
        return run_setup(self.config, workspace=self.workspace,
            apply_setup=kwargs.get("prepare", self.prepare), apply_profile=kwargs.get("final", self.final))

    def test_enrollment_precedes_unbound_and_original_profile_survives(self):
        before = self.config.to_dict()
        self.assertEqual(0, self.run_flow())
        self.assertEqual(["prepare", "enroll", "final"], self.events)
        self.assertEqual(before, self.config.to_dict())

    def test_a_machine_with_a_panel_is_certified_before_its_profile_and_never_fails_setup(self):
        self.config.web_panel_port, self.config.enable_ssl = 443, True
        self.assertEqual(0, self.run_flow())
        self.assertEqual(["prepare", "enroll", "certify", "final"], self.events)
        for outcome, message in (
            ({"name": "worker.mesh.example.com", "reason": None}, "nothing to install"),
            ({"name": "worker.mesh.example.com", "reason": "disabled"}, "patch the control server with --headscale-certificates"),
            ({"name": "worker.mesh.example.com", "reason": "The token expired"}, "No public certificate for worker.mesh.example.com: The token expired."),
            (RuntimeError("private detail"), "patch it first if it runs an earlier version"),
        ):
            with self.subTest(message), redirect_stdout(io.StringIO()) as output:
                self.certify.side_effect = [outcome]
                self.assertEqual(0, self.run_flow())
                self.assertIn(message, output.getvalue())
                self.assertNotIn("private detail", output.getvalue())

    def test_new_devices_and_hosting_changes_are_backed_up(self):
        self.assertEqual(0, self.run_flow(final=lambda c: self.backup.assert_not_called() or 0))
        self.assertEqual((self.server.id, "mesh"), self.backup.call_args.args)
        self.enroll.side_effect = lambda *a, **k: {"node": {}, "already_enrolled": True}
        self.backup.reset_mock()
        self.assertEqual(0, self.run_flow(final=lambda c: 0))
        self.backup.assert_not_called()
        self.hosting()
        self.assertEqual(0, self.run_flow(final=lambda c: 0))
        self.assertEqual((self.config.headscale_registration_id, "new-mesh"), self.backup.call_args.args)

    def test_each_stage_failure_stops_following_stages(self):
        self.assertEqual(7, self.run_flow(prepare=lambda *a, **k: 7))
        self.assertEqual([], self.events)
        self.enroll.side_effect = RuntimeError("unconfirmed")
        with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
            self.run_flow()
        self.assertEqual(["prepare"], self.events)
        self.events.clear()
        self.enroll.side_effect = lambda *a, **k: self.events.append("enroll")
        self.assertEqual(9, self.run_flow(final=lambda c: 9))
        self.assertEqual(["prepare", "enroll"], self.events)
        self.bind.assert_not_called()

    def test_power_outcome_remains_inside_setup_target_lock(self):
        active = []
        @contextmanager
        def lock(*args, **kwargs):
            active.append(True)
            try:
                yield
            finally:
                active.clear()

        def apply(config, **kwargs):
            self.assertTrue(active)
            if kwargs:
                return self.prepare(config, **kwargs)
            return self.final(config)

        def power(config):
            self.assertTrue(active)
            self.events.append("power")
            return 8

        with patch("lib.setup_common.resource_lock", side_effect=lock), \
                patch("lib.setup_common._run_remote_setup_locked", side_effect=apply):
            self.assertEqual(8, run_remote_setup(self.config, after_setup=power))
        self.assertEqual(["prepare", "enroll", "final", "power"], self.events)

    def test_missing_authority_or_uncertain_journal_rejects_before_preparation(self):
        self.resolve.side_effect = ValueError("missing authority")
        with self.assertRaisesRegex(ValueError, "authority"):
            self.run_flow()
        self.resolve.side_effect = None
        self.journal.return_value = {"phase": "delivering"}
        with self.assertRaisesRegex(ValueError, "retained enrollment"):
            self.run_flow()
        self.assertEqual([], self.events)

    def test_dry_run_with_builder_is_offline_and_does_not_dispatch(self):
        self.config.dry_run = True
        self.config.build_on = "builder"
        self.config.machine_type = "vm"
        self.config.deploy_specs = [["site.example.com", "https://example.com/repo.git"]]
        before = self.config.to_dict()
        with patch("lib.setup_common.resource_lock", side_effect=AssertionError("lock")), \
                patch("lib.setup_common._run_remote_setup_locked", side_effect=AssertionError("transport")), \
                patch("lib.builds.setup.run_build_setup", side_effect=AssertionError("builder")):
            self.assertEqual(0, run_remote_setup(self.config))
        self.credentials.assert_not_called()
        self.enroll.assert_not_called()
        self.assertEqual(before, self.config.to_dict())

    def test_untagged_selection_preserves_existing_preparation_dispatch(self):
        self.config.tailscale_tags = None
        self.config.unbound = None
        with patch("lib.setup_common.resource_lock", return_value=nullcontext()), \
                patch("lib.setup_common._run_remote_setup_locked", return_value=0) as apply:
            self.assertEqual(0, run_remote_setup(self.config))
        apply.assert_called_once_with(self.config)
        self.enroll.assert_not_called()

    def test_internal_target_preparation_does_not_dispatch_or_persist_profile(self):
        import remote_setup

        preparation = SetupConfig(host="localhost", username="agent", system_type="server_lite",
                                  machine_type="vm", tailscale_login_server=self.server.url)
        with patch.object(sys, "argv", ["remote_setup.py", "--system-type", "server_lite",
                "--username", "agent", "--prepare-tailscale-client"]), \
                patch("lib.cachyos.is_cachyos", return_value=False), \
                patch.object(remote_setup, "config_from_remote_args", return_value=preparation), \
                patch("plugins.headscale.prepare_tailscale_client") as prepare, \
                patch.object(remote_setup, "_run_configured_setup", side_effect=AssertionError("profile")), \
                patch.object(remote_setup, "save_setup_config", side_effect=AssertionError("persistence")):
            self.assertEqual(0, remote_setup._run_main())
        prepare.assert_called_once_with(preparation)

    def test_client_preparation_forwards_legacy_builder_and_runner_upgrade_flags(self):
        self.config.is_build_server = True
        self.config.enable_github_runner = True
        self.config.ci_repository = "owner/repo"
        self.config.ci_allowed_users = ["alice"]
        observed = []

        def capture_prepare(config, **kwargs):
            observed.append(kwargs)
            return 0

        self.assertEqual(0, self.run_flow(prepare=capture_prepare))
        self.assertEqual(observed, [{
            "client_preparation": True,
            "upgrade_github_runner": True,
            "upgrade_build_host": True,
        }])

    def test_early_remote_setup_modes_release_coordinator_drain_when_present(self):
        import remote_setup

        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory, "slot.lock")
            lock.touch()
            for argv, custom_steps, target_patch in (
                (["remote_setup.py", "--system-type", "server_lite", "--username", "agent",
                  "--prepare-tailscale-client"], None, "plugins.headscale.prepare_tailscale_client"),
                (["remote_setup.py", "--steps", "bootstrap_build_target", "--username", "agent"],
                 "bootstrap_build_target", "common.build_target_bootstrap.bootstrap_build_target"),
            ):
                events = []

                @contextmanager
                def fake_maintenance():
                    events.append("maintenance-enter")
                    yield
                    events.append("maintenance-exit")

                cfg = SetupConfig(host="localhost", username="agent", system_type="server_lite",
                                  machine_type="vm", custom_steps=custom_steps)
                with self.subTest(argv=argv), \
                        patch.object(sys, "argv", argv), \
                        patch("lib.cachyos.is_cachyos", return_value=False), \
                        patch("lib.builds.coordinator.LOCK", str(lock)), \
                        patch("lib.builds.coordinator.maintenance", side_effect=fake_maintenance), \
                        patch.object(remote_setup, "config_from_remote_args", return_value=cfg), \
                        patch(target_patch, side_effect=lambda _c: events.append("action")):
                    self.assertEqual(0, remote_setup._run_main())
                self.assertEqual(events, ["maintenance-enter", "action", "maintenance-exit"])

    def test_preparation_preserves_active_firewall_when_client_verification_fails(self):
        from plugins.headscale import prepare_tailscale_client

        config = replace(self.config, unbound=None)
        with patch("common.headscale_preflight.preflight_network_services"), \
                patch("lib.remote_utils.is_dry_run", return_value=False), \
                patch("lib.remote_utils.missing_packages", return_value=[]), \
                patch("lib.remote_utils.run") as run, \
                patch("security.steps.configure_firewall") as firewall, \
                patch("common.tailscale_steps.configure_tailscale", side_effect=ValueError("identity differs")):
            run.return_value.returncode = 0
            with self.assertRaisesRegex(ValueError, "identity differs"):
                prepare_tailscale_client(config)
            firewall.assert_not_called()

    def test_minimal_guest_installs_verified_tools_before_client_preflight(self):
        from plugins.headscale import prepare_tailscale_client

        events = []
        required = ["ca-certificates", "curl", "iproute2", "iptables"]
        installed = set()
        def run(command, **kwargs):
            events.append(command)
            if isinstance(command, list) and "install" in command:
                installed.update(command[command.index("-y") + 1:])
            return type("Result", (), {"returncode": 0})()

        def configure(config):
            self.assertEqual(set(required), installed)
            events.append("client")

        with patch("common.headscale_preflight.preflight_network_services"), \
                patch("lib.remote_utils.is_dry_run", return_value=False), \
                patch("lib.remote_utils.missing_packages", side_effect=[required, []]) as packages, \
                patch("lib.remote_utils.run", side_effect=run), \
                patch("security.steps.configure_firewall") as firewall, \
                patch("common.tailscale_steps.configure_tailscale", side_effect=configure):
            prepare_tailscale_client(replace(self.config, unbound=None))
        self.assertEqual(2, packages.call_count)
        self.assertTrue(all(c.args == (required,) for c in packages.call_args_list))
        self.assertEqual("update", events[0][-1])
        self.assertEqual(["install", "-y", *required], events[1][-6:])
        firewall.assert_not_called()
        self.assertEqual("client", events[-1])

    def test_preparation_does_not_continue_after_package_failure(self):
        from plugins.headscale import prepare_tailscale_client

        for fail_at in ("update", "install", "verify"):
            with self.subTest(fail_at=fail_at):
                def run(command, **kwargs):
                    if fail_at in command:
                        raise RuntimeError("package failure")
                with patch("common.headscale_preflight.preflight_network_services"), \
                        patch("lib.remote_utils.is_dry_run", return_value=False), \
                        patch("lib.remote_utils.missing_packages", return_value=["curl"]), \
                        patch("lib.remote_utils.run", side_effect=run), \
                        patch("security.steps.configure_firewall") as firewall, \
                        patch("common.tailscale_steps.configure_tailscale") as client:
                    with self.assertRaises((RuntimeError, ValueError)):
                        prepare_tailscale_client(replace(self.config, unbound=None))
                firewall.assert_not_called()
                client.assert_not_called()

    def test_preparation_admission_and_dry_run_precede_package_mutation(self):
        from plugins.headscale import prepare_tailscale_client

        for dry_run in (False, True):
            with self.subTest(dry_run=dry_run), \
                    patch("common.headscale_preflight.preflight_network_services",
                          side_effect=None if dry_run else ValueError("unsupported guest")), \
                    patch("lib.remote_utils.missing_packages") as packages, \
                    patch("lib.remote_utils.run") as run, \
                    patch("common.tailscale_steps.configure_tailscale") as client:
                config = replace(self.config, unbound=None, dry_run=dry_run)
                if dry_run:
                    prepare_tailscale_client(config)
                else:
                    with self.assertRaisesRegex(ValueError, "unsupported guest"):
                        prepare_tailscale_client(config)
                packages.assert_not_called()
                run.assert_not_called()
                client.assert_not_called()

    def test_enrolled_rerun_reobserves_without_issuing_key(self):
        from lib.headscale import management

        identity = {"node_id": "7", "addresses": ["100.64.0.7"], "login_server": self.server.url,
                    "tags": ["tag:dns"], "online": True, "hostname": "worker"}
        node = {"node_id": "7", "id": "7", "user_id": None, "online": True,
                "addresses": ["100.64.0.7"], "tags": ["tag:dns"]}
        actions = []
        def exchange(binding, service, request):
            actions.append((service, request["action"]))
            if service == "client":
                return {"phase": "enrolled", "identity": identity}
            if request["action"] == "identity":
                return {"endpoint": self.server.url, "version": "0.29.7"}
            self.assertEqual("inspect", request["action"])
            return {"nodes": [node]}

        with patch.object(management, "resolve_management", return_value=self.authority), \
                patch.object(management, "_journal", return_value=None), \
                patch.object(management, "resource_lock", return_value=nullcontext()), \
                patch.object(management, "exchange", side_effect=exchange), \
                patch.object(management, "_record_machine"), \
                patch.object(management, "write_private", side_effect=AssertionError("new attempt")):
            target = SSHBinding("worker.example.com", "/private/key", "/private/known_hosts")
            with self.assertRaisesRegex(ValueError, "tags differ"):
                management.enroll_machine(self.server.id, target, ["tag:service"])
            self.assertEqual([("management", "identity"), ("client", "inspect")], actions)
            actions.clear()
            result = management.enroll_machine(self.server.id,
                                               target, ["tag:dns"])
        self.assertTrue(result["already_enrolled"])
        self.assertEqual([("management", "identity"), ("client", "inspect"), ("management", "inspect")], actions)

    def test_corrected_tags_merge_and_controller_metadata_omitted_from_remote(self):
        changed = replace(self.config, tailscale_tags=["tag:service"])
        self.assertEqual(["tag:service"], merge_headscale_settings(self.config, changed)["tailscale_tags"])
        self.assertEqual(["tag:dns"], self.config.tailscale_tags)
        restored = SetupConfig.from_dict(self.config.host, self.config.system_type, self.config.to_dict())
        self.assertEqual(["tag:dns"], restored.tailscale_tags)
        self.assertIn("--tailscale-tag tag:dns", restored.to_setup_command())
        self.assertNotIn("--tailscale-tag", " ".join(restored.to_remote_args()))
        with self.assertRaisesRegex(ValueError, "named"):
            replace(self.config, tailscale_server=None, tailscale_server_id=None)

    def test_reconciled_enrollment_accepts_corrected_tags_before_native_inspection(self):
        from lib.headscale.management import inspect_enrollment
        from lib.headscale.private import write_private
        from lib.headscale.setup import target_binding

        journal = {"schema": 1, "attempt": "00000000-0000-4000-8000-000000000001",
                   "server_id": self.server.id, "endpoint": self.server.url,
                   "control": self.authority.ssh.to_dict(),
                   "target": target_binding(self.config, workspace=self.workspace).to_dict(),
                   "tags": ["tag:service"], "phase": "complete", "key_id": "", "node_id": ""}
        path = str(Path(self.workspace) / "headscale-enrollment.json")
        self.journal.side_effect = lambda **kwargs: inspect_enrollment(**kwargs)
        write_private(path, journal)
        with self.assertRaisesRegex(ValueError, "Retained target enrollment differs"):
            self.run_flow()
        self.assertEqual([], self.events)
        journal["phase"] = "reconciled"
        write_private(path, journal)
        self.assertEqual(0, self.run_flow())
        self.assertEqual(["prepare", "enroll", "final"], self.events)
        self.assertEqual(["tag:dns"], self.enroll.call_args.args[2])

    def hosting(self):
        self.config = SetupConfig(host="control.example.com", username="agent", system_type="server_lite",
            ssh_key="/private/root_key", headscale=True, headscale_name="new-mesh",
            headscale_domain="new-vpn.example.com", headscale_base_domain="mesh.example.net",
            headscale_onboarding_domain="join.example.com", headscale_public_ipv4="198.51.100.34")

    def test_hosting_partial_binding_failure_retains_exact_uuid_and_rename(self):
        self.hosting()
        preflight_setup(self.config, workspace=self.workspace)
        ident = self.config.headscale_registration_id
        self.bind.side_effect = RuntimeError("unconfirmed binding")
        with self.assertRaisesRegex(RuntimeError, "binding"):
            self.run_flow(final=lambda c: 0)
        self.assertIn(ident, [s.id for s in list_servers(self.workspace)])
        self.config.headscale_name = "renamed"
        self.bind.side_effect = None
        self.assertEqual(0, self.run_flow(final=lambda c: 0))
        selected = next(s for s in list_servers(self.workspace) if s.id == ident)
        self.assertEqual("renamed", selected.name)
        self.assertEqual("https://join.example.com", selected.onboarding_url)
        self.assertEqual(ident, self.bind.call_args.args[0])
        self.assertEqual("control.example.com", self.bind.call_args.args[1].host)

    def test_hosting_unknown_collision_and_retained_authority_changes_fail_locally(self):
        self.hosting()
        self.config.headscale_name = "mesh"
        with self.assertRaisesRegex(ValueError, "ownership"):
            preflight_setup(self.config, workspace=self.workspace)
        self.config.headscale_name = "new-mesh"
        preflight_setup(self.config, workspace=self.workspace)
        for field, value in (("ssh_key", "/private/other_key"),
                             ("headscale_domain", "other.example.com")):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "authority changed"):
                preflight_setup(replace(self.config, **{field: value}), workspace=self.workspace)
        self.assertEqual([], self.events)

    def test_rebuilt_control_server_keeps_its_saved_network(self):
        self.hosting()
        self.assertEqual(0, self.run_flow(final=lambda c: 0))
        ident = self.config.headscale_registration_id
        self.hosting()
        self.assertEqual(0, self.run_flow(final=lambda c: 0))
        self.assertEqual(ident, self.config.headscale_registration_id)
        self.assertEqual(1, sum(s.name == "new-mesh" for s in list_servers(self.workspace)))
        self.hosting()
        self.config.headscale_domain = "elsewhere.example.com"
        with self.assertRaisesRegex(ValueError, "ownership"):
            preflight_setup(self.config, workspace=self.workspace)

    def test_hosting_dry_run_names_each_automatic_change(self):
        self.hosting()
        self.config.dry_run = True
        self.config.headscale_dns = True
        self.config.headscale_user, self.config.headscale_access = "alice", "personal"
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(0, self.run_flow(final=lambda c: self.fail("dry run applied")))
        for expected in ("records current for new-vpn.example.com, join.example.com",
                         "Create alice", "personal access preset"):
            self.assertIn(expected, output.getvalue())

    def test_hosting_applies_people_and_access_once_after_binding(self):
        self.hosting()
        self.config.headscale_user, self.config.headscale_access = "alice", "personal"
        users = [{"id": "1", "name": "bob"}]
        with patch("lib.headscale.setup.administer", side_effect=lambda ident, action, values, **options: (
                    self.events.append((action, values)) or {"users": users})) as administer, \
                patch("lib.headscale.setup.manage_access", return_value={"mode": "personal", "changed": True}) as access:
            self.assertEqual(0, self.run_flow(final=lambda c: self.bind.assert_not_called() or 0))
            self.assertEqual([("users_list", {}), ("users_create", {"name": "alice"})], self.events)
            self.assertEqual(self.config.headscale_registration_id, administer.call_args.args[0])
            self.assertEqual("personal", access.call_args.args[1])
            self.events.clear()
            users.append({"id": "2", "name": "alice"})
            self.assertEqual(0, self.run_flow(final=lambda c: 0))
            self.assertEqual([("users_list", {})], self.events)
            self.assertEqual("control.example.com", self.reach.call_args.args[2])
            # Saved settings omit both, so a rerun changes neither.
            administer.reset_mock()
            access.reset_mock()
            self.config = SetupConfig.from_dict(self.config.host, self.config.system_type, self.config.to_dict())
            self.assertEqual(0, self.run_flow(final=lambda c: 0))
        administer.assert_not_called()
        access.assert_not_called()

    def test_dns_token_is_checked_before_provisioning(self):
        from lib.headscale.public_dns import PublicDNSError, TokenRefused

        self.hosting()
        self.config.headscale_dns = True
        with patch("lib.headscale.dns_token.check_access") as check:
            preflight_setup(self.config, workspace=self.workspace)
            check.assert_not_called()  # The server keeps the copy it has.
            self.config.headscale_dns_token = "t" * 40
            preflight_setup(self.config, workspace=self.workspace)
            check.assert_called_once_with("t" * 40, ["new-vpn.example.com", "join.example.com"])
            for failure, token_file, expected in (
                (TokenRefused("Invalid token"), None, "Invalid token. If the saved token expired or was revoked, replace it: basaltw credentials cloudflare example.com"),
                (TokenRefused("Invalid token"), "/private/token", "Invalid token"),
                (PublicDNSError("vpn is a CNAME record"), None, "vpn is a CNAME record"),
            ):
                check.side_effect = failure
                with self.subTest(expected=expected), self.assertRaises(ValueError) as caught:
                    preflight_setup(replace(self.config, headscale_dns_token_file=token_file), workspace=self.workspace)
                self.assertEqual(expected, str(caught.exception))
            check.reset_mock()
            preflight_setup(replace(self.config, dry_run=True), workspace=self.workspace)
            check.assert_not_called()

    def test_hosting_final_failure_does_not_register(self):
        self.hosting()
        self.assertEqual(8, self.run_flow(final=lambda c: 8))
        self.assertEqual([self.server], list_servers(self.workspace))
        self.bind.assert_not_called()
