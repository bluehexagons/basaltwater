"""The main panel can issue native device links with just its own HTTPS login."""

from __future__ import annotations

from email.message import Message
from http import HTTPStatus
from io import BytesIO
import json
import re
import socket
import struct
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from common.service_tools import web_panel_service as panel
from common.service_tools import web_panel_t3 as t3
from common.service_tools.web_panel_features import PanelFeatures


class PanelT3PairingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = self.enterContext(tempfile.TemporaryDirectory())
        self.state = panel.WebPanelState({
            "system_type": "server_dev", "host": "vm.example.test", "username": "agent",
            "panel_url": "https://panel.example.test/", "features": {}, "services": [],
        }, agent_home=self.home)
        self.addCleanup(self.state.agent_tasks.close)
        self.features = self.enterContext(patch.object(self.state, "features", return_value=PanelFeatures(t3=True)))
        self.route = {"application": "t3code", "url": "https://coding.example.test:8457/",
                      "description": "live", "upstream": "http://127.0.0.1:3773", "label": "Coding"}
        self.discover = self.enterContext(patch.object(panel, "discover_basaltwater_web_services", return_value=[self.route]))
        self.enterContext(patch.object(panel.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=33)))
        self.url = self.route["url"] + "pair#token=fixture-secret"
        self.result = {"pairUrl": self.url, "expiresAt": "2030-01-01T00:00:00Z"}
        self.native = self.enterContext(patch(
            "common.service_tools.device_pairing_service.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, json.dumps(self.result), ""),
        ))

    def request(self, method, *, fields=None, proto="https", user="agent", uid=33,
                family=socket.AF_UNIX, path=None, content_type="application/x-www-form-urlencoded"):
        handler = object.__new__(panel.WebPanelHandler)
        handler.state = self.state
        handler.command = method
        handler.path = path or (t3.PAIRING_PAGE if method == "GET" else t3.PAIRING_ACTION)
        handler.request = SimpleNamespace(family=family, getsockopt=Mock(return_value=struct.pack("3i", 42, uid, uid)))
        handler.headers = Message()
        handler.headers["Host"] = "panel.example.test"
        handler.headers["X-Forwarded-Host"] = "ignored.example.test"
        handler.headers["X-Forwarded-Proto"] = proto
        handler.headers["X-Basaltwater-User"] = user
        if method == "POST":
            body = urlencode(fields, doseq=True).encode()
            handler.headers["Content-Length"] = str(len(body))
            handler.headers["Content-Type"] = content_type
            handler.rfile = BytesIO(body)
        handler.requestline = f"{method} {handler.path} HTTP/1.1"
        handler.request_version = "HTTP/1.1"
        handler.wfile = BytesIO()
        handler.log_message = Mock()
        getattr(handler, "do_" + method)()
        return handler.wfile.getvalue().decode()

    def form(self, device="browser"):
        response = self.request("GET")
        self.assertIn("200 OK", response)
        self.assertIn("Pair this browser", response)
        self.assertIn("Pair another device", response)
        nonce = re.search(r'name="nonce" value="([^"]+)"', response)
        self.assertIsNotNone(nonce)
        return {"nonce": nonce[1], "csrf": self.state.csrf_token, "device": device}

    def test_browser_and_app_flow_use_the_managed_t3_origin_and_one_time_forms(self):
        fields = self.form()
        self.native.assert_not_called()
        response = self.request("POST", fields=fields)
        self.assertIn("200 OK", response)
        self.assertIn("Cache-Control: no-store", response)
        self.assertIn("Referrer-Policy: no-referrer", response)
        self.assertNotIn("Location:", response)
        self.assertIn(f'href="{self.url}" rel="noreferrer"', response)
        self.assertIn("Open and pair T3 Code", response)
        self.assertNotIn("ignored.example.test", response)
        self.native.assert_called_once()
        self.assertEqual(self.native.call_args.args[0], [
            f"{self.home}/.local/bin/t3code-pair", "--json", "--base-url", self.route["url"],
        ])
        self.assertIn("403 Forbidden", self.request("POST", fields=fields))
        self.native.assert_called_once()
        response = self.request("POST", fields=self.form("other"))
        self.assertIn(f'rows="3" readonly>{self.url}</textarea>', response)
        self.assertNotIn("Open and pair T3 Code", response)

    def test_only_configured_https_operator_can_issue_a_link(self):
        fields = self.form()
        for kwargs in ({"user": "other"}, {"proto": "http"}, {"uid": 1000}, {"family": socket.AF_INET}):
            with self.subTest(kwargs=kwargs):
                self.assertIn("403 Forbidden", self.request("GET", **kwargs))
                self.assertIn("403 Forbidden", self.request("POST", fields=fields, **kwargs))
        self.assertIn("403 Forbidden", self.request("POST", fields={**fields, "csrf": "incorrect"}))
        self.assertIn("400 Bad Request", self.request("POST", fields=fields, content_type="text/plain"))
        self.assertIn("400 Bad Request", self.request("POST", fields={**fields, "device": ["browser", "other"]}))
        self.features.return_value = PanelFeatures()
        self.assertIn("404 Not Found", self.request("GET"))
        self.assertIn("404 Not Found", self.request("POST", fields=fields))
        self.native.assert_not_called()

    def test_unavailable_route_and_rate_limit_prevent_issuance(self):
        self.discover.return_value = [self.route, {**self.route, "url": "https://ambiguous.example.test/"}]
        response = self.request("GET")
        self.assertIn("managed T3 HTTPS route is unavailable", response)
        self.assertIn("t3 connect --for you@example.com", response)
        self.assertIn("t3 connect request status", response)
        self.assertIn("t3 connect unlink", response)
        self.assertNotIn(self.route["url"], response)
        self.assertNotIn('name="nonce"', response)
        fields = {"nonce": self.state.t3_pairing.new_nonce(), "csrf": self.state.csrf_token, "device": "other"}
        self.assertIn("503 Service Unavailable", self.request("POST", fields=fields))
        self.state.status_cache = panel.status_model.StatusCache()
        self.discover.return_value = [self.route]
        with patch.object(self.state.t3_pairing, "allow_request", return_value=False):
            response = self.request("POST", fields=self.form())
        self.assertIn("429 Too Many Requests", response)
        self.assertIn("Retry-After: 60", response)
        self.native.assert_not_called()

    def test_unexpected_native_url_is_rejected_without_exposing_output(self):
        self.native.return_value.stdout = json.dumps({**self.result, "pairUrl": "https://other.example.test/pair#token=secret"})
        response = self.request("POST", fields=self.form())
        self.assertIn("502 Bad Gateway", response)
        self.assertIn("Could not create a pairing link", response)
        self.assertNotIn("other.example.test", response)
        self.assertNotIn("token=", response)

    def test_workspace_links_to_panel_pairing_only_on_https(self):
        self.assertIn(f'href="{t3.PAIRING_PAGE}"', t3.render_workspace(self.state))
        self.state.manifest["panel_url"] = "http://panel.example.test/"
        self.assertNotIn(f'href="{t3.PAIRING_PAGE}"', t3.render_workspace(self.state))
        self.assertIn(f"{HTTPStatus.FORBIDDEN} Forbidden", self.request("GET"))
