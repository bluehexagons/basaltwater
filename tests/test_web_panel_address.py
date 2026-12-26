"""Panel links stay on an address the visitor can reach."""

from __future__ import annotations

import unittest

from common.service_tools.web_panel_address import VISITED_HOST, on_host, reachable_services
from common.web_panel_steps import build_web_panel_manifest
from lib.config import SetupConfig

MANIFEST = {"identities": ["vm.example.test", "192.0.2.10", "fd7a:115c:a1e0::2", "vm.mesh.example.com"]}


class PanelAddressTests(unittest.TestCase):
    def _visit(self, host: str | None) -> None:
        token = VISITED_HOST.set(host)
        self.addCleanup(VISITED_HOST.reset, token)

    def test_links_move_only_to_this_machines_other_names(self) -> None:
        url = "https://vm.example.test:8443/path?view=1#part"
        for host, expected in (
            ("vm.mesh.example.com", "https://vm.mesh.example.com:8443/path?view=1#part"),
            ("fd7a:115c:a1e0::2", "https://[fd7a:115c:a1e0::2]:8443/path?view=1#part"),
            ("other.example.com", url), ("localhost", url), ("127.0.0.1", url), (None, url),
        ):
            with self.subTest(host=host):
                self.assertEqual(on_host(url, host, MANIFEST), expected)
        self.assertEqual(on_host("https://vm.example.test/", "vm.mesh.example.com", MANIFEST), "https://vm.mesh.example.com/")
        self.assertEqual(on_host(url, "vm.mesh.example.com", {}), url)

    def test_services_elsewhere_and_host_only_ports_keep_their_links(self) -> None:
        services = [
            {"label": "Site", "url": "https://192.0.2.10:8444/"},
            {"label": "Host only", "url": "https://vm.example.test:8445/", "access_scope": "host"},
            {"label": "Elsewhere", "url": "https://nas.example.test/"},
        ]
        self._visit("vm.mesh.example.com")
        self.assertEqual([record["url"] for record in reachable_services(services, MANIFEST)],
                         ["https://vm.mesh.example.com:8444/", "https://vm.example.test:8445/", "https://nas.example.test/"])
        self.assertEqual(services[0]["url"], "https://192.0.2.10:8444/", "The shared reading must stay as it was")
        self._visit(None)
        self.assertEqual(reachable_services(services, MANIFEST), services)

    def test_manifest_names_the_tailscale_address_only_when_the_certificate_covers_it(self) -> None:
        config = SetupConfig("vm.example.test", "agent", "server_dev", web_panel_port=443, enable_ssl=True)
        name = "vm.mesh.example.com"
        joined = build_web_panel_manifest(config, ["vm.example.test", name], name)
        self.assertEqual(joined["remote_host"], name)
        self.assertIn({"label": "From other networks", "value": f"https://{name}/",
                       "description": "Devices with Tailscale in this machine’s network"}, joined["access"])
        self.assertNotIn("public_name", joined)
        self.assertEqual(name, build_web_panel_manifest(config, ["vm.example.test", name], name, name)["public_name"])
        for identities, remote in ((["vm.example.test"], name), (["vm.example.test"], None)):
            manifest = build_web_panel_manifest(config, identities, remote)
            self.assertNotIn("remote_host", manifest)
            self.assertNotIn("From other networks", str(manifest["access"]))


if __name__ == "__main__":
    unittest.main()
