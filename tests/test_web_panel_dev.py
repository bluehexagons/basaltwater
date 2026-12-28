"""Local panel forms must use disposable stores and simulated host boundaries."""

from __future__ import annotations

import base64
from contextlib import ExitStack
import copy
import http.client
import re
from http.server import ThreadingHTTPServer
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from common.service_tools import web_panel_service as panel
from common.service_tools.web_panel_proxmox_views import SCRIPT_CSP as PROXMOX_SCRIPT_CSP
from lib.atomic_io import read_json_file
from lib.github_runner_registration import ENDPOINT as RUNNER_REGISTRATION_ENDPOINT
from scripts import panel_dev
from scripts.panel_scenarios import Scenario
from scripts.panel_specialized import SyntheticDesktop


class SyntheticDesktopTests(unittest.IsolatedAsyncioTestCase):
    async def test_browser_cleanup_preserves_permission_and_refresh_does_not_extend_timer(self) -> None:
        desktop = SyntheticDesktop("full")
        with patch("scripts.panel_specialized.time") as clock:
            clock.time.return_value = 1000
            with self.assertRaises(PermissionError):
                await desktop.call("browser-take")
            taken = await desktop.call("browser-take", human_approved=True)
            self.assertEqual(taken["override_remaining"], 900)
            clock.time.return_value = 1100
            refreshed = await desktop.call("browser-refresh")
            self.assertEqual(refreshed["override_until"], taken["override_until"])
            self.assertEqual(refreshed["control_revision"], taken["control_revision"])
            released = await desktop.call("browser-release")
            self.assertIsNone(released["browser_pause"])
            self.assertEqual(released["agent_control"], "human-override")
            clock.time.return_value = 1900
            expired = await desktop.call("status")
            self.assertEqual(expired["agent_control"], "enabled")
            self.assertNotEqual(expired["control_revision"], taken["control_revision"])
            await desktop.call("control", mode="disabled", human_approved=True)
            await desktop.call("browser-logout")
            restarted = await desktop.call("start")
            self.assertEqual(restarted["agent_control"], "disabled")
            indefinite = await desktop.call("browser-take", human_approved=True, override_seconds=None)
            self.assertIsNone(indefinite["override_until"])
            self.assertIsNone(indefinite["override_remaining"])


class PanelDevelopmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.stack = self.enterContext(ExitStack())
        self.stack.enter_context(patch.object(subprocess, "run", side_effect=AssertionError("Unexpected host command")))
        self.stack.enter_context(patch.object(subprocess, "Popen", side_effect=AssertionError("Unexpected host process")))
        self.stack.enter_context(patch("lib.setup_release_notice.release_notices", return_value=[]))
        self.stack.enter_context(patch("lib.agent.tasks.AgentTasks.available", return_value=True))

    def serve(self, scenario: str = "full") -> None:
        home = self.directory / "home"
        home.mkdir(mode=0o700)
        self.state = panel.WebPanelState({"host": "development.example.test", "username": "operator",
            "title": "Development machine", "system_type": "server_dev", "features": {}, "services": [], "access": [],
            "panel_url": "http://127.0.0.1/"}, agent_home=str(home))
        self.scenario = Scenario(self.state, scenario, self.stack)
        self.settings = {"url": "", "username": "developer", "password": "disposable-test-password",
                         "scenario": scenario, "refresh": True, "https": False}
        handler = panel_dev.development_handler(self.state, self.settings, "generation-1", self.directory)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.settings["url"] = f"http://127.0.0.1:{self.server.server_port}"
        with patch("common.service_tools.privilege_approval.os.chown"):
            backend = self.approvals = panel_dev.development_approvals(self.directory, self.settings, self.scenario.exchange, self.stack)
        self.server.RequestHandlerClass = panel_dev.development_handler(self.state, self.settings, "generation-1", self.directory, backend)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, path: str, fields: dict | None = None, *, authenticated: bool = True, headers: dict | None = None):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        supplied = {"Authorization": "Basic " + base64.b64encode(b"developer:disposable-test-password").decode()} if authenticated else {}
        if fields is not None:
            supplied["Content-Type"] = "application/x-www-form-urlencoded"
        supplied.update(headers or {})
        try:
            connection.request("POST" if fields is not None else "GET", path,
                               body=urlencode(fields) if fields is not None else None, headers=supplied)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read().decode()
        finally:
            connection.close()

    def test_every_full_panel_page_renders_without_host_commands(self) -> None:
        self.serve()
        for route in ("/", "/agents", "/agent-tools", "/agent-inbox", "/credentials", "/maintenance-agent",
                      "/publishing", "/admin", "/web-reports", "/shares-data", "/shares-data?view=routines", "/shares-data?view=scrubs",
                      "/jobs?load=1", "/logs?load=1", "/services?load=1", "/github-runner?load=1"):
            with self.subTest(route=route):
                status, headers, body = self.request(route)
                self.assertEqual(status, 200)
                self.assertIn('id="panel-development"', body)
                self.assertIn("connect-src 'self'", headers["Content-Security-Policy"])
                enhanced = {"/", "/admin", "/web-reports", "/agents", "/maintenance-agent", "/publishing", "/logs?load=1",
                            "/services?load=1", "/github-runner?load=1", "/shares-data",
                            "/shares-data?view=routines", "/shares-data?view=scrubs"}
                self.assertEqual(body.count("/assets/panel-refresh.js"), int(route in enhanced))
        self.assertFalse(self.state.credential_transport_available())

    def test_component_gallery_uses_non_submitting_examples(self) -> None:
        self.serve()
        status, _, body = self.request("/__dev__/components")
        self.assertEqual(status, 200)
        self.assertIn("<h1>Component gallery</h1>", body)
        self.assertIn('aria-describedby="sample-error"', body)
        self.assertNotIn("autofocus", body)
        self.assertNotIn('action="/actions/', body)

    def test_admin_displays_release_information_from_check(self) -> None:
        self.serve()
        with patch("lib.setup_release_notice.release_notices", return_value=["Debian 13.8 available"]):
            status, _, body = self.request("/admin")
        self.assertEqual(status, 200)
        self.assertIn("Debian 13.8 available", body)
        self.assertIn("/approvals/admin/update-packages", body)

    def test_report_files_stay_in_the_browser(self) -> None:
        self.serve()
        self.assertIn('href="/web-reports"', self.request("/admin?view=activity")[2])
        self.assertEqual(self.request("/web-reports?file=report.json")[0], 400)
        self.assertEqual(self.request("/web-reports", authenticated=False)[0], 401)
        body = self.request("/web-reports")[2]
        self.assertIn('type="file"', body)
        self.assertNotIn('enctype="multipart/form-data"', body)

    def test_browser_disconnect_during_request_read_is_quiet_without_hiding_handler_errors(self) -> None:
        self.serve()
        for error in (BrokenPipeError, ConnectionResetError, ValueError):
            with self.subTest(error=error.__name__):
                connection = Mock()
                connection.makefile.return_value.readline.side_effect = error("Request read failed")
                if error is ValueError:
                    with self.assertRaisesRegex(ValueError, "Request read failed"):
                        self.server.RequestHandlerClass(connection, ("127.0.0.1", 12345), self.server)
                else:
                    self.server.RequestHandlerClass(connection, ("127.0.0.1", 12345), self.server)
                connection.sendall.assert_not_called()
        self.assertEqual(self.request("/")[0], 200)

    def test_shares_data_filters_and_navigation_use_the_real_http_handler(self) -> None:
        self.serve()
        status, _, body = self.request("/shares-data?view=scrubs&category=repairable&q=holiday")
        self.assertEqual(status, 200)
        self.assertIn("holiday.jpg", body)
        self.assertNotIn("notes.txt", body)
        self.assertIn('href="/shares-data" aria-current="page"', body)
        self.assertIn('value="repairable" selected', body)
        self.assertIn('value="holiday"', body)
        for query in ("view=unknown", "view=scrubs&category=unknown", "view=shares&q=x", "view=scrubs&page=0",
                      "view=scrubs&q=x&q=y", "view=scrubs&q=%00"):
            with self.subTest(query=query):
                self.assertEqual(self.request("/shares-data?" + query)[0], 400)

    def test_dev_controls_authentication_host_and_csrf_are_required(self) -> None:
        self.serve()
        for path in ("/", "/__dev__/status", "/__dev__/reload.js", "/__dev__/components"):
            self.assertEqual(self.request(path, authenticated=False)[0], 401)
        self.assertEqual(self.request("/", headers={"Host": "attacker.example"})[0], 403)
        fields = {"csrf": "forged", "scenario": "minimal", "action": "scenario"}
        self.assertEqual(self.request("/__dev__/control", fields)[0], 403)
        self.assertEqual(self.request("/__dev__/control", {**fields, "csrf": "invalid-λ"})[0], 403)
        self.assertFalse((self.directory / "request.json").exists())
        fields["csrf"] = self.state.csrf_token
        self.assertEqual(self.request("/__dev__/control", {**fields, "scenario": "unknown"})[0], 400)
        self.assertEqual(self.request("/__dev__/control", fields)[0], 303)
        self.assertEqual(read_json_file(str(self.directory / "request.json")), {"scenario": "minimal"})

    def test_preconnected_browser_cannot_load_previous_scenario_after_switch(self) -> None:
        self.serve()
        pending = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(pending.close)
        pending.connect()
        # The server accepts connections in order. The pending socket is on
        # the old worker by the time it responds to the switch on a new one.
        fields = {"csrf": self.state.csrf_token, "scenario": "proxmox", "action": "scenario"}
        self.assertEqual(self.request("/__dev__/control", fields)[0], 303)
        pending.request("GET", "/", headers={
            "Authorization": "Basic " + base64.b64encode(b"developer:disposable-test-password").decode()})
        with pending.getresponse() as response:
            self.assertEqual(response.status, 303)
            self.assertEqual(response.getheader("Location"), "/")
            self.assertTrue(response.will_close)

    def test_forged_forwarded_https_cannot_enable_credential_writes(self) -> None:
        self.serve()
        status, _, _ = self.request("/actions/credentials/github", {"csrf": self.state.csrf_token, "token": "sample-token"},
                                    headers={"X-Forwarded-Proto": "https"})
        self.assertEqual(status, 403)
        self.assertFalse(self.scenario.data["github_present"])

    def test_identity_and_inbox_forms_persist_only_inside_temporary_home(self) -> None:
        self.serve()
        csrf = self.state.csrf_token
        self.assertEqual(self.request("/actions/credentials/identity", {
            "csrf": csrf, "name": "Example Developer", "email": "dev@example.test"})[0], 303)
        self.assertEqual(self.scenario.identity()["name"], "Example Developer")
        self.assertEqual(self.request("/actions/agent-inbox", {"csrf": csrf, "submit": "send",
            "recipient": "operator", "sender": "developer", "message": "Only temporary data"})[0], 303)
        self.assertIn("Only temporary data", self.request("/agent-inbox")[2])
        self.assertFalse((self.directory / "home/.gitconfig").exists())
        self.assertEqual(self.request("/actions/credentials/identity", {
            "csrf": csrf, "name": "Invalid <name>", "email": "bad"})[0], 422)

    def test_draft_save_and_run_use_real_store_and_synthetic_executor(self) -> None:
        self.serve()
        status, _, _ = self.request("/actions/agent-task/save", {"csrf": self.state.csrf_token, "submit": "draft",
            "title": "Saved from form", "prompt": "Synthetic inspection", "directory": self.state.agent_tasks.home,
            "mode": "inspect", "interval": "once"})
        self.assertEqual(status, 303)
        manager = self.state.agent_tasks
        saved = next(task for task in manager.snapshot()["tasks"] if task["title"] == "Saved from form")
        self.assertTrue(saved["draft"])
        self.assertEqual(self.request("/actions/agent-task", {"csrf": self.state.csrf_token, "id": saved["id"], "action": "run"})[0], 303)
        self.assertTrue(manager.tick())
        run = manager.snapshot()["runs"][-1]
        self.assertEqual(run["status"], "completed")
        self.assertIn("no provider", run["message"])
        self.assertTrue(manager.path.is_relative_to(self.directory))

    def test_minimal_scenario_hides_optional_pages(self) -> None:
        self.serve("minimal")
        self.assertEqual(self.request("/agents")[0], 404)
        overview = self.request("/shares-data")[2]
        self.assertIn("No shares or data routines are configured", overview)
        self.assertIn("Use template →", overview)
        self.assertNotIn('id="samba-heading"', overview)
        self.assertNotIn('href="/credentials"', self.request("/")[2])

    def test_proxmox_scenario_renders_inventory_without_host_commands(self) -> None:
        self.serve("proxmox")
        status, _, body = self.request("/")
        self.assertEqual(status, 200)
        for text in ("Proxmox overview", "build-agent", "web-services", "debian-template", "85% used", "Quorate",
                     "Cluster inventory", "database-primary", "pve3", "Offline", "1.50× host", "192.0.2.100",
                     "Build dashboard", "DEGRADED", "HEALTH_WARN", "1 running · 1 failed"):
            self.assertIn(text, body)
        self.assertNotIn('href="/admin"', body)
        self.assertEqual(self.request("/agents")[0], 404)
        self.assertEqual(self.request("/shares-data")[0], 404)

    def test_proxmox_http_filters_preserve_state_and_only_change_guest_rows(self) -> None:
        self.serve("proxmox")
        status, headers, body = self.request("/?pve_q=WEB&pve_node=pve1&pve_type=lxc&pve_state=running&pve_tag=web&pve_sort=cpu")
        self.assertEqual(status, 200)
        self.assertIn('value="WEB"', body)
        self.assertIn('name="reload" value="1"', body)
        status, _, refreshed = self.request("/?reload=1&pve_q=WEB&pve_node=pve1&pve_type=lxc&pve_state=running&pve_tag=web&pve_sort=cpu")
        self.assertEqual(status, 200)
        self.assertIn("Showing 1 of 7 reported", refreshed)
        self.assertNotIn('name="reload" value="1"', refreshed)
        self.assertIn('value="pve1" selected', body)
        self.assertIn('value="cpu" selected', body)
        self.assertIn("Showing 1 of 7 reported", body)
        self.assertIn("lxc%2F101", body)
        self.assertNotIn("qemu%2F200", body)
        self.assertNotIn("storage%2Fpve2", body)
        self.assertIn("24 vCPUs · 1.50× host", body)
        self.assertIn("72.0 GiB · 1.12× host", body)
        self.assertIn(PROXMOX_SCRIPT_CSP, headers["Content-Security-Policy"])
        self.assertNotIn("script-src 'unsafe-inline'", headers["Content-Security-Policy"])

    def test_proxmox_http_query_rejects_ambiguous_or_unbounded_input(self) -> None:
        self.serve("proxmox")
        for query in ("reload=1&reload=1", "reload=2", "reload=1&pve_q=x&pve_q=y",
                      "pve_q=x&pve_q=y", "unknown=1", "pve_q=%00", "pve_q=%7F", "pve_node=../pve1",
                      "pve_type=other", "pve_state=online", "pve_sort=uptime", "pve_tag=two%20words",
                      "pve_q=" + "x" * 129, "pve_q=%FF", "pve_q=%ZZ", "pve_q"):
            with self.subTest(query=query):
                self.assertEqual(self.request("/?" + query)[0], 400)

    def test_ordinary_dashboard_keeps_query_behavior_and_copy_policy_unchanged(self) -> None:
        self.serve("minimal")
        status, headers, body = self.request("/?unrelated=1")
        self.assertEqual(status, 200)
        self.assertNotIn(PROXMOX_SCRIPT_CSP, headers["Content-Security-Policy"])
        self.assertNotIn("data-pve-copy", body)

    def test_maintenance_and_readiness_forms_show_simulated_results(self) -> None:
        self.serve()
        csrf = self.state.csrf_token
        status, headers, _ = self.request("/actions/agent-diagnostics", {"csrf": csrf})
        self.assertEqual(status, 303)
        self.assertIn("Synthetic diagnostics only", self.request(headers["Location"])[2])
        self.assertEqual(self.request("/actions/maintenance-agent", {"csrf": csrf, "submit": "run"})[0], 303)
        self.assertIn("Synthetic development check", self.request("/maintenance-agent")[2])
        self.assertEqual(self.request("/actions/maintenance-agent", {"csrf": csrf, "submit": "hold", "hours": "99"})[0], 422)
        self.assertEqual(self.request("/actions/maintenance-agent", {"csrf": csrf, "submit": "hold", "hours": "2"})[0], 303)
        self.assertIn("Automatic restarts held", self.request("/maintenance-agent")[2])

    def test_obsolete_admin_submission_cannot_create_a_request(self) -> None:
        self.serve()
        before = copy.deepcopy(self.scenario.data["requests"])
        self.assertEqual(self.request("/actions/admin", {"csrf": self.state.csrf_token, "action": "reboot"})[0], 404)
        self.assertEqual(self.request("/admin?action=reboot")[0], 400)
        self.assertEqual(self.scenario.data["requests"], before)

    def test_integrated_action_review_submits_once_through_production_handler(self) -> None:
        self.serve()
        before = copy.deepcopy(self.scenario.data["requests"])
        path = "/approvals/admin/reboot"
        self.assertIn('href="' + path + '"', self.request("/admin")[2])
        status, _, body = self.request(path)
        self.assertEqual(status, 200)
        self.assertIn("In 5 seconds", body)
        self.assertEqual(self.scenario.data["requests"], before)
        fields = {"ticket": re.search(r'name="ticket" value="([^"]+)"', body)[1], "variant": "reboot", "decision": "approve", "confirm": "1"}
        status, headers, _ = self.request(path, fields, headers={"Origin": self.settings["url"]})
        self.assertEqual(status, 303)
        self.assertIn("dispatched", self.request(headers["Location"])[2])
        self.assertEqual(self.request(path, fields, headers={"Origin": self.settings["url"]})[0], 409)
        new, *original = self.scenario.data["requests"]
        self.assertEqual(new["plan"]["operation"], "admin.run")
        self.assertEqual(original, before)

    def test_integrated_script_review_exposes_logs_and_requires_a_separate_stop_token(self) -> None:
        self.serve()
        script, = self.scenario.data["requests"]
        path = "/requests/" + script["id"]
        origin = {"Origin": self.settings["url"]}
        status, _, review = self.request(path)
        self.assertEqual(status, 200)
        self.assertIn("Exact script source", review)
        form = review[review.index('<form class="approval-buttons"'):]
        approve_token = re.search(r'name="csrf" value="([^"]+)"', form)[1]
        fields = {"csrf": approve_token, "digest": script["digest"], "decision": "approve", "confirm": "1"}
        self.assertEqual(self.request(path, fields, headers=origin)[0], 303)
        status, headers, output = self.request(path + "/log")
        self.assertEqual((status, headers["Refresh"]), (200, "5"))
        self.assertIn("Reading archive metadata", output)
        self.assertIn("Checking the sample archive", output)
        status, headers, earlier = self.request(path + "/log?before=7")
        self.assertEqual(status, 200)
        self.assertNotIn("Refresh", headers)
        self.assertIn('aria-label="Job output">Reading</pre>', earlier)
        self.assertIn('?offset=7">Later output', earlier)
        status, headers, data = self.request(path + "/log.txt")
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Disposition"].startswith("attachment;"))
        self.assertEqual(data, "Reading archive metadata\n")
        self.assertEqual(self.request(path + "/stop", {"csrf": approve_token, "stop": "1"}, headers=origin)[0], 409)
        form = output[output.index('<form class="approval-buttons"'):]
        stop_token = re.search(r'name="csrf" value="([^"]+)"', form)[1]
        self.assertEqual(self.request(path + "/stop", {"csrf": stop_token, "stop": "1"}, headers=origin)[0], 303)
        self.assertIn("The job was stopped on request.", self.request(path)[2])

    def test_integrated_request_review_can_decide_a_simulated_routine(self) -> None:
        self.serve()
        request = self.scenario.exchange({"action": "request", "operation": "data.routine", "parameters": {"action": "run"}})
        path = "/requests/" + request["id"]
        status, _, body = self.request(path)
        self.assertEqual(status, 200)
        # Use the isolated form token, independent of the development toolbar.
        token = re.search(r'name="csrf" value="([^"]+)"', body[body.index('<form class="approval-buttons"'):])[1]
        fields = {"csrf": token, "digest": request["digest"], "decision": "deny"}
        self.assertEqual(self.request(path, fields, headers={"Origin": self.settings["url"]})[0], 303)
        self.assertIn("Status: denied", self.request(path)[2])
        self.assertEqual(self.request(path, fields, headers={"Origin": self.settings["url"]})[0], 409)

    def test_secrets_use_a_disposable_store_and_a_simulated_grant(self) -> None:
        self.serve()
        self.assertIn("need HTTPS", self.request("/secrets")[2])
        origin = self.settings["url"].replace("http:", "https:")
        self.approvals.origins = (origin,)
        opened = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", "Origin": origin}
        status, _, listing = self.request("/secrets", headers=opened)
        self.assertEqual(status, 200)
        self.assertIn("example-lab/router", listing)
        self.assertNotIn("sample-example-lab-router", listing)
        form = re.search(r'action="(/secrets/[0-9a-f]{32}/reveal)"><input type="hidden" name="csrf" value="([0-9a-f]+)"', listing)
        status, _, revealed = self.request(form[1], {"csrf": form[2]}, headers=opened)
        self.assertEqual(status, 200)
        self.assertIn('class="secret-value"', revealed)
        request = self.scenario.data["secret_requests"][0]
        path, granted = "/requests/" + request["id"], len(self.scenario.secrets.service.grants)
        token = re.search(rf'action="{path}"><input type="hidden" name="csrf" value="([^"]+)"', self.request(path, headers=opened)[2])[1]
        decision = {"csrf": token, "digest": request["digest"], "decision": "approve", "confirm": "1"}
        self.assertEqual(self.request(path, decision, headers=opened)[0], 303)
        self.assertEqual(len(self.scenario.secrets.service.grants), granted + 1)

    def test_empty_scenario_retains_forms_without_seeded_records(self) -> None:
        self.serve("empty")
        self.assertEqual(self.state.agent_tasks.snapshot()["tasks"], [])
        self.assertIn("No unread messages", self.request("/agent-inbox")[2])
        self.assertEqual(self.request("/agents")[0], 200)

    def test_runner_registration_is_simulated_retryable_and_discards_tokens(self) -> None:
        host_registration = self.stack.enter_context(patch.object(panel, "submit_registration", side_effect=AssertionError("Unexpected host socket")))
        self.serve("empty")
        self.stack.enter_context(patch.object(panel.os, "geteuid", return_value=1000))
        # Simulate the trusted HTTPS proxy boundary without running TLS in this unit fixture.
        self.settings["https"] = True
        self.state.manifest["panel_url"] = "https://127.0.0.1/"
        status, _, body = self.request("/github-runner?load=1")
        self.assertEqual(status, 200)
        self.assertIn("Pending registration", body)
        self.assertIn("example-org", body)
        self.assertIn('type="password"', body)
        fields = {"csrf": self.state.csrf_token, "token": "reject-sample-runner-token"}
        self.assertEqual(self.request(RUNNER_REGISTRATION_ENDPOINT, fields, authenticated=False)[0], 401)
        self.assertEqual(self.request(RUNNER_REGISTRATION_ENDPOINT, {**fields, "csrf": "wrong"})[0], 403)
        self.assertEqual(self.request(RUNNER_REGISTRATION_ENDPOINT, fields)[0], 422)
        self.assertEqual(self.scenario.runner_status().policy["registration"], "pending")
        fields["token"] = "sample-runner-registration-token"
        status, headers, body = self.request(RUNNER_REGISTRATION_ENDPOINT, fields, headers={"X-Basaltwater-User": "forged"})
        self.assertEqual(status, 303)
        self.assertNotIn(fields["token"], body)
        registered = self.request(headers["Location"])[2]
        self.assertIn("Registered", registered)
        self.assertNotIn('type="password"', registered)
        self.assertEqual(self.scenario.runner_status().service["UnitFileState"], "enabled")
        self.assertEqual(self.request(RUNNER_REGISTRATION_ENDPOINT, fields)[0], 422)
        with ExitStack() as reloaded:
            self.assertEqual(Scenario(self.state, "empty", reloaded).runner_status().policy["registration"], "registered")
        for path in self.directory.rglob("*"):
            if path.is_file():
                self.assertNotIn(fields["token"].encode(), path.read_bytes())
                self.assertNotIn(b"reject-sample-runner-token", path.read_bytes())
        host_registration.assert_not_called()

    def test_http_development_rejects_runner_registration_with_forged_https(self) -> None:
        self.serve("empty")
        self.assertEqual(self.request(RUNNER_REGISTRATION_ENDPOINT, {
            "csrf": self.state.csrf_token, "token": "sample-runner-registration-token",
        }, headers={"X-Forwarded-Proto": "https", "X-Basaltwater-User": "operator"})[0], 403)
        self.assertEqual(self.scenario.runner_status().policy["registration"], "pending")

    def test_personal_repositories_register_in_sequence_without_host_operations(self) -> None:
        host = self.stack.enter_context(patch.object(panel, "submit_registration", side_effect=AssertionError("Host socket")))
        self.serve("full")
        # Seed ownership-checked inbox/task files as the real test account;
        # only the subsequent HTTPS registration flow needs a simulated UID.
        self.stack.enter_context(patch.object(panel.os, "geteuid", return_value=1000))
        self.settings["https"] = True
        self.state.manifest["panel_url"] = "https://127.0.0.1/"
        fields = {"csrf": self.state.csrf_token, "token": "sample-runner-registration-token"}
        for repository in ("example/second-project", "example/third-project"):
            page = self.request("/github-runner?load=1")[2]
            self.assertIn(repository + "/settings/actions/runners/new", page)
            self.assertEqual(page.count('name="token"'), 1)
            self.assertEqual(self.request(RUNNER_REGISTRATION_ENDPOINT, fields)[0], 303)
        self.assertNotIn('name="token"', self.request("/github-runner?load=1")[2])
        with ExitStack() as reloaded:
            status = Scenario(self.state, "full", reloaded).runner_status()
            self.assertTrue(all(item.policy["registration"] == "registered" for item in status.instances))
        self.assertNotIn(fields["token"], self.scenario.path.read_text())
        host.assert_not_called()

    def test_degraded_scenario_exposes_failures_and_simulates_failed_runs(self) -> None:
        self.serve("degraded")
        self.assertIn("94% used", self.request("/")[2])
        self.assertIn("Synthetic journal access restricted", self.request("/logs?load=1")[2])
        task = self.state.agent_tasks.snapshot()["tasks"][0]
        self.state.agent_tasks.action(task["id"], "run")
        self.state.agent_tasks.tick()
        self.assertEqual(self.state.agent_tasks.snapshot()["runs"][-1]["status"], "failed")

    def test_extra_watch_files_detect_change_and_deletion(self) -> None:
        watched = self.directory / "extra.css"
        watched.write_text("initial")
        before = panel_dev.source_snapshot([watched])
        watched.write_text("changed content")
        self.assertNotEqual(before, panel_dev.source_snapshot([watched]))
        watched.unlink()
        self.assertNotIn(str(watched), panel_dev.source_snapshot([watched]))

    def test_unsafe_state_directories_are_rejected(self) -> None:
        linked = self.directory / "linked"
        linked.symlink_to(self.directory, target_is_directory=True)
        with self.assertRaises(ValueError):
            panel_dev.private_directory(linked)
        public = self.directory / "public"
        public.mkdir(mode=0o755)
        public.chmod(0o755)
        with self.assertRaises(ValueError):
            panel_dev.private_directory(public)


if __name__ == "__main__":
    unittest.main()
