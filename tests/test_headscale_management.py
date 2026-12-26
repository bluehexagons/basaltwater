"""Controller authorization, private delivery, and interrupted-attempt contracts."""

from __future__ import annotations

import argparse
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import tempfile
import uuid

from common.service_tools import headscale_management as server, headscale_client_remote as target
from lib.headscale import management
from lib.headscale import registry
from lib.headscale.management_cli import add_headscale_management_parser, run_headscale_management_command
from lib.headscale.private import read_private, write_private
from lib.headscale.server import ServerPaths
from lib.headscale.transport import SSHBinding, TransportError

URL = "https://vpn.example.com"
SECRET = "hskey-auth-" + "p" * 12 + "-" + "s" * 64
TAGS = ["tag:service"]
IDENTITY = {"node_id": "7", "addresses": ["100.64.0.7"], "login_server": URL,
            "tags": TAGS, "online": True, "hostname": "worker"}
NODE = {"id": "7", "node_id": "7", "addresses": ["100.64.0.7"], "tags": TAGS,
        "online": True, "hostname": "worker", "user_id": None, "expiry": None}


class ControllerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = str(Path(temporary.name) / "workspace")
        self.record = registry.HeadscaleServer(str(uuid.uuid4()), "office", URL, "external")
        with patch.object(registry, "resource_lock", return_value=nullcontext()):
            registry.mutate_servers(self.workspace, lambda records: (records + [self.record], None))
        self.ssh = SSHBinding("control.example.com", "/private/id_ed25519", "/private/known_hosts")
        self.target = SSHBinding("worker.example.com", "/private/worker_key", "/private/known_hosts")
        self.lock = patch.object(management, "resource_lock", side_effect=lambda *args, **kwargs: nullcontext())
        self.lock.start()
        self.addCleanup(self.lock.stop)
        self.transport = patch.object(management, "exchange", side_effect=self.exchange).start()
        self.addCleanup(patch.stopall)
        self.calls = []
        self.failure = None
        self.hostname = "worker"
        management.bind_management("office", self.ssh, workspace=self.workspace)
        self.calls.clear()

    def exchange(self, ssh, service, request):
        action = request["action"]
        self.calls.append((service, action))
        if self.failure == (service, action):
            raise TransportError("Unconfirmed")
        if service == "client":
            if action == "inspect":
                return {"phase": "prepared", "identity": None, "hostname": self.hostname}
            self.assertEqual(request["key"], SECRET)
            return {"identity": dict(IDENTITY)}
        if action == "identity":
            return {"endpoint": URL, "version": "0.29.8"}
        if action == "issue":
            self.assertEqual(management.inspect_enrollment(workspace=self.workspace)["phase"], "issuing")
            return {"id": "9", "expiry": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                    "tags": TAGS, "reusable": False, "ephemeral": False}
        if action == "take":
            self.assertEqual(management.inspect_enrollment(workspace=self.workspace)["phase"], "delivering")
            return {"id": "9", "key": SECRET, "tags": TAGS, "endpoint": URL}
        if action == "complete":
            self.assertEqual(management.inspect_enrollment(workspace=self.workspace)["phase"], "verifying")
            return {"key_id": "9", "node": dict(NODE)}
        if action == "inspect":
            return {"keys": [{"id": "9"}], "nodes": [dict(NODE)], "reconciliation_required": True}
        if action == "reconcile":
            return {"reconciled": ["9"], "nodes": ["7"]}
        self.fail("Unexpected action")

    def test_reference_does_not_grant_management_and_rename_keeps_binding(self):
        with patch.object(registry, "resource_lock", return_value=nullcontext()):
            registry.mutate_servers(self.workspace, lambda records: ([replace(self.record, name="renamed")], None))
        self.assertEqual(management.resolve_management("renamed", workspace=self.workspace).server_id, self.record.id)
        with patch.object(registry, "resource_lock", return_value=nullcontext()):
            registry.mutate_servers(self.workspace, lambda records: ([replace(self.record, url="https://other.example.com")], None))
        with self.assertRaisesRegex(ValueError, "endpoint changed"):
            management.resolve_management(self.record.id, workspace=self.workspace)
        self.assertEqual(self.calls, [])

    def test_enrollment_orders_intent_delivery_observation_and_completion_without_saved_secret(self):
        result = management.enroll_machine("office", self.target, TAGS, workspace=self.workspace)
        self.assertEqual(result["node"]["node_id"], "7")
        self.assertEqual(self.calls, [("management", "identity"), ("client", "inspect"),
                                     ("management", "issue"), ("management", "take"),
                                     ("client", "enroll"), ("management", "complete")])
        self.assertEqual(management.inspect_enrollment(workspace=self.workspace)["phase"], "complete")
        for path in Path(self.workspace).iterdir():
            self.assertNotIn(SECRET.encode(), path.read_bytes())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(SECRET, json.dumps(result))

    def test_rebuilt_machine_removes_only_its_own_earlier_device(self):
        management.enroll_machine("office", self.target, TAGS, workspace=self.workspace)
        elsewhere = replace(self.target, host="other.example.com")
        left, deleted = {}, []

        def exchange(ssh, service, request):
            if request["action"] == "inspect" and service == "management":
                return {"keys": [], "nodes": [{**NODE, **left}]}
            if request["action"] == "admin":
                deleted.append(request["parameters"])
                return {"id": "7", "state": "deleted"}
            return self.exchange(ssh, service, request)

        self.transport.side_effect = exchange
        for target, hostname, node, removed in (
            (elsewhere, "worker", {}, False),
            (self.target, "another", {}, False),
            (self.target, "worker", {"hostname": "phone"}, False),
            (self.target, "worker", {"tags": [], "user_id": "1"}, False),
            (self.target, "Worker.example.com", {"online": True}, True),
            (self.target, "worker", {"online": False}, True),
        ):
            with self.subTest(host=target.host, hostname=hostname, node=node):
                self.hostname, left, _ = hostname, node, deleted.clear()
                records = Path(self.workspace, "headscale-machines.json")
                before = records.read_bytes()
                management.enroll_machine("office", target, TAGS, workspace=self.workspace)
                self.assertEqual([{"action": "node_delete", "parameters": {"id": "7"}}] if removed else [], deleted)
                records.write_bytes(before)

    def test_a_certificate_passes_between_the_two_machines(self):
        for issued, reason, installs in (("chain", None, True), (None, "disabled", True), (None, "The token expired", False)):
            with self.subTest(reason=reason):
                sent = []

                def exchange(ssh, service, request, **options):
                    self.assertEqual(self.target if service == "client" else self.ssh, ssh)
                    sent.append((request["action"], options))
                    if request["action"] == "certificate-request":
                        return {"node_id": "7", "name": "worker.mesh.example.com", "request": "request"}
                    if request["action"] == "certificate":
                        self.assertEqual({"node_id": "7", "request": "request"}, request["parameters"])
                        return {"name": "worker.mesh.example.com", "chain": issued, "reason": reason}
                    self.assertEqual(("worker.mesh.example.com", issued), (request["name"], request["chain"]))
                    return {"changed": True}

                self.transport.side_effect = exchange
                self.assertEqual({"name": "worker.mesh.example.com", "reason": reason},
                                 management.certify_machine("office", self.target, TAGS, workspace=self.workspace))
                self.assertEqual([("certificate-request", {}), ("certificate", {"timeout": 300})]
                                 + [("certificate-install", {})] * installs, sent)

    def test_retired_machine_takes_its_device_along(self):
        management.enroll_machine("office", self.target, TAGS, workspace=self.workspace)
        self.assertFalse(management.has_enrolled_device("other.example.com", workspace=self.workspace))
        self.assertTrue(management.has_enrolled_device(self.target.host, workspace=self.workspace))
        self.calls.clear()
        management.retire_machine("other.example.com", workspace=self.workspace)
        self.assertEqual([], self.calls)
        self.failure = ("management", "admin")
        with self.assertRaises(TransportError):
            management.retire_machine(self.target.host, workspace=self.workspace)
        self.assertTrue(management.has_enrolled_device(self.target.host, workspace=self.workspace))
        self.failure = None
        self.transport.side_effect = lambda ssh, service, request: (
            self.calls.append(request["parameters"]) or {"deleted": "7"} if request["action"] == "admin"
            else self.exchange(ssh, service, request))
        self.calls.clear()
        management.retire_machine(self.target.host, workspace=self.workspace)
        self.assertEqual([("management", "inspect"), {"action": "node_delete", "parameters": {"id": "7"}}], self.calls)
        self.assertFalse(management.has_enrolled_device(self.target.host, workspace=self.workspace))

    def test_already_enrolled_machine_is_recorded_for_later_address_reuse(self):
        self.transport.side_effect = lambda ssh, service, request: (
            {"phase": "enrolled", "identity": dict(IDENTITY)} if service == "client"
            else self.exchange(ssh, service, request))
        self.assertTrue(management.enroll_machine("office", self.target, TAGS, workspace=self.workspace)["already_enrolled"])
        self.assertEqual({"7": {"host": self.target.host, "hostname": "worker"}},
                         management._machines(self.workspace)[self.record.id])

    def test_each_lost_ack_retains_guard_and_never_reissues(self):
        for failure, phase in [(("management", "issue"), "issuing"), (("management", "take"), "delivering"),
                               (("client", "enroll"), "delivering"), (("management", "complete"), "verifying")]:
            with self.subTest(failure=failure):
                Path(self.workspace, "headscale-enrollment.json").unlink(missing_ok=True)
                self.failure = failure
                with self.assertRaises(TransportError):
                    management.enroll_machine("office", self.target, TAGS, workspace=self.workspace)
                self.assertEqual(management.inspect_enrollment(workspace=self.workspace)["phase"], phase)
                self.calls.clear()
                with self.assertRaisesRegex(ValueError, "previous enrollment"):
                    management.enroll_machine("office", self.target, TAGS, workspace=self.workspace)
                with self.assertRaisesRegex(ValueError, "retained enrollment"):
                    management.remove_management("office", workspace=self.workspace)
                self.assertEqual(self.calls, [])

    def test_dry_runs_do_not_lock_connect_or_create_state(self):
        self.lock.stop()
        with patch.object(management, "resource_lock") as lock:
            management.bind_management("office", self.ssh, workspace=self.workspace, dry_run=True)
            management.enroll_machine("office", self.target, TAGS, workspace=self.workspace, dry_run=True)
            management.remove_management("office", workspace=self.workspace, dry_run=True)
            lock.assert_not_called()
        self.assertEqual(self.calls, [])
        self.assertIsNone(management.inspect_enrollment(workspace=self.workspace))

    def test_wrong_server_and_unprepared_target_fail_before_issuance(self):
        for reply in ({"endpoint": "https://other.example.com", "version": "0.29.8"},
                      {"endpoint": URL, "version": "0.29.99"}, {"endpoint": URL, "version": []}):
            self.transport.side_effect = None
            self.transport.return_value = reply
            with self.assertRaisesRegex(ValueError, "identity differs"):
                management.enroll_machine("office", self.target, TAGS, workspace=self.workspace)
            self.assertIsNone(management.inspect_enrollment(workspace=self.workspace))
        self.transport.side_effect = [{"endpoint": URL, "version": "0.29.7"}, {"phase": "joining", "identity": None, "hostname": "worker"}]
        with self.assertRaisesRegex(ValueError, "not prepared"):
            management.enroll_machine("office", self.target, TAGS, workspace=self.workspace)

    def test_explicit_reconciliation_does_not_replay_enrollment(self):
        self.failure = ("client", "enroll")
        with self.assertRaises(TransportError):
            management.enroll_machine("office", self.target, TAGS, workspace=self.workspace)
        self.failure = None
        self.calls.clear()
        management.reconcile_enrollment("office", ["9"], ["7"], workspace=self.workspace)
        self.assertEqual(self.calls, [("management", "inspect"), ("management", "reconcile")])
        self.assertEqual(management.inspect_enrollment(workspace=self.workspace)["phase"], "reconciled")

    def test_cli_suppresses_even_unexpected_secret_exception(self):
        parser = argparse.ArgumentParser()
        add_headscale_management_parser(parser.add_subparsers())
        args = parser.parse_args(["headscale-manage", "inspect", "office", "--remote", "--workspace", self.workspace])
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(management, "inspect_management", side_effect=RuntimeError(SECRET)), redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(run_headscale_management_command(args), 1)
        self.assertNotIn(SECRET, stdout.getvalue() + stderr.getvalue())


