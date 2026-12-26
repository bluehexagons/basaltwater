"""Portal routing and durable review never carry native registration secrets."""

from __future__ import annotations

import contextlib
import copy
import http.client
import io
import json
import os
import socket
import stat
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from common.service_tools.privilege_approval import render_request
from common.service_tools.privilege_broker import Broker, BrokerRequestRejected
from common.service_tools.web_panel_features import PanelFeatures, discover_features
from common.service_tools.web_panel_service import WebPanelHandler, WebPanelState, _ThreadingUnixHTTPServer
from common.service_tools.web_panel_templates import panel_navigation
from lib.headscale import portal as boundary
from lib.privilege_client import PrivilegeRequestRejected
from tests.test_agent_privilege_broker import policy

SERVER = {"endpoint": "https://vpn.example.com", "base_domain": "mesh.example.com", "version": "0.29.9", "newest": "0.29.9",
          "access": "personal", "checked": None, "problems": [], "backup": None, "certificates": None, "alerts": False}
INVENTORY = {"users": [{"id": "12", "name": "alice"}], "nodes": [], "server": SERVER}
SECRET = "hskey-authreq-verified_auth_id_1234567"
CODE = SECRET[-6:]
NATIVE_ADAPTER = boundary.native
REQUIRE_INSTALLED = boundary.require_installed
REVIEW = boundary.review
PENDING_DEVICE = boundary.pending_device
ENDPOINT = "https://vpn.example.com"


class HeadscaleBrokerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = os.path.join(self.temp.name, "broker.db")
        self.gate = patch.object(boundary, "require_installed")
        self.gate.start()
        self.addCleanup(self.gate.stop)
        self.review = self.enterContext(patch.object(boundary, "review", return_value=(ENDPOINT, "Exact effect at vpn.example.com")))
        self.pending = self.enterContext(patch.object(boundary, "pending_device", return_value=SECRET))
        self.inventory = patch.object(boundary, "snapshot", return_value=copy.deepcopy(INVENTORY))
        self.inventory.start()
        self.addCleanup(self.inventory.stop)
        self.native = patch.object(boundary, "native", return_value={}).start()
        self.addCleanup(patch.stopall)
        self.broker = Broker(self.path, policy)
        self.registration_count = 0
        self.addCleanup(lambda: self.broker.db.close())

    def register(self, **changes):
        self.pending.return_value = SECRET if not self.registration_count else SECRET[:-6] + f"{self.registration_count:06d}"
        self.registration_count += 1
        return self.broker.dispatch({"action": "headscale-register", "user": "12", "code": CODE, **changes}, 1000)

    def approve(self, request):
        return self.broker.decide(request["id"], request["digest"], True, "reviewer")

    def test_separate_review_then_exact_native_dispatch_once_without_secret_persistence(self):
        request = self.register()
        self.assertEqual(request["plan"]["mode"], "approve")
        self.assertFalse(self.broker.execute_next())
        self.assertNotIn(SECRET, json.dumps(request))
        self.assertNotIn(SECRET, render_request(request, "csrf"))
        self.assertEqual(request["plan"]["argv"], [])
        self.assertEqual({"action", "user", "token", "code"}, set(request["plan"]["parameters"]))
        self.assertEqual(CODE, request["plan"]["parameters"]["code"])
        self.approve(request)
        self.assertTrue(self.broker.execute_next())
        self.assertFalse(self.broker.execute_next())
        self.native.assert_called_once_with("register", {"user": "12", "auth_id": SECRET},
                                            expected_endpoint=ENDPOINT)
        self.assertEqual(self.broker.registrations.entries, {})
        self.broker.db.execute("PRAGMA wal_checkpoint(FULL)")
        for filename in os.listdir(self.temp.name):
            with open(os.path.join(self.temp.name, filename), "rb") as source:
                self.assertNotIn(SECRET.encode(), source.read())

    def test_unauthorized_forged_and_wrong_user_rejected(self):
        for message in ({"action": "headscale-inspect"}, {"action": "headscale-register", "user": "12", "code": CODE}):
            with self.assertRaises(PermissionError):
                self.broker.dispatch(message, 1001)
        self.review.side_effect = ValueError("Managed Headscale endpoint or subject unavailable")
        with self.assertRaises(ValueError):
            self.register(user="99")
        self.assertEqual(self.broker.registrations.entries, {})
        self.review.side_effect = None
        with self.assertRaises(ValueError):
            self.broker.request(1000, "headscale.admin", {"action": "register", "user": "12", "auth_id": SECRET}, SECRET)
        request = self.register()
        with self.assertRaises(ValueError):
            self.broker.request(1000, "headscale.admin", request["plan"]["parameters"], "")
        self.registration_count = 0
        with self.assertRaisesRegex(BrokerRequestRejected, "submitted once"):
            self.register()
        with self.assertRaises(ValueError):
            self.register(auth_id=SECRET)
        with self.assertRaises(PermissionError):
            self.broker.dispatch({"action": "decide", "id": request["id"], "digest": request["digest"], "approve": True, "actor": "forged"}, 1000)

    def test_denial_expiry_cancellation_and_restart_drop_secrets(self):
        for outcome in ("deny", "expire", "cancel", "restart"):
            with self.subTest(outcome=outcome):
                request = self.register()
                if outcome == "deny":
                    self.broker.decide(request["id"], request["digest"], False, "reviewer")
                elif outcome == "expire":
                    with patch("common.service_tools.privilege_broker.time.time", return_value=request["expires"] + 1):
                        self.broker.status(request["id"])
                elif outcome == "cancel":
                    self.broker.cancel(request["id"], 1000)
                else:
                    self.broker.db.close()
                    self.broker = Broker(self.path, policy)
                self.assertFalse(self.broker.execute_next())
                self.assertEqual(self.broker.registrations.entries, {})
        self.native.assert_not_called()

    def test_lost_ack_and_exception_never_retry_or_log_secret(self):
        request = self.register()  # Simulate losing its transport acknowledgement.
        self.assertFalse(self.broker.execute_next())
        self.approve(request)
        self.native.side_effect = RuntimeError(SECRET)
        output = io.StringIO()
        with redirect_stderr(output):
            self.broker.execute_next()
        self.assertEqual(self.broker.status(request["id"])["state"], "uncertain")
        self.assertFalse(self.broker.execute_next())
        self.assertNotIn(SECRET, output.getvalue())
        self.assertNotIn(SECRET, json.dumps(self.broker.status(request["id"])))

    def test_transient_ttl_and_exact_review_binding(self):
        for tamper in ("ttl", "user", "digest"):
            request = self.register()
            self.approve(request)
            if tamper == "ttl":
                with patch.object(boundary.time, "monotonic", return_value=float("inf")):
                    self.broker.execute_next()
            else:
                entry = self.broker.registrations.entries[request["plan"]["parameters"]["token"]]
                changed = list(entry)
                changed[1 if tamper == "user" else 4] = "wrong"
                self.broker.registrations.entries[request["plan"]["parameters"]["token"]] = tuple(changed)
                self.broker.execute_next()
        self.native.assert_not_called()

    def test_delete_person_with_nodes_blocked_at_execution(self):
        request = self.broker.request(1000, "headscale.admin", {"action": "users_delete", "id": "12"}, "")
        self.approve(request)
        with patch.object(boundary, "snapshot", return_value={"nodes": [{"user_id": "12"}]}):
            self.broker.execute_next()
        self.native.assert_not_called()

    def test_endpoint_change_invalidates_approval_and_discards_registration(self):
        for action in ("node_delete", "register"):
            with self.subTest(action=action):
                self.review.return_value = (ENDPOINT, f"Effect at {ENDPOINT}")
                request = (self.register() if action == "register" else
                           self.broker.request(1000, "headscale.admin", {"action": action, "id": "7"}, ""))
                self.assertEqual(request["plan"]["headscale_endpoint"], ENDPOINT)
                self.assertIn(ENDPOINT, render_request(request, "csrf"))
                self.approve(request)
                self.review.return_value = ("https://replacement.example.com", f"Effect at {ENDPOINT}")
                self.assertTrue(self.broker.execute_next())
                self.assertEqual(self.broker.status(request["id"])["state"], "invalidated")
                self.assertEqual(self.broker.registrations.entries, {})
        self.native.assert_not_called()

    def test_unavailable_endpoint_invalidates_approval_before_native_dispatch(self):
        request = self.register()
        self.approve(request)
        self.review.side_effect = ValueError("Managed Headscale endpoint unavailable")
        self.assertTrue(self.broker.execute_next())
        self.assertEqual(self.broker.status(request["id"])["state"], "invalidated")
        self.assertEqual(self.broker.registrations.entries, {})
        self.native.assert_not_called()

    def test_review_names_the_subject_and_bounds_errors(self):
        admin = Mock(endpoint=ENDPOINT)
        admin.users.return_value = [{"id": "12", "name": "alice"}]
        admin.nodes.return_value = [{"id": "7", "hostname": "laptop"}]
        with patch.object(boundary, "verified_admin", return_value=admin) as verified, \
                patch("lib.headscale.access.inspect_access", return_value={"mode": "personal"}):
            for parameters, expected in (
                    ({"action": "users_create", "name": "bob"}, "Create the person bob on vpn.example.com"),
                    ({"action": "users_delete", "id": "12"}, "Delete the person alice (ID 12)"),
                    ({"action": "register", "user": "12", "code": CODE, "token": "0" * 32}, f"code {CODE} to vpn.example.com for alice. Personal"),
                    ({"action": "node_expire", "id": "7"}, "Sign out laptop (ID 7)"),
                    ({"action": "node_delete", "id": "7"}, "Remove laptop (ID 7) from vpn.example.com")):
                with self.subTest(action=parameters["action"]):
                    endpoint, effect = REVIEW(parameters)
                    self.assertEqual(ENDPOINT, endpoint)
                    self.assertIn(expected, effect)
            with self.assertRaises(ValueError):
                REVIEW({"action": "node_delete", "id": "8"})
            verified.side_effect = RuntimeError(SECRET)
            with self.assertRaises(ValueError) as raised:
                REVIEW({"action": "node_delete", "id": "7"})
            self.assertNotIn(SECRET, str(raised.exception))

    def test_a_code_without_one_waiting_device_tells_what_to_try(self):
        for found, message in ((( None, "missing"), "Reload the sign-in page"), ((None, "ambiguous"), "more characters"),
                               (RuntimeError(SECRET), "Paste the whole command")):
            with self.subTest(message=message), patch("lib.headscale.pending.match_pending", side_effect=[found]), \
                    self.assertRaisesRegex(ValueError, message) as raised:
                PENDING_DEVICE(CODE)
            self.assertNotIn(SECRET, str(raised.exception))
        self.pending.side_effect = ValueError("No device is waiting with this code")
        with self.assertRaisesRegex(BrokerRequestRejected, "No device is waiting"):
            self.register()

    def test_fixed_mutations_require_review_and_dispatch_only_valid_fields(self):
        for parameters in ({"action": "users_create", "name": "alice"},
                           {"action": "node_expire", "id": "7"}, {"action": "node_delete", "id": "7"}):
            request = self.broker.request(1000, "headscale.admin", parameters, SECRET)
            self.assertFalse(self.broker.execute_next())
            self.assertNotIn(SECRET, json.dumps(request))
            self.approve(request)
            self.broker.execute_next()
            self.native.assert_called_with(parameters["action"], {key: value for key, value in parameters.items() if key != "action"},
                                           expected_endpoint=ENDPOINT)
        with patch.object(boundary, "require_installed", side_effect=PermissionError("Unavailable")):
            with self.assertRaises(PermissionError):
                self.broker.request(1000, "headscale.admin", {"action": "node_delete", "id": "7"}, "")

    def test_native_adapter_suppresses_secret_exception_and_uses_lazy_contract(self):
        with patch.dict("sys.modules", {"lib.headscale.admin": SimpleNamespace(execute_admin_action=Mock(side_effect=RuntimeError(SECRET)))}):
            with self.assertRaises(RuntimeError) as raised:
                NATIVE_ADAPTER("register", {"user": "12", "auth_id": SECRET})
            self.assertNotIn(SECRET, str(raised.exception))
            self.assertTrue(raised.exception.__suppress_context__)
        execute = Mock(return_value={})
        with patch.dict("sys.modules", {"lib.headscale.admin": SimpleNamespace(execute_admin_action=execute)}):
            NATIVE_ADAPTER("node_delete", {"id": "7"}, expected_endpoint=ENDPOINT)
        execute.assert_called_once_with("node_delete", {"id": "7"}, expected_endpoint=ENDPOINT)

    def test_inventory_is_allowlisted_and_survives_a_missing_report(self):
        self.inventory.stop()
        admin = Mock(config={"dns": {"base_domain": "mesh.example.com"}})
        admin.users.return_value = [{"id": "12", "name": "alice", "url": SECRET}]
        admin.nodes.return_value = []
        with patch.object(boundary, "verified_admin", return_value=admin), \
                patch("lib.headscale.status.server_status", side_effect=[{"version": "0.29.9"}, RuntimeError(SECRET)]):
            found = boundary.snapshot()
            self.assertNotIn(SECRET, json.dumps(found))
            self.assertEqual({"version": "0.29.9", "base_domain": "mesh.example.com"}, found["server"])
            self.assertIsNone(boundary.snapshot()["server"])
            admin.users.side_effect = RuntimeError(SECRET)
            with self.assertRaisesRegex(RuntimeError, "^Headscale inventory unavailable$"):
                boundary.snapshot()

    def test_root_gate_requires_exported_selection_and_native_socket(self):
        with patch("lib.privilege_policy.protected_path"), patch.object(boundary, "read_json_file") as manifest, \
                patch.object(boundary, "managed_installed", return_value=True), \
                patch.object(boundary.os.path, "islink", return_value=False), \
                patch.object(boundary.os, "stat", return_value=SimpleNamespace(st_mode=stat.S_IFSOCK)):
            manifest.return_value = {"features": {"managed_headscale": True}}
            REQUIRE_INSTALLED()
            for value in ({"features": {}}, {"system_type": "server_proxmox", "features": {"managed_headscale": True}}):
                manifest.return_value = value
                with self.assertRaises(PermissionError):
                    REQUIRE_INSTALLED()
            manifest.return_value = {"features": {"managed_headscale": True}}
            with patch.object(boundary.os, "stat", return_value=SimpleNamespace(st_mode=stat.S_IFREG)):
                with self.assertRaises(PermissionError):
                    REQUIRE_INSTALLED()


class HeadscaleRouteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.enabled = self.approvals = True
        self.state = SimpleNamespace(manifest={"username": "admin", "system_type": "server_lite"}, csrf_token="csrf",
                                     credential_transport_available=lambda: True,
                                     features=lambda: PanelFeatures(headscale=self.enabled, approvals=self.approvals))
        self.state.navigation = lambda current: panel_navigation(current=current, available=self.state.features().pages)
        handler = type("HeadscaleHandler", (WebPanelHandler,), {"state": self.state})
        self.server = _ThreadingUnixHTTPServer(os.path.join(self.temp.name, "http.sock"), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close)
        self.peer = patch("common.service_tools.web_panel_service.pwd.getpwnam", return_value=SimpleNamespace(pw_uid=os.getuid()))
        self.peer.start()
        self.addCleanup(self.peer.stop)
        self.exchange = patch("common.service_tools.web_panel_headscale.exchange", return_value=INVENTORY).start()
        self.addCleanup(patch.stopall)

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def request(self, method="GET", body=None, authenticated=True):
        connection = http.client.HTTPConnection("localhost")
        connection.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.sock.connect(self.server.server_address)
        headers = {"X-Forwarded-Proto": "https", "Content-Type": "application/x-www-form-urlencoded"}
        if authenticated:
            headers["X-Basaltwater-User"] = "admin"
        # The panel may refuse a form from its headers and close before the body is sent.
        with contextlib.suppress(BrokenPipeError):
            connection.request(method, "/headscale" if method == "GET" else "/actions/headscale", body, headers)
        response = connection.getresponse()
        status, cache, content = response.status, response.getheader("Cache-Control"), response.read().decode()
        self.location = response.getheader("Location")
        connection.close()
        self.assertEqual(cache, "no-store")
        return status, content

    def test_routes_auth_csrf_duplicate_fields_and_off_gate(self):
        self.assertEqual(self.request(authenticated=False)[0], 403)
        with patch("common.service_tools.web_panel_service.pwd.getpwnam", return_value=SimpleNamespace(pw_uid=os.getuid() + 1)):
            self.assertEqual(self.request()[0], 403)
        self.assertEqual(self.request()[0], 200)
        self.exchange.side_effect = lambda message, **_options: {"id": "a" * 32} if message["action"] == "request" else INVENTORY
        for body, status in (("action=users_create&name=alice", 403),
                             ("csrf=csrf&action=users_create&name=alice&name=bob", 400),
                             ("csrf=csrf&action=users_create&name=alice", 303),
                             ("csrf=csrf&action=command.run&argv=sh", 409)):
            self.assertEqual(self.request("POST", body)[0], status)
        self.enabled = False
        self.assertEqual(self.request()[0], 404)
        self.assertEqual(self.request("POST", "csrf=csrf")[0], 404)
        self.assertNotIn("headscale", self.state.features().pages)

    def test_native_html_is_escaped_and_secret_form_never_echoed(self):
        self.exchange.return_value = {**INVENTORY, "users": [{"id": "12", "name": "<script>"}]}
        status, content = self.request()
        self.assertEqual(status, 200)
        self.assertIn("&lt;script&gt;", content)
        self.assertNotIn("<script>", content)
        form = urlencode({"csrf": "csrf", "action": "register", "user": "12", "code": SECRET})
        for error, message in ((RuntimeError(SECRET), "was not confirmed"), (PrivilegeRequestRejected("No device is waiting"), "No device is waiting")):
            self.exchange.side_effect = [error, INVENTORY]
            status, content = self.request("POST", form)
            self.assertEqual(status, 409)
            self.assertIn(message, content)
            self.assertNotIn(SECRET, content)

    def test_an_accepted_form_opens_its_own_review(self):
        body = "csrf=csrf&action=register&user=12&code=" + CODE
        self.exchange.return_value = {"id": "a" * 32}
        for approvals, location in ((True, "/requests/" + "a" * 32), (False, "/admin?view=requests")):
            with self.subTest(approvals=approvals):
                self.approvals = approvals
                self.assertEqual(303, self.request("POST", body)[0])
                self.assertEqual(location, self.location)
        self.assertEqual({"action": "headscale-register", "user": "12", "code": CODE}, self.exchange.call_args.args[0])

    def test_the_page_shows_what_needs_attention(self):
        node = {"id": "7", "node_id": "7", "hostname": "agent", "given_name": "agent-1", "addresses": ["100.64.0.7"], "tags": ["tag:agent"],
                "user_id": None, "online": True, "expiry": None}
        self.exchange.return_value = {
            "users": [{"id": "12", "name": "alice"}, {"id": "13", "name": "bob"}],
            "nodes": [node, {**node, "id": "8", "hostname": "phone", "tags": [], "user_id": "12", "online": False}],
            "server": {**SERVER, "newest": "0.29.10", "problems": [{"severity": "warning", "message": "The certificate expires"}]}}
        content = self.request()[1]
        for text in ("https://agent-1.mesh.example.com/", "The certificate expires", "--headscale-upgrade", "--notify", "Not current",
                     '<option value="13">bob</option>', "Remove their devices before deleting this person"):
            self.assertIn(text, content)
        self.assertNotIn("https://phone.mesh.example.com/", content)
        self.assertEqual((1, 2), (content.count('value="node_expire"'), content.count('value="node_delete"')))
        for server in (None, {**SERVER, "checked": time.time(), "alerts": True, "backup": 1}):
            self.exchange.return_value = {**INVENTORY, "server": server}
            content = self.request()[1]
            self.assertNotIn("<select", content)
            self.assertEqual(server is not None, "Passed" in content)
        self.exchange.return_value = {**INVENTORY, "users": []}
        self.assertNotIn('value="register"', self.request()[1])

    def test_external_registry_cannot_enable_page(self):
        with patch("common.service_tools.web_panel_features._tool_path", return_value=None), patch("common.service_tools.web_panel_features.unit_installed", return_value=True), patch("os.path.isfile", return_value=True):
            self.assertFalse(discover_features("/fictional", admin=True, configured={"headscale": "external"}).headscale)
            self.assertTrue(discover_features("/fictional", admin=True, configured={"managed_headscale": True}).headscale)
        restricted = SimpleNamespace(manifest={"system_type": "server_proxmox"})
        self.assertFalse(WebPanelState.features(restricted).headscale)
