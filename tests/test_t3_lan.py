"""Check Debian LAN enrollment through the two managed TLS forwards and Basic Auth."""

from __future__ import annotations

import base64
import http.client
import re
import socket
import ssl
import subprocess
import threading
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from common import t3code_steps
from common.service_tools import basaltwater_web, device_pairing_service as pairing
from lib.config import SetupConfig
from tests import nginx_fixture


class TestT3Lan(nginx_fixture.NginxServingCase):
    @classmethod
    def site_config(cls) -> str:
        cls.portal_port, broker_port = nginx_fixture.free_ports(2)
        cls.origin = f"https://example.com:{cls.https_port}"
        cls.state = pairing.PairingState({"t3code": {
            "label": "T3 Code", "identities": ["example.com"], "host_only": False,
            "public_port": cls.http_port, "https_public_port": cls.https_port,
        }})
        path = str(cls.root / "pairing.sock")
        broker = pairing.ThreadingUnixServer(path, cls.state)
        thread = threading.Thread(target=broker.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(broker.server_close)
        cls.addClassCleanup(thread.join, 5)
        cls.addClassCleanup(broker.shutdown)
        password = subprocess.run([nginx_fixture.OPENSSL, "passwd", "-6", "-stdin"], input="fixture\n",
                                  capture_output=True, text=True, check=True, timeout=5).stdout
        cls.write({"htpasswd": "operator:" + password})
        with patch.multiple(t3code_steps, DEVICE_PAIRING_AUTH_FILE=str(cls.root / "htpasswd"),
                            DEVICE_PAIRING_AUTH_FAILURE_LOG=str(cls.root / "failures.log"),
                            DEVICE_PAIRING_SOCKET=path):
            portal = t3code_steps._pairing_nginx_config("127.0.0.1", broker_port)
        routes = [
            {"listen": listen, "name": name, "owner": "agent", "profile": "general",
             "target_host": "127.0.0.1", "target_port": port}
            for name, listen, port in (("t3code", cls.https_port, cls.http_port),
                                       ("t3code-pairing", cls.portal_port, broker_port))
        ]
        config = SetupConfig(
            "192.168.50.10", "agent", "agent_vm_lite", agent_tools=["codex"],
            web_interfaces=["t3code"], web_interface_lan=True, device_pairing_providers=["t3code"],
        )
        sources = config.effective_web_interface_sources()
        forward = basaltwater_web.render_forward_nginx(routes, {
            "certificate": "/cert", "certificate_key": "/key", "access_sources": [],
            "route_access_sources": {route["name"]: sources for route in routes},
            "upstream_access_sources": {str(route["target_port"]): sources for route in routes},
        })
        # Keep both sockets on loopback. The fixture supplies the simulated client
        # address at the transport layer so the production allow/deny rules run.
        forward = re.sub(r"listen (\d+) ssl;", r"listen 127.0.0.1:\1 ssl proxy_protocol;", forward)
        forward = forward.replace("set_real_ip_from unix:;", "set_real_ip_from 127.0.0.1; real_ip_header proxy_protocol;")
        upstream = f'''server {{
            listen 127.0.0.1:{cls.http_port};
            location / {{ return 200 "$http_x_forwarded_proto://$http_host $http_upgrade"; }}
        }}'''
        return portal + forward + upstream

    def request(self, port, path, *, client="192.168.50.42", login=False, form=None, upgrade=False):
        context = ssl.create_default_context(cafile=self.root / "cert.pem")
        headers = {"Host": f"example.com:{port}"}
        if login:
            headers["Authorization"] = "Basic " + base64.b64encode(b"operator:fixture").decode()
        if upgrade:
            headers["Upgrade"] = "websocket"
        if form:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            headers["Cookie"] = "basaltwater_pairing_nonce=" + form["nonce"]
        connection = http.client.HTTPConnection("example.com", port, timeout=5)
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
                raw.sendall(f"PROXY TCP4 {client} 192.168.50.10 50000 {port}\r\n".encode())
                connection.sock = context.wrap_socket(raw, server_hostname="example.com")
                connection.request("POST" if form else "GET", path, urlencode(form) if form else None, headers)
                response = connection.getresponse()
                return response.status, response.headers, response.read().decode()
        finally:
            connection.close()

    def test_only_allowed_clients_reach_the_workspace_and_authenticated_portal(self):
        for port in (self.https_port, self.portal_port):
            self.assertEqual(self.request(port, "/", client="192.168.51.42")[0], 403)
        self.assertEqual(self.request(self.portal_port, "/devices", client="192.168.50.43")[0], 401)
        status, _, body = self.request(self.https_port, "/", upgrade=True)
        self.assertEqual((status, body), (200, self.origin + " websocket"))

    def test_browser_and_app_use_the_primary_tls_origin(self):
        for intent, entry in (("open", "/"), ("other", "/devices")):
            with self.subTest(intent=intent):
                status, headers, page = self.request(self.portal_port, entry, login=True)
                self.assertEqual(status, 200)
                self.assertIn("Secure", headers["Set-Cookie"])
                self.assertIn(f'name="intent" value="{intent}"', page)
                nonce = re.search(r'name="nonce" value="([^"]+)"', page)[1]
                self.assertIn("basaltwater_pairing_nonce=" + nonce, headers["Set-Cookie"])
                url = self.origin + "/pair#token=fixture-only"
                with patch.object(self.state, "issue", return_value=(url, "soon")) as issue:
                    status, headers, body = self.request(self.portal_port, "/pair/t3code", login=True,
                                                         form={"nonce": nonce, "intent": intent})
                issue.assert_called_once_with("t3code", self.origin)
                self.assertIn("no-store", headers.get_all("Cache-Control"))
                self.assertEqual(headers["Referrer-Policy"], "no-referrer")
                if intent == "open":
                    self.assertEqual((status, headers["Location"]), (303, url))
                else:
                    self.assertEqual(status, 200)
                    self.assertIn(f'readonly>{url}</textarea>', body)
                    self.assertNotIn(f'href="{url}"', body)
                    deep_link = re.search(r'href="(t3code://[^"]+)"', body)[1]
                    self.assertEqual(parse_qs(urlsplit(deep_link).query), {"pairingUrl": [url]})