class PeopleAndAccessTests(unittest.TestCase):
    AUTH_ID = "hskey-authreq-" + "a" * 24

    def setUp(self):
        self.ssh = SSHBinding("control.example.com", "/private/id_ed25519", "/private/known_hosts")
        self.requests = []
        self.enterContext(patch.object(management, "resolve_management", side_effect=self.resolve))
        self.enterContext(patch.object(management, "exchange", side_effect=self.exchange))

    def resolve(self, reference, *, workspace=None):
        if reference != "office":
            raise ValueError("Explicit SSH management binding is missing")
        return management.ManagementBinding(str(uuid.UUID(int=1)), URL, self.ssh)

    def exchange(self, *request):
        self.requests.append(request)
        return {"observed": True}

    def command(self, *arguments, stdin=""):
        parser = argparse.ArgumentParser()
        add_headscale_management_parser(parser.add_subparsers())
        args = parser.parse_args(["headscale-manage", *arguments])
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors), patch("sys.stdin", io.StringIO(stdin)):
            code = run_headscale_management_command(args)
        return code, output.getvalue(), errors.getvalue()

    def test_people_and_devices_use_the_saved_binding(self):
        for arguments, action, parameters in (
            (("users-create", "office", "--name", "alice"), "users_create", {"name": "alice"}),
            (("users-list", "office"), "users_list", {}),
            (("nodes-list", "office"), "nodes_list", {}),
            (("expire", "office", "--id", "7"), "node_expire", {"id": "7"}),
            (("revoke", "office", "--id", "7"), "node_delete", {"id": "7"}),
        ):
            with self.subTest(arguments=arguments):
                self.requests.clear()
                self.assertEqual((0, '{"observed": true}\n', ""), self.command(*arguments))
                self.assertEqual([(self.ssh, "management", {"endpoint": URL, "action": "admin", "parameters": {
                    "action": action, "parameters": parameters}})], self.requests)

    def test_approval_keeps_the_auth_id_on_private_input(self):
        code, output, errors = self.command("approve", "office", "--user", "alice", "--auth-id-stdin",
                                            "--dry-run", stdin=self.AUTH_ID + "\n")
        self.assertEqual((0, "", []), (code, errors, self.requests))
        self.assertNotIn(self.AUTH_ID, output)
        code, output, errors = self.command("approve", "office", "--user", "alice", "--auth-id-stdin",
                                            stdin=self.AUTH_ID + "\n")
        self.assertEqual((0, ""), (code, errors))
        self.assertEqual({"user": "alice", "auth_id": self.AUTH_ID},
                         self.requests[0][2]["parameters"]["parameters"])
        self.assertNotIn(self.AUTH_ID, output)

    def test_invalid_or_unbound_requests_never_connect(self):
        for arguments in (("users-create", "office", "--name", "alice;id"), ("revoke", "office", "--id", "x"),
                          ("nodes-list", "missing")):
            with self.subTest(arguments=arguments):
                self.assertEqual(1, self.command(*arguments)[0])
        with patch("lib.headscale.admin_cli._auth_id", side_effect=AssertionError("prompted without authority")):
            self.assertEqual(1, self.command("approve", "missing", "--user", "alice")[0])
        self.assertEqual([], self.requests)

    def test_access_is_shown_or_switched(self):
        for arguments, mode in ((("access", "office"), None), (("access", "office", "--mode", "personal"), "personal")):
            with self.subTest(mode=mode):
                self.requests.clear()
                self.assertEqual(0, self.command(*arguments)[0])
                self.assertEqual({"endpoint": URL, "action": "access", "parameters": {"mode": mode}},
                                 self.requests[0][2])
                self.requests.clear()
                self.assertEqual(0, self.command(*arguments, "--dry-run")[0])
                self.assertEqual([], self.requests)

    def test_kept_custom_policy_is_explained(self):
        with patch.object(management, "exchange", return_value={"mode": "custom", "changed": False}):
            code, output, errors = self.command("access", "office", "--mode", "personal")
        self.assertEqual((1, ""), (code, output))
        self.assertIn("Custom access policy kept", errors)

    def test_target_dispatches_only_fixed_admin_and_access_requests(self):
        adapter = SimpleNamespace(verify=lambda: None, endpoint=URL)
        def execute(action, parameters):
            return server.execute_request(json.dumps(
                {"endpoint": URL, "action": action, "parameters": parameters}).encode())
        with patch.object(server.os, "geteuid", return_value=0), \
                patch.object(server.admin, "NativeAdmin", return_value=adapter), \
                patch.object(server.admin, "execute_admin_action", return_value={"nodes": []}) as native, \
                patch("lib.headscale.access.inspect_access", return_value={"mode": "shared"}), \
                patch("lib.headscale.access.set_access", return_value={"mode": "personal", "changed": True}) as change:
            self.assertEqual({"ok": True, "result": {"nodes": []}},
                             execute("admin", {"action": "nodes_list", "parameters": {}}))
            native.assert_called_once_with("nodes_list", {}, expected_endpoint=URL)
            self.assertEqual({"mode": "shared"}, execute("access", {"mode": None})["result"])
            change.assert_not_called()
            self.assertEqual("personal", execute("access", {"mode": "personal"})["result"]["mode"])
            change.assert_called_once_with(adapter, "personal")
            with patch("lib.headscale.status.server_status", return_value={"version": "0.29.9"}) as summary:
                self.assertEqual({"version": "0.29.9"}, execute("status", {})["result"])
                summary.assert_called_once_with(adapter)
            with patch.object(server, "certify", return_value={"chain": "chain"}) as certify:
                self.assertEqual({"chain": "chain"}, execute("certificate", {"node_id": "7", "request": "text"})["result"])
                certify.assert_called_once_with(adapter, "7", "text")
                self.assertFalse(execute("certificate", {"node_id": "7"})["ok"])
            for parameters in ({}, {"action": "nodes_list"}, {"mode": None, "extra": 1}):
                self.assertFalse(execute("admin", parameters)["ok"])


