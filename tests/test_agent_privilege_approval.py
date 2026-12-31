"""Exercise browser authentication and review binding without privileged effects."""

from __future__ import annotations

import base64
import copy
import html
import http.client
import os
import re
import socket
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from common.service_tools.privilege_approval import ApprovalHandler, ApprovalServer, PanelApprovalServer, render_queue
from common.service_tools.privilege_broker import Broker
from common.service_tools import web_panel_approval
from common.web_panel_steps import build_web_panel_manifest
from lib.config import SetupConfig
from lib.privilege_auth import authenticate, password_record
from lib.privilege_execution import ExecutionResult
from lib.privilege_setup import approval_origin
from tests.test_agent_privilege_broker import policy


class ApprovalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.review_origin = "https://vm.example:9444"
        cls.password = "test-only approval password"
        cls.auth = password_record("operator", cls.password)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.runner = Mock(return_value=ExecutionResult("succeeded", exit_code=0))
        self.broker = Broker(self.directory.name + "/state.db", lambda: {**policy(), "origin": self.review_origin}, self.runner)
        self.addCleanup(self.broker.db.close)
        status = patch("common.service_tools.privilege_broker.job_status", return_value={"blocked": {}, "unit_state": "inactive"})
        self.job_status = status.start()
        self.addCleanup(status.stop)
        self.request = self.broker.request(1000, "service.restart", {"unit": "demo.service"}, '<script>alert("x")</script>')
        self.server = self.start_listener()
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.path = "/requests/" + self.request["id"]
        self.assertEqual(self.request["review_url"], self.review_origin + self.path)

    def start_listener(self):
        self.origin = self.review_origin
        return ApprovalServer(("127.0.0.1", 0), copy.deepcopy(self.auth), self.origin,
                              lambda message: self.broker.dispatch(message, 999, approval=True))

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def call(self, method="GET", path=None, body=None, headers=None, *, login=True):
        combined = {"Host": "vm.example:9444"}
        if login:
            combined["Authorization"] = "Basic " + base64.b64encode(("operator:" + self.password).encode()).decode()
        combined.update(headers or {})
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(connection.close)
        try:
            connection.request(method, path or self.path, body, combined)
        except BrokenPipeError:
            # A header-only rejection may close before the body is sent.
            # Read and assert that response without retrying the request.
            pass
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read().decode()

    def form(self, decision="approve"):
        status, headers, content = self.call()
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        return {"csrf": re.search(r'name="csrf" value="([^"]+)"', content)[1],
                "digest": self.request["digest"], "decision": decision,
                **({"confirm": "1"} if decision == "approve" else {})}

    def post(self, form, origin=None):
        return self.call("POST", body=urlencode(form), headers={"Origin": origin or self.origin,
                         "Content-Type": "application/x-www-form-urlencoded"})

    def test_authentication_required_and_plain_text_explanation(self):
        self.assertEqual(self.call(login=False)[0], 401)
        status, headers, content = self.call()
        self.assertEqual(status, 200)
        self.assertIn("&lt;script&gt;", content)
        self.assertNotIn("<script>", content)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["Referrer-Policy"], "same-origin")
        self.assertEqual(self.broker.status(self.request["id"])["state"], "pending")

    def test_click_approve_executes_once(self):
        form = self.form()
        self.assertEqual(self.post(form)[0], 303)
        self.assertEqual(self.post(form)[0], 409)
        self.broker.execute_next()
        self.runner.assert_called_once()
        self.assertIn("succeeded", self.call()[2])

    def test_failed_execution_shows_safe_exit_metadata(self):
        self.runner.return_value = ExecutionResult("failed", exit_code=7, failure="nonzero_exit")
        self.assertEqual(self.post(self.form())[0], 303)
        self.broker.execute_next()
        content = self.call()[2]
        self.assertIn("Review window", content)
        self.assertIn("Exit code", content)
        self.assertIn("nonzero_exit", content)
        self.assertNotIn("Approve once", content)

    def test_approval_needs_the_tick_and_denial_does_not(self):
        form = self.form()
        self.assertIn('name="confirm" value="1" required', self.call()[2])
        for value in (None, "0", ""):
            attempt = {key: item for key, item in form.items() if key != "confirm"}
            if value is not None:
                attempt["confirm"] = value
            self.assertEqual(self.post(attempt)[0], 409)
        self.assertEqual(self.broker.status(self.request["id"])["state"], "pending")
        self.assertEqual(self.post(self.form("deny"))[0], 303)
        self.assertEqual(self.broker.status(self.request["id"])["state"], "denied")

    def test_direct_review_needs_the_tick(self):
        form = self.direct_form()
        del form["confirm"]
        self.assertEqual(self.post(form)[0], 409)
        self.runner.assert_not_called()

    def test_reviews_leave_the_window_that_opened_them(self):
        for path in (self.path, "/requests/none"):
            self.assertEqual(self.call(path=path)[1]["Cross-Origin-Opener-Policy"], "same-origin")

    def test_cross_origin_and_forged_csrf_rejected(self):
        form = self.form()
        self.assertEqual(self.post(form, "https://vm.example:443")[0], 409)
        self.assertEqual(self.post(form, "null")[0], 409)
        form["csrf"] = "é"
        self.assertEqual(self.post(form)[0], 409)
        form["csrf"] = "0" * 64
        self.assertEqual(self.post(form)[0], 409)
        self.runner.assert_not_called()

    def test_review_token_cannot_approve_another_request(self):
        form = self.form()
        other = self.broker.request(1000, "system.reboot", {}, "different action")
        self.path = "/requests/" + other["id"]
        form["digest"] = other["digest"]
        self.assertEqual(self.post(form)[0], 409)
        self.assertEqual(self.broker.status(other["id"])["state"], "pending")

    def test_unconfirmed_decision_links_to_status_without_replaying(self):
        form = self.form()
        self.assertEqual(self.post(form)[0], 303)
        status, _, content = self.post(form)
        self.assertEqual(status, 409)
        self.assertIn(f'<a href="{self.path}">Check request status</a>', content)
        self.assertIn('<a href="/">All requests</a>', content)
        self.assertIn("approved", self.call()[2])
        self.runner.assert_not_called()

    def test_invalid_request_path_has_only_safe_recovery_link(self):
        status, _, content = self.call("POST", path='//evil.example/<script>', body="", headers={
            "Origin": self.origin, "Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 409)
        self.assertNotIn("Check request status", content)
        self.assertEqual(re.findall(r'href="([^"]+)"', content), ["/favicon.svg", "/"])
        self.runner.assert_not_called()

    def test_denial_and_queue(self):
        self.assertIn(self.request["id"], self.call(path="/")[2])
        self.assertEqual(self.post(self.form("deny"))[0], 303)
        self.assertFalse(self.broker.execute_next())
        self.assertIn("denied", self.call()[2])

    def test_login_throttling_and_invalid_host(self):
        self.assertEqual(self.call(headers={"Host": "evil.example:9444"})[0], 400)
        for _ in range(20):
            self.assertEqual(self.call(headers={"Authorization": "Basic invalid"})[0], 401)
        self.assertEqual(self.call()[0], 429)

    def test_changed_digest_and_duplicate_form_fields_rejected(self):
        form = self.form()
        form["digest"] = "0" * 64
        self.assertEqual(self.post(form)[0], 409)
        self.assertEqual(self.call("POST", body=urlencode(self.form()) + "&decision=deny",
                                  headers={"Origin": self.origin, "Content-Type": "application/x-www-form-urlencoded"})[0], 409)

    def test_password_rotation_takes_effect_independently(self):
        self.server.auth = password_record("operator", "a different test-only password")
        self.assertEqual(self.call()[0], 401)
        self.assertFalse(authenticate("Basic " + base64.b64encode("é:wrong".encode()).decode(), self.auth))

    def direct_form(self, action="reboot"):
        self.path = "/approvals/admin/" + action
        status, _, content = self.call()
        self.assertEqual(status, 200)
        return {"ticket": re.search(r'name="ticket" value="([^"]+)"', content)[1],
                "variant": action, "decision": "approve", "confirm": "1"}

    def test_action_review_has_no_side_effect_and_approves_in_one_step(self):
        before = self.broker.db.execute("SELECT count(*) FROM requests").fetchone()[0]
        form = self.direct_form()
        content = self.call()[2]
        self.assertIn('value="reboot" checked', content)
        self.assertIn("In 5 seconds", content)
        self.assertIn("restart in 2 minutes", content)
        self.assertEqual(self.broker.db.execute("SELECT count(*) FROM requests").fetchone()[0], before)
        status, headers, _ = self.post(form)
        self.assertEqual(status, 303)
        request = self.broker.status(headers["Location"].split("/")[-1])
        self.assertEqual(request["state"], "approved")
        self.assertEqual(request["plan"]["parameters"], {"action": "reboot"})
        self.assertEqual(self.post(form)[0], 409)
        self.broker.execute_next()
        self.runner.assert_called_once()

    def test_restart_warning_is_an_explicit_reviewed_variant(self):
        form = self.direct_form()
        form["variant"] = "reboot-warning"
        status, headers, _ = self.post(form)
        self.assertEqual(status, 303)
        request = self.broker.status(headers["Location"].split("/")[-1])
        self.assertEqual(request["plan"]["parameters"], {"action": "reboot-warning"})
        self.assertIn("2 minutes", request["plan"]["effect"])

    def test_direct_review_rejects_origin_forgery_and_action_substitution(self):
        form = self.direct_form()
        self.assertEqual(self.post(form, "https://evil.example")[0], 409)
        form["variant"] = "shutdown"
        self.assertEqual(self.post(form)[0], 409)
        self.assertEqual(self.broker.db.execute("SELECT count(*) FROM requests WHERE state='approved'").fetchone()[0], 0)
        self.runner.assert_not_called()

    def test_direct_review_expiry_and_changed_plan_prevent_acceptance(self):
        form = self.direct_form()
        self.server.admin_tickets[form["ticket"]]["expires"] = 0
        self.assertEqual(self.post(form)[0], 409)
        form = self.direct_form()
        self.broker.policy_loader = lambda: {**policy(), "ttl_seconds": 90}
        self.assertEqual(self.post(form)[0], 409)
        self.assertEqual(self.broker.db.execute("SELECT count(*) FROM requests WHERE state='approved'").fetchone()[0], 0)

    def test_direct_review_does_not_retry_an_accepted_lost_response(self):
        form = self.direct_form()
        dispatch = self.server.exchange

        def lose_response(message):
            dispatch(message)
            raise OSError("Response lost after acceptance")

        self.server.exchange = Mock(side_effect=lose_response)
        self.assertEqual(self.post(form)[0], 409)
        self.assertEqual(self.post(form)[0], 409)
        self.server.exchange.assert_called_once()
        self.assertEqual(self.broker.db.execute("SELECT count(*) FROM requests WHERE state='approved'").fetchone()[0], 1)

    def test_direct_reviews_are_bounded_and_duplicate_fields_cannot_approve(self):
        first = self.direct_form()
        for _ in range(32):
            self.direct_form()
        self.assertEqual(len(self.server.admin_tickets), 32)
        self.assertEqual(self.post(first)[0], 409)
        form = self.direct_form()
        self.assertEqual(self.call("POST", body=urlencode(form) + "&variant=shutdown", headers={
            "Origin": self.origin, "Content-Type": "application/x-www-form-urlencoded"})[0], 409)
        self.assertEqual(self.broker.db.execute("SELECT count(*) FROM requests WHERE state='approved'").fetchone()[0], 0)
        self.runner.assert_not_called()

    def test_fixed_admin_interface_cannot_be_used_by_requester_or_accept_arbitrary_commands(self):
        preview = self.broker.dispatch({"action": "admin-preview", "admin_action": "reboot"}, 999, approval=True)
        message = {"action": "admin-approve", "admin_action": "reboot", "digest": preview["digest"], "actor": "operator"}
        for item in ({"action": "admin-catalog"}, {"action": "admin-preview", "admin_action": "reboot"}, message):
            with self.assertRaises(PermissionError):
                self.broker.dispatch(item, 1000)
        with self.assertRaises(PermissionError):
            self.broker.dispatch({**message, "argv": ["sh"]}, 999, approval=True)
        self.job_status.return_value["unit_state"] = "active"
        with self.assertRaises(ValueError):
            self.broker.dispatch(message, 999, approval=True)
        self.job_status.return_value["unit_state"] = "inactive"
        self.broker.policy_loader = lambda: {**policy(), "reboot": "deny"}
        for action in ("reboot", "reboot-warning", "shutdown"):
            with self.assertRaises(PermissionError):
                self.broker.admin_preview(action)

    def test_catalog_and_direct_review_explain_unavailable_actions_without_forms(self):
        self.broker.policy_loader = lambda: {**policy(), "reboot": "deny"}
        reason = self.broker.admin_catalog()["blocked"]["reboot"]
        self.assertTrue(reason)
        content = self.call(path="/approvals/admin")[2]
        self.assertIn(html.escape(reason), content)
        self.assertNotIn('href="/approvals/admin/reboot"', content)
        status, _, content = self.call(path="/approvals/admin/reboot")
        self.assertEqual(status, 200)
        self.assertIn(html.escape(reason), content)
        self.assertNotIn('<form', content)
        self.assertEqual(self.server.admin_tickets, {})
        self.runner.assert_not_called()

    def test_catalog_blocks_busy_and_outstanding_maintenance_without_creating_requests(self):
        self.job_status.return_value["unit_state"] = "unavailable"
        blocked = self.broker.admin_catalog()["blocked"]
        self.assertIn("refresh", blocked)
        self.assertNotIn("cancel-shutdown", blocked)
        self.job_status.return_value["unit_state"] = "inactive"
        self.broker.request(1000, "admin.run", {"action": "refresh"}, "example")
        status, _, content = self.call(path="/approvals/admin/check-web")
        self.assertEqual(status, 200)
        self.assertIn("outstanding administration request", content)
        self.assertNotIn('<form', content)
        self.assertEqual(self.broker.db.execute("SELECT count(*) FROM requests").fetchone()[0], 2)

    def test_unavailable_restart_variant_cannot_be_forged_into_the_review(self):
        self.job_status.return_value["blocked"] = {"reboot": "Five-second scheduler unavailable"}
        content = self.call(path="/approvals/admin")[2]
        self.assertIn('href="/approvals/admin/reboot"', content)
        form = self.direct_form()
        content = self.call()[2]
        self.assertIn('value="reboot" disabled', content)
        self.assertIn('value="reboot-warning" checked', content)
        self.assertEqual(self.post(form)[0], 409)
        form = self.direct_form()
        form["variant"] = "reboot-warning"
        self.assertEqual(self.post(form)[0], 303)

    def test_ambiguous_form_headers_are_rejected_without_acceptance(self):
        for header, value in (("Content-Type", "application/x-www-form-urlencoded"), ("Transfer-Encoding", "")):
            form = self.direct_form()
            handler = object.__new__(self.server.RequestHandlerClass)
            handler.server, handler.path = self.server, self.path
            handler.headers = http.client.HTTPMessage()
            handler.headers["Origin"] = self.origin
            handler.headers["Content-Type"] = "application/x-www-form-urlencoded"
            handler.headers["Content-Length"] = str(len(urlencode(form)))
            handler.headers[header] = value
            handler.authorized = lambda: True
            handler.approval_origin = self.origin
            handler.respond = Mock()
            handler.do_POST()
            self.assertEqual(handler.respond.call_args.args[0], 409)
        self.assertEqual(self.broker.db.execute("SELECT count(*) FROM requests WHERE state='approved'").fetchone()[0], 0)

    def test_decision_precedes_technical_details_but_command_argv_stays_visible(self):
        content = self.call()[2]
        self.assertLess(content.index('value="approve"'), content.index('<details class="approval-details">'))
        request = self.broker.request(1000, "command.run", {"argv": ["/usr/bin/id", "-u"]}, "example")
        content = self.call(path="/requests/" + request["id"])[2]
        self.assertLess(content.index("/usr/bin/id"), content.index('value="approve"'))

    def test_queue_names_actions_and_folds_older_history(self):
        request = self.broker.request(1000, "admin.run", {"action": "reboot-warning"}, "example")
        records = self.broker.dispatch({"action": "list"}, 999, approval=True)["requests"]
        content = render_queue(records)
        self.assertIn("Restart host with warning", content)
        self.assertIn("Restart service: demo.service", content)
        self.assertIn(request["id"], content)
        recent = [{**records[0], "state": "succeeded"} for _ in range(6)]
        content = render_queue(recent)
        self.assertIn("No active approval requests", content)
        self.assertIn("Show 3 older requests", content)
        self.assertNotIn("<details open", content)


NAVIGATION = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}


class IntegratedApprovalTests(ApprovalTests):
    """Exercise the same approval invariants through the authenticated Unix proxy."""

    @classmethod
    def setUpClass(cls):
        # Run the entire decision suite without creating standalone credentials
        # or starting a second listener.
        cls.panel = SetupConfig(host="vm.example", username="operator", system_type="agent_vm",
                                web_panel_port=443, enable_ssl=True, integrated_broker=True)
        cls.review_origin = approval_origin(cls.panel)

    def start_listener(self):
        self.origin = "https://vm.example"
        with patch("common.service_tools.privilege_approval.os.chown"):
            return PanelApprovalServer(self.directory.name + "/review.sock",
                [self.review_origin, "https://alias.example:443"], self.panel.username, os.getuid(), os.getgid(),
                lambda message: self.broker.dispatch(message, 999, approval=True))

    def call(self, method="GET", path=None, body=None, headers=None, *, login=True):
        combined = {"Host": "vm.example", **NAVIGATION}
        if login:
            combined["X-Basaltwater-User"] = "operator"
        combined.update(headers or {})
        combined = {name: value for name, value in combined.items() if value is not None}
        connection = http.client.HTTPConnection("localhost", timeout=5)
        self.addCleanup(connection.close)
        connection.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.sock.settimeout(5)
        connection.sock.connect(self.server.server_address)
        try:
            connection.request(method, path or self.path, body, combined)
        except BrokenPipeError:
            # The Unix listener can reject headers before receiving the body.
            # Keep the rejection response and never replay an approval POST.
            pass
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read().decode()

    def test_authentication_required_and_plain_text_explanation(self):
        self.assertEqual(self.call(login=False)[0], 403)
        content = self.call()[2]
        self.assertIn("&lt;script&gt;", content)
        self.assertIn('href="/admin"', content)
        self.assertIn('href="/approvals"', content)
        self.server.proxy_uid = os.getuid() + 1
        self.assertEqual(self.call()[0], 403)

    def test_login_throttling_and_invalid_host(self):
        self.assertEqual(self.call(headers={"Host": "evil.example"})[0], 400)
        self.assertEqual(self.call(headers={"X-Basaltwater-User": "another-user"})[0], 403)
        form = self.form()
        self.assertEqual(self.call("POST", body=urlencode(form), headers={
            "Host": "alias.example", "Origin": "https://alias.example",
            "Content-Type": "application/x-www-form-urlencoded"})[0], 303)

    def test_unconfirmed_decision_links_to_status_without_replaying(self):
        form = self.form()
        self.assertEqual(self.post(form)[0], 303)
        status, _, content = self.post(form)
        self.assertEqual(status, 409)
        self.assertIn(f'<a href="{self.path}">Check request status</a>', content)
        self.assertIn('<a href="/approvals">All requests</a>', content)

    def test_rejected_origin_consumes_split_form_before_closing_proxy_connection(self):
        body = urlencode(self.form()).encode()
        reading = threading.Event()
        original_setup = ApprovalHandler.setup

        def observe_read(handler):
            original_setup(handler)
            reader = handler.rfile
            handler.rfile = Mock(wraps=reader)

            def read(length):
                reading.set()
                return reader.read(length)

            handler.rfile.read.side_effect = read

        with patch.object(ApprovalHandler, "setup", observe_read), socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(5)
            connection.connect(self.server.server_address)
            connection.sendall((f"POST {self.path} HTTP/1.1\r\nHost: vm.example\r\n"
                                "X-Basaltwater-User: operator\r\nOrigin: null\r\n"
                                "Sec-Fetch-Mode: navigate\r\nSec-Fetch-Dest: document\r\n"
                                "Content-Type: application/x-www-form-urlencoded\r\n"
                                f"Content-Length: {len(body)}\r\n\r\n").encode())
            self.assertTrue(reading.wait(2), "A bounded form must be consumed before an origin rejection closes the socket")
            connection.sendall(body)
            response = http.client.HTTPResponse(connection)
            response.begin()
            self.assertEqual(response.status, 409)
            self.assertIn("Approval was not confirmed", response.read().decode())
        self.assertEqual(self.broker.status(self.request["id"])["state"], "pending")
        self.runner.assert_not_called()

    def test_truncated_form_cannot_authorize_even_with_complete_fields(self):
        body = urlencode(self.form()).encode()
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(5)
            connection.connect(self.server.server_address)
            connection.sendall((f"POST {self.path} HTTP/1.1\r\nHost: vm.example\r\n"
                                f"X-Basaltwater-User: operator\r\nOrigin: {self.origin}\r\n"
                                "Sec-Fetch-Mode: navigate\r\nSec-Fetch-Dest: document\r\n"
                                "Content-Type: application/x-www-form-urlencoded\r\n"
                                f"Content-Length: {len(body) + 1}\r\n\r\n").encode() + body)
            connection.shutdown(socket.SHUT_WR)
            response = http.client.HTTPResponse(connection)
            response.begin()
            self.assertEqual(response.status, 409)
            response.read()
        self.assertEqual(self.broker.status(self.request["id"])["state"], "pending")
        self.runner.assert_not_called()

    def test_invalid_request_path_has_only_safe_recovery_link(self):
        status, _, content = self.call("POST", path='//evil.example/<script>', body="", headers={
            "Origin": self.origin, "Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 409)
        self.assertNotIn("Check request status", content)
        self.assertNotIn("evil.example", content)
        self.runner.assert_not_called()

    def test_denial_and_queue(self):
        self.assertIn(self.request["id"], self.call(path="/approvals")[2])
        self.assertEqual(self.post(self.form("deny"))[0], 303)
        self.assertFalse(self.broker.execute_next())
        self.assertIn("denied", self.call()[2])

    def test_password_rotation_takes_effect_independently(self):
        # The standalone password never authorizes the integrated listener.
        self.assertEqual(self.call(login=False, headers={"Authorization": "Basic invalid"})[0], 403)

    def test_only_a_page_the_user_opened_can_read_or_decide(self):
        form = self.form()
        token = form["csrf"]
        for headers in ({"Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"},
                        {"Sec-Fetch-Mode": "same-origin", "Sec-Fetch-Dest": "empty"},
                        {"Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "empty"},
                        {"Sec-Fetch-Dest": "iframe"}, {"Sec-Fetch-Dest": "embed"}, {"Sec-Fetch-Dest": None},
                        {"Sec-Fetch-Mode": None}, {"Sec-Fetch-Mode": None, "Sec-Fetch-Dest": None},
                        {"Service-Worker": "script"}):
            for path in (self.path, "/approvals", "/approvals/admin/reboot"):
                with self.subTest(headers=headers, path=path):
                    status, _, content = self.call(path=path, headers=headers)
                    self.assertEqual(status, 403)
                    self.assertNotIn(token, content)
                    self.assertNotIn("ticket", content)
            status = self.call("POST", body=urlencode(form), headers={
                "Origin": self.origin, "Content-Type": "application/x-www-form-urlencoded", **headers})[0]
            self.assertEqual(status, 403)
        self.assertEqual(self.server.admin_tickets, {})
        self.assertEqual(self.broker.status(self.request["id"])["state"], "pending")

    def test_plain_http_panel_accepts_browsers_that_omit_fetch_headers(self):
        self.server.origins = {"http://vm.example"}
        self.assertEqual(self.call(headers={"Sec-Fetch-Mode": None, "Sec-Fetch-Dest": None})[0], 200)
        self.assertEqual(self.call(headers={"Sec-Fetch-Mode": "cors"})[0], 403)

    def test_default_http_port_matches_the_browser_origin(self):
        self.server.origins = {"http://vm.example"}
        self.origin = "http://vm.example"
        self.assertEqual(self.post(self.form())[0], 303)

    def test_navigation_uses_configured_panel_sections_without_operator_home_access(self):
        manifest = {"features": {"agent_tools": ["codex"], "publishing_tools": ["butler"], "git": True, "t3_update": True}}
        with patch.object(web_panel_approval, "read_json_file", return_value=manifest), \
             patch.object(web_panel_approval, "unit_installed", return_value=True):
            content = self.call()[2]
        for target in ("/agents", "/credentials", "/publishing", "/desktop/", "/console/", "/shares-data", "/storage", "/services", "/jobs", "/logs", "/github-runner"):
            self.assertIn(f'href="{target}"', content)
        self.assertNotIn("Every decision is recorded", content)
        self.assertEqual(content.count('aria-current="page"'), 2)  # Desktop and mobile menus.

    def test_publishing_navigation_uses_setup_selection_without_home_inspection(self):
        for selected, expected in (({}, []), ({"publishing_tools": ["steamcmd"]}, ["steamcmd"]),
                                   ({"godot_bundles": ["publishing"]}, ["butler", "steamcmd"]),
                                   ({"install_butler": True}, ["butler"]), ({"install_steamcmd": True}, ["steamcmd"])):
            with self.subTest(selected=selected):
                profile = "agent_cachyos" if any(key.startswith("install_") for key in selected) else "agent_vm"
                config = SetupConfig(system_type=profile, host="vm.example", username="operator", **selected)
                manifest = build_web_panel_manifest(config, ["vm.example"])
                self.assertEqual(manifest["features"]["publishing_tools"], expected)
                with patch.object(web_panel_approval, "read_json_file", return_value=manifest), \
                     patch.object(web_panel_approval, "unit_installed", return_value=False):
                    pages = web_panel_approval.configured_panel_features().pages
                self.assertEqual("publishing" in pages, bool(expected))

    def test_recovery_review_names_targets_and_keeps_json_in_technical_details(self):
        parameters = {"action": "quarantine", "directory": "/srv/data", "database": "/srv/parity",
                      "job_id": "b" * 32, "items": [{"file": "/srv/data/a<&>.bin", "finding": "a" * 64}]}
        request = self.broker.request(1000, "data.run", parameters, "Reviewed quarantine")
        content = self.call(path="/requests/" + request["id"])[2]
        primary, details = content.split('<details class="approval-details">', 1)
        self.assertIn("Quarantine corrupt files", primary)
        self.assertIn("1 reviewed file", primary)
        self.assertIn("/srv/data/a&lt;&amp;&gt;.bin", primary)
        self.assertIn("View recovery activity and worker results", primary)
        self.assertNotIn("job_id", primary)
        self.assertIn("job_id", details)
        self.assertIn('value="approve"', content)
