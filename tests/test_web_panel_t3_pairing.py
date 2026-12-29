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
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

from common.service_tools import device_pairing_service as pairing
from common.service_tools import web_panel_service as panel
from common.service_tools import web_panel_t3 as t3
from common.service_tools.web_panel_address import VISITED_HOST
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
        self.running_version = self.enterContext(patch.object(t3, "read_t3_running_version", return_value="0.1.15"))
        self.enterContext(patch.object(panel.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=33)))
        self.url = self.route["url"] + "pair#token=fixture-secret"
        self.result = {"pairUrl": self.url, "expiresAt": "2030-01-01T00:00:00Z"}
        # The native pairing stub returns text. Only the QR test supplies a binary encoder.
        self.enterContext(patch.object(pairing.shutil, "which", return_value=None))
        self.native = self.enterContext(patch(
            "common.service_tools.device_pairing_service.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, json.dumps(self.result), ""),
        ))

    def request(self, method, *, fields=None, proto="https", user="agent", uid=33,
                host="panel.example.test", client_ip="192.0.2.10",
                family=socket.AF_UNIX, path=None, content_type="application/x-www-form-urlencoded"):
        handler = object.__new__(panel.WebPanelHandler)
        handler.state = self.state
        handler.command = method
        handler.path = path or (t3.PAIRING_PAGE if method == "GET" else t3.PAIRING_ACTION)
        handler.request = SimpleNamespace(family=family, getsockopt=Mock(return_value=struct.pack("3i", 42, uid, uid)))
        handler.headers = Message()
        handler.headers["Host"] = host
        handler.headers["X-Real-IP"] = client_ip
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
        with patch.object(panel.BaseHTTPRequestHandler, "parse_request", return_value=True):
            self.assertTrue(handler.parse_request())
        self.addCleanup(VISITED_HOST.set, None)
        getattr(handler, "do_" + method)()
        return handler.wfile.getvalue().decode()

    def form(self, device="browser", **kwargs):
        response = self.request("GET", **kwargs)
        self.assertIn("200 OK", response)
        self.assertIn("Pair this browser", response)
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
            "--expected-upstream", self.route["upstream"],
        ])
        self.running_version.assert_called_with("127.0.0.1", 3773)
        self.assertEqual(self.discover.call_count, 2)
        self.discover.assert_called_with(forwards_only=True)
        self.assertIn("403 Forbidden", self.request("POST", fields=fields))
        self.native.assert_called_once()
        response = self.request("POST", fields=self.form("other"))
        self.assertIn(f'rows="3" readonly>{self.url}</textarea>', response)
        self.assertNotIn("Open and pair T3 Code", response)

    def _join_tailscale(self) -> None:
        self.state.manifest.update(identities=["coding.example.test", "192.0.2.20", "coding.mesh.example.com"],
                                   remote_host="coding.mesh.example.com")

    def _paired_origin(self, device: str, **address: str) -> str:
        self.native.reset_mock()
        with patch.object(self.state.t3_pairing, "allow_request", return_value=True):
            self.request("POST", fields=self.form(device, **address), **address)
        command = self.native.call_args.args[0]
        return command[command.index("--base-url") + 1]

    def test_links_use_the_opened_address_and_only_this_machines_names(self):
        self._join_tailscale()
        for visited, origin in (("coding.mesh.example.com", "https://coding.mesh.example.com:8457/"),
                                ("192.0.2.20", "https://192.0.2.20:8457/"), ("foreign.example.test", self.route["url"]),
                                ("localhost", self.route["url"])):
            for device in ("browser", "other"):
                with self.subTest(visited=visited, device=device):
                    self.assertEqual(self._paired_origin(device, host=visited), origin)

    def test_a_device_can_be_paired_for_other_networks_from_the_lan(self):
        self._join_tailscale()
        page = self.request("GET")
        self.assertIn('value="remote">Pair a device with Tailscale</button>', page)
        self.assertIn("which works everywhere", page)
        self.assertEqual(self._paired_origin("remote"), "https://coding.mesh.example.com:8457/")
        # Someone who already opened the Tailscale name gets that name from the ordinary buttons.
        page = self.request("GET", host="coding.mesh.example.com")
        self.assertNotIn('value="remote"', page)
        self.assertIn("They work on any network", page)

    def test_a_publicly_trusted_name_has_nothing_to_install(self):
        self._join_tailscale()
        self.assertIn("trust its certificate", self.request("GET", host="coding.mesh.example.com"))
        self.state.manifest["public_name"] = "coding.mesh.example.com"
        page = self.request("GET", host="coding.mesh.example.com")
        self.assertIn("There is no certificate to install.", page)
        self.assertNotIn("trust its certificate", page)
        page = self.request("GET", host="192.0.2.20")
        self.assertIn("trust its certificate", page)
        self.assertIn("and needs no certificate installation", page)

    def test_a_phone_can_hand_the_link_to_its_own_app(self):
        page = self.request("POST", fields=self.form("other"))
        link = re.search(r'href="(t3code:[^"]+)"', page)
        self.assertIsNotNone(link)
        parts = urlsplit(link[1])
        self.assertEqual(("t3code", "connections", "/new"), (parts.scheme, parts.netloc, parts.path))
        self.assertEqual({"pairingUrl": [self.url]}, parse_qs(parts.query))
        self.assertNotIn("t3code://", self.request("POST", fields=self.form("browser")))

    def test_a_machine_without_tailscale_offers_no_remote_pairing(self):
        self.assertNotIn("Tailscale", self.request("GET"))
        response = self.request("POST", fields=self.form("remote"))
        self.assertIn("400 Bad Request", response)
        self.native.assert_not_called()

    def test_qr_code_receives_the_link_only_on_standard_input(self):
        drawing = b'<?xml version="1.0"?>\n<svg width="1"><path d="M1,1"/></svg>\n'
        with (patch.object(pairing.shutil, "which", return_value="/usr/bin/qrencode"),
              patch.object(pairing.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, drawing, b"")) as draw):
            # Both modules share subprocess.run; only the drawing is under test here.
            code = pairing._qr_code(self.url)
            self.assertEqual(code, '<svg width="1"><path d="M1,1"/></svg>')
            self.assertEqual(draw.call_args.kwargs["input"], self.url.encode())
            self.assertNotIn("fixture-secret", " ".join(draw.call_args.args[0]))
            for failure in (OSError("missing"), subprocess.CalledProcessError(1, "qrencode"),
                            subprocess.TimeoutExpired("qrencode", 5)):
                draw.side_effect = failure
                self.assertEqual(pairing._qr_code(self.url), "")
            draw.side_effect = None
            draw.return_value = subprocess.CompletedProcess([], 0, b"no drawing", b"")
            self.assertEqual(pairing._qr_code(self.url), "")
        with patch.object(pairing, "_qr_code", return_value="<svg></svg>"):
            page = self.request("POST", fields=self.form("other"))
            self.assertIn('aria-label="QR code of the pairing link"><svg></svg></div>', page)
            self.assertIn(self.url, page)
            self.assertNotIn("<svg></svg>", self.request("POST", fields=self.form("browser")))

    def test_gateway_must_still_reach_t3_on_form_submission(self):
        fields = self.form()
        self.running_version.return_value = None
        response = self.request("POST", fields=fields)
        self.assertIn("503 Service Unavailable", response)
        self.assertNotIn(self.route["url"], response)
        self.native.assert_not_called()

    def test_gateway_route_removed_after_page_load_prevents_issuance(self):
        self.state.web_services()
        fields = self.form()
        self.discover.return_value = []
        self.assertIn("503 Service Unavailable", self.request("POST", fields=fields))
        self.native.assert_not_called()

    def test_host_only_routes_offer_enrollment_only_to_a_loopback_browser(self):
        self.route["access_scope"] = "host"
        local = {"host": "localhost", "client_ip": "::1"}
        for address in ({}, {"host": "localhost"}, {"client_ip": "127.0.0.1"}):
            with self.subTest(address=address):
                response = self.request("GET", **address)
                self.assertIn("T3 HTTPS route is host-only", response)
                self.assertIn("basaltw patch HOST USER --web-interface-lan", response)
                self.assertIn("basaltw patch HOST USER --web-interface-source CLIENT_IP", response)
                self.assertNotIn('name="nonce"', response)
                self.assertNotIn(self.route["url"], response)
                self.assertIn("403 Forbidden", self.request("POST", fields=self.form(**local), **address))
        self.assertIn("Pair this browser", self.request("GET", host="coding.example.test", client_ip="127.0.0.1"))
        response = self.request("GET", **local)
        self.assertNotIn("Pair another device", response)
        fields = self.form(device="other", **local)
        self.assertIn("403 Forbidden", self.request("POST", fields=fields, **local))
        self.native.assert_not_called()
        response = self.request("POST", fields=self.form(**local), **local)
        self.assertIn("200 OK", response)
        self.assertIn(f'href="{self.url}"', response)
        self.native.assert_called_once()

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

    def test_http_workspace_links_to_a_live_https_portal_on_the_vm(self):
        self.state.manifest["panel_url"] = "http://panel.example.test/"
        portal = {**self.route, "application": "t3code-pairing", "url": "https://coding.example.test:8460/"}
        self.discover.return_value = [self.route, portal]
        page = t3.render_workspace(self.state)
        self.assertIn('href="https://coding.example.test:8460/devices"', page)
        self.assertNotIn(t3.PAIRING_PAGE, page)
        self.native.assert_not_called()

    def test_http_workspace_does_not_link_to_an_unusable_pairing_portal(self):
        self.state.manifest["panel_url"] = "http://panel.example.test/"
        portal = {**self.route, "application": "t3code-pairing", "url": "https://coding.example.test:8460/"}
        for override in ({"description": "not responding"}, {"access_scope": "host"},
                         {"url": "https://elsewhere.example.test:8460/"}):
            with self.subTest(override=override):
                with patch.object(self.state, "web_services", return_value=t3.Reading(
                    [self.route, {**portal, **override}], time.time(),
                )):
                    page = t3.render_workspace(self.state)
                self.assertNotIn("8460/devices", page)
                self.assertIn("basaltw agent web pair HOST USER", page)

    def test_workspace_links_to_panel_pairing_only_on_https(self):
        self.assertIn(f'href="{t3.PAIRING_PAGE}"', t3.render_workspace(self.state))
        self.state.manifest["panel_url"] = "http://panel.example.test/"
        self.assertNotIn(f'href="{t3.PAIRING_PAGE}"', t3.render_workspace(self.state))
        self.assertIn(f"{HTTPStatus.FORBIDDEN} Forbidden", self.request("GET"))