class PrivateStateTests(unittest.TestCase):
    def test_target_certifies_only_its_enrolled_name(self):
        name = "worker.mesh.example.com"
        observed = {"phase": "enrolled", "identity": dict(IDENTITY), "hostname": "worker"}

        def execute(action, **fields):
            return target.execute_request(json.dumps({"action": action, "url": URL, "tags": TAGS, **fields}).encode())

        with patch.object(target.os, "geteuid", return_value=0), \
                patch.object(target.client, "client_lock", side_effect=nullcontext), \
                patch.object(target, "inspect_client", return_value=observed) as inspect, \
                patch.object(target.client, "magic_dns_name", return_value=name) as current, \
                patch.multiple(target.machine_certificate, prepare=Mock(return_value="request"),
                               install=Mock(return_value=True), withdraw=Mock()):
            self.assertEqual({"node_id": "7", "name": name, "request": "request"}, execute("certificate-request")["result"])
            self.assertEqual({"changed": True}, execute("certificate-install", name=name, chain="chain")["result"])
            target.machine_certificate.install.assert_called_once_with(name, "chain")
            target.machine_certificate.withdraw.assert_not_called()
            self.assertTrue(execute("certificate-install", name=name, chain=None)["ok"])
            target.machine_certificate.withdraw.assert_called_once_with(name)
            self.assertTrue(all(call.kwargs == {"enrolled_only": True} for call in inspect.call_args_list))
            for action, fields in (("certificate-install", {"name": "other.mesh.example.com", "chain": "chain"}),
                                   ("certificate-install", {"name": name}), ("certificate-request", {"name": name})):
                with self.subTest(action=action, fields=fields):
                    self.assertFalse(execute(action, **fields)["ok"])
            current.return_value = None
            self.assertFalse(execute("certificate-request")["ok"])
            self.assertEqual(1, target.machine_certificate.install.call_count)

    def test_target_refuses_retained_logout_intent_before_inspection_or_delivery(self):
        with patch.object(target.client, "client_lock", side_effect=nullcontext), \
                patch.object(target.client, "reject_control_host"), \
                patch.object(target.client, "owned", return_value={"phase": "leaving", "node_id": "7"}), \
                patch.object(target, "_privacy") as privacy, \
                patch.object(target.client, "snapshot") as snapshot, \
                patch.object(target.client, "enroll_client") as enroll:
            for action in ("inspect", "observe", "enroll"):
                request = {"action": action, "url": URL, "tags": TAGS}
                if action == "enroll":
                    request["key"] = SECRET
                with self.subTest(action=action), patch.object(target.os, "geteuid", return_value=0):
                    self.assertFalse(target.execute_request(json.dumps(request).encode())["ok"])
            privacy.assert_not_called()
            snapshot.assert_not_called()
            enroll.assert_not_called()

    def test_corrupt_unsafe_linked_and_unknown_state_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            write_private(str(path), {"schema": 1})
            os.chmod(path, 0o644)
            with self.assertRaisesRegex(ValueError, "Unsafe"):
                read_private(str(path))
            os.chmod(path, 0o600)
            os.link(path, Path(directory) / "linked")
            with self.assertRaisesRegex(ValueError, "Unsafe"):
                read_private(str(path))
            (Path(directory) / "linked").unlink()
            path.write_text('{"secret":"retained","secret":"duplicate"}')
            with self.assertRaises(ValueError):
                read_private(str(path))
            self.assertIn("retained", path.read_text())
            path.unlink()
            path.symlink_to("missing")
            with self.assertRaises((OSError, ValueError)):
                read_private(str(path))


class NativeDeliveryTests(unittest.TestCase):
    def setUp(self):
        try:
            from lib.headscale.admin_schema import messages
            self.types = messages()
        except ImportError:
            self.skipTest("Distribution protobuf required")
        self.adapter = SimpleNamespace(paths=ServerPaths(), endpoint=URL, rpc=Mock())
        self.intent = {"schema": 1, "endpoint": URL, "tags": TAGS, "expiry": 2**32,
                       "before": [], "id": "9", "delivery": "a" * 32}

    def test_claim_precedes_return_and_replay_is_rejected(self):
        key = self.types["PreAuthKey"](id=9, key="hskey-auth-" + "p" * 12 + "-***",
                                        acl_tags=TAGS, expiration={"seconds": self.intent["expiry"]})
        self.adapter.rpc.return_value = self.types["ListPreAuthKeysResponse"](pre_auth_keys=[key])
        events = []
        with patch.object(server, "resource_lock", return_value=nullcontext()), patch.object(server, "_intent", return_value=self.intent), \
                patch.object(server, "read_private", return_value=None), patch.object(Path, "lstat", return_value=SimpleNamespace(st_uid=0, st_mode=0o600)), \
                patch.object(server.admin, "regular_bytes", return_value=SECRET.encode()), \
                patch.object(server, "write_private", side_effect=lambda *args: events.append("claim")), \
                patch.object(server, "remove_file_durable", side_effect=lambda *args: events.append("remove")):
            result = server.take_key(self.adapter, "9")
            self.assertEqual(events, ["claim", "remove"])
            self.assertEqual(result["key"], SECRET)
            with patch.object(server, "read_private", return_value={"schema": 1}):
                with self.assertRaisesRegex(ValueError, "already claimed"):
                    server.take_key(self.adapter, "9")

    def test_wrong_native_prefix_or_malformed_secret_retains_delivery_without_claim(self):
        for public, private in (("hskey-auth-" + "q" * 12 + "-***", SECRET),
                                ("hskey-auth-" + "p" * 12 + "-***", SECRET[:-1]),
                                (SECRET, SECRET)):
            with self.subTest(public=public[:11], private_length=len(private)):
                key = self.types["PreAuthKey"](id=9, key=public, acl_tags=TAGS,
                                                expiration={"seconds": self.intent["expiry"]})
                self.adapter.rpc.return_value = self.types["ListPreAuthKeysResponse"](pre_auth_keys=[key])
                with patch.object(server, "resource_lock", return_value=nullcontext()), \
                        patch.object(server, "_intent", return_value=self.intent), \
                        patch.object(server, "read_private", return_value=None), \
                        patch.object(Path, "lstat", return_value=SimpleNamespace(st_uid=0, st_mode=0o600)), \
                        patch.object(server.admin, "regular_bytes", return_value=private.encode()), \
                        patch.object(server, "write_private") as claim, \
                        patch.object(server, "remove_file_durable") as remove:
                    with self.assertRaisesRegex(ValueError, "differs from native"):
                        server.take_key(self.adapter, "9")
                    claim.assert_not_called()
                    remove.assert_not_called()

    def test_completion_requires_native_key_to_node_link(self):
        key = self.types["PreAuthKey"](id=9, used=True, acl_tags=TAGS, expiration={"seconds": 1})
        for linked in (False, True):
            node = self.types["Node"](id=7, name="worker", ip_addresses=["100.64.0.7"], tags=TAGS, online=True,
                                      pre_auth_key={"id": 9 if linked else 10})
            def rpc(method, **kwargs):
                if method == "ListNodes":
                    return self.types["ListNodesResponse"](nodes=[node])
                return self.types["ListPreAuthKeysResponse"](pre_auth_keys=[key])
            self.adapter.rpc.side_effect = rpc
            with patch.object(server, "resource_lock", return_value=nullcontext()), patch.object(server, "_intent", return_value=self.intent), \
                    patch.object(server, "read_private", return_value={"schema": 1, "id": "9", "delivery": self.intent["delivery"]}), \
                    patch.object(server, "remove_file_durable") as remove:
                if linked:
                    self.assertEqual(server.complete_delivery(self.adapter, "9", "7", TAGS)["key_id"], "9")
                else:
                    with self.assertRaisesRegex(ValueError, "association unconfirmed"):
                        server.complete_delivery(self.adapter, "9", "7", TAGS)
                    remove.assert_not_called()

    def test_private_helpers_reject_unknown_schema_and_hide_failures(self):
        payloads = [b'x' * 16385, b'{"action":"shell","url":"https://vpn.example.com","tags":["tag:service"]}',
                    json.dumps({"endpoint": URL, "action": "take", "parameters": {"id": SECRET}}).encode()]
        with patch.object(server.os, "geteuid", return_value=0), patch.object(server.admin, "NativeAdmin", side_effect=RuntimeError(SECRET)):
            for payload in payloads:
                self.assertNotIn(SECRET, json.dumps(server.execute_request(payload)))
                self.assertFalse(target.execute_request(payload)["ok"])


if __name__ == "__main__":
    unittest.main()
