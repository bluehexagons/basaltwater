"""Exercise VM-local renewal with real certificates and temporary listeners."""

from __future__ import annotations

from contextlib import nullcontext
import os
from pathlib import Path
import shutil
import socketserver
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from common import godot_web_steps as web, web_certificate_steps as steps, web_panel_steps as panel
from common.service_tools import basaltwater_web as gateway, web_certificate_renewal as renewal
from lib import nginx_config
from lib.config import SetupConfig
from plugins.post_setup import build_post_setup_steps


class TestScheduling(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for module, prefix in ((web, "GODOT_WEB_NGINX"), (panel, "WEB_PANEL_NGINX"), (gateway, "FORWARD_NGINX")):
            site = self.root / prefix
            self.enterContext(patch.multiple(module, **{prefix + "_SITE": str(site), prefix + "_LINK": str(site) + ".link"}))

    def test_enabled_servers_choose_the_local_pair_only(self):
        public = {"name": "panel.example.test", "certificate": "/public.crt", "certificate_key": "/public.key"}
        Path(web.GODOT_WEB_NGINX_SITE).write_text(web.render_nginx_config(web.GODOT_WEB_CERT, web.GODOT_WEB_KEY))
        Path(panel.WEB_PANEL_NGINX_SITE).write_text(panel.render_web_panel_nginx(
            ["localhost", public["name"]], 443, cert_path=web.GODOT_WEB_CERT, key_path=web.GODOT_WEB_KEY,
            public_name=public,
        ))
        routes = [{"name": "demo", "owner": "example", "profile": "web", "target_host": "127.0.0.1",
                   "listen": port, "target_port": 8000} for port in (8444, 8446)]
        Path(gateway.FORWARD_NGINX_SITE).write_text(gateway.render_forward_nginx(routes, {
            "access_sources": [], "certificate": web.GODOT_WEB_CERT, "certificate_key": web.GODOT_WEB_KEY,
            "public_name": public,
        }))
        self.assertEqual(steps.managed_https_ports(), [])
        for site in self.root.iterdir():
            if not site.is_symlink():
                os.symlink(site, str(site) + ".link")
        self.assertEqual(steps.managed_https_ports(), [443, 8443, 8444, 8446])
        Path(panel.WEB_PANEL_NGINX_SITE).write_text(panel.render_web_panel_nginx(
            ["localhost"], 443, cert_path="/public.crt", key_path="/public.key",
        ))
        Path(gateway.FORWARD_NGINX_LINK).unlink()
        self.assertEqual(steps.managed_https_ports(), [8443])
        Path(web.GODOT_WEB_NGINX_LINK).unlink()
        os.symlink(panel.WEB_PANEL_NGINX_SITE, web.GODOT_WEB_NGINX_LINK)
        self.assertEqual(steps.managed_https_ports(), [])

    def test_setup_schedules_and_removes_timer_as_listeners_change(self):
        config = SetupConfig("192.0.2.1", "example", "server_lite", web_panel_port=443, enable_ssl=True,
                             machine_type="vm")
        self.assertIn(steps.configure_web_certificate_renewal, [step for _, step in build_post_setup_steps(config, None)])
        with patch.object(steps, "managed_https_ports", return_value=[443]) as ports, \
                patch.object(steps, "configure_maintenance_timer", return_value=True) as timer, \
                patch.object(steps, "snapshot_unit_file", return_value=None) as snapshot, \
                patch.object(steps, "remove_units") as remove:
            steps.configure_web_certificate_renewal(config)
            self.assertEqual(timer.call_args.kwargs["schedule"], "daily")
            self.assertTrue(timer.call_args.kwargs["isolated_python"])
            ports.return_value = []
            steps.configure_web_certificate_renewal(config)
            remove.assert_not_called()
            snapshot.return_value = object()
            steps.configure_web_certificate_renewal(config)
            remove.assert_called_once_with((steps.UNIT + ".timer", steps.UNIT + ".service"))
            timer.assert_called_once()

    def test_busy_or_unfinished_setup_blocks_renewal(self):
        with patch.object(renewal, "maintenance_lock", return_value=nullcontext(False)), \
                patch.object(renewal, "managed_https_ports") as ports:
            with self.assertRaisesRegex(RuntimeError, "busy"):
                renewal.renew()
            ports.assert_not_called()
        with patch.object(renewal, "maintenance_lock", return_value=nullcontext(True)), \
                patch.object(renewal, "PERSISTENT_STATE_DIR", str(self.root)), \
                patch.object(renewal, "managed_https_ports") as ports:
            (self.root / "setup-operation.json").write_text("{}")
            with self.assertRaisesRegex(ValueError, "operation marker"):
                renewal.renew()
            ports.assert_not_called()


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL required")
class TestLocalRenewal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.fixture = Path(tmp.name)
        cls.names = web.identities_for_config("192.0.2.38", "example.test")
        (cls.fixture / "extensions.cnf").write_text(web._openssl_extensions(cls.names))
        for command in (
            ["req", "-new", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "500",
             "-subj", "/CN=Example CA", "-addext", "basicConstraints=critical,CA:TRUE",
             "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-out", "ca.crt", "-keyout", "ca.key"],
            ["req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=Example",
             "-out", "request.csr", "-keyout", "server.key"],
            ["x509", "-req", "-in", "request.csr", "-CA", "ca.crt", "-CAkey", "ca.key",
             "-set_serial", "1", "-days", "3", "-extfile", "extensions.cnf", "-extensions", "server_cert",
             "-out", "server.crt"],
        ):
            subprocess.run(["openssl", *command], cwd=cls.fixture, check=True, capture_output=True)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / "pki"
        self.directory.mkdir(mode=0o700)
        paths = {"GODOT_WEB_PKI_DIR": str(self.directory)}
        for name, suffix in (("ca.crt", "CA_CERT"), ("ca.key", "CA_KEY"), ("server.crt", "CERT"), ("server.key", "KEY")):
            paths["GODOT_WEB_" + suffix] = shutil.copy(str(self.fixture / name), str(self.directory / name))
            (self.directory / name).chmod(0o600 if name.endswith(".key") else 0o644)
        self.download = self.directory.parent / "basaltwater-ca.crt"
        self.trusted = self.directory.parent / "trusted.crt"
        paths["GODOT_WEB_CA_DOWNLOAD"] = str(self.download)
        paths["GODOT_WEB_TRUST_CERT"] = str(self.trusted)
        for copy in (self.download, self.trusted):
            copy.write_bytes((self.fixture / "ca.crt").read_bytes())
        self.enterContext(patch.multiple(web, **paths))
        self.original = self._contents()

    def _contents(self):
        return {file.name: file.read_bytes() for file in self.directory.iterdir()}

    def test_renewal_reloads_once_and_confirms_served_leaf_with_original_ca(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(web.GODOT_WEB_CERT, web.GODOT_WEB_KEY)
        with socketserver.TCPServer(("127.0.0.1", 0), socketserver.BaseRequestHandler) as server:
            server.socket = context.wrap_socket(server.socket, server_side=True)
            thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
            thread.start()
            ports = [server.server_address[1]]
            try:
                def reload_nginx():
                    self.assertFalse(renewal._serving(ports))
                    context.load_cert_chain(web.GODOT_WEB_CERT, web.GODOT_WEB_KEY)

                with patch.object(renewal, "_reload", side_effect=reload_nginx) as reload:
                    self.assertIn("Renewed", renewal._renew(ports))
                    self.assertIn("current", renewal._renew(ports))
                    reload.assert_called_once()
            finally:
                server.shutdown()
                thread.join()
        current = self._contents()
        for name in ("ca.crt", "ca.key"):
            self.assertEqual(current[name], self.original[name])
        for name in ("server.crt", "server.key"):
            self.assertNotEqual(current[name], self.original[name])
        self.assertTrue(web._certificate_is_usable(web.GODOT_WEB_CERT, web.GODOT_WEB_KEY, self.names))
        self.assertEqual(list(self.directory.parent.glob(".web-renewal-*")), [])

    def test_setup_publishes_atomically_and_can_repair_an_incomplete_pair(self):
        with patch.object(web, "exchange_paths", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "atomically"):
                web._ensure_local_server_certificate(self.names)
        self.assertEqual(self._contents(), self.original)
        self.assertEqual(list(self.directory.parent.glob(".web-renewal-*")), [])
        Path(web.GODOT_WEB_KEY).unlink()
        self.assertTrue(web._ensure_local_server_certificate(self.names))
        self.assertFalse(web._ensure_local_server_certificate(self.names))
        for name in ("ca.crt", "ca.key"):
            self.assertEqual(self._contents()[name], self.original[name])

    def test_setup_never_replaces_a_lost_ca_with_an_existing_trust_installation(self):
        for path in self.directory.iterdir():
            path.unlink()
        with self.assertRaisesRegex(RuntimeError, "CA is missing"):
            web._ensure_local_ca()
        self.assertEqual(self._contents(), {})

    def test_initial_ca_publication_is_all_or_nothing_and_reusable(self):
        for path in self.directory.iterdir():
            path.unlink()
        self.download.unlink()
        self.trusted.unlink()
        with patch.object(web, "fsync_tree", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                web._ensure_local_ca()
        self.assertEqual(self._contents(), {})
        self.assertEqual(list(self.directory.parent.glob(".web-ca-*")), [])
        self.assertTrue(web._ensure_local_ca())
        self.assertFalse(web._ensure_local_ca())
        self.assertEqual(set(self._contents()), {"ca.crt", "ca.key"})
        self.assertTrue(web._ensure_local_server_certificate(self.names))
        self.assertFalse(web._ensure_local_server_certificate(self.names))

    def test_timer_can_rebuild_a_missing_server_key_only_with_the_signed_names(self):
        Path(web.GODOT_WEB_KEY).unlink()
        with patch.object(renewal, "_activate") as activate, patch.object(renewal, "_reload") as reload:
            activate.side_effect = RuntimeError("activation failed")
            with self.assertRaisesRegex(RuntimeError, "activation failed"):
                renewal._renew([443])
            self.assertFalse(Path(web.GODOT_WEB_KEY).exists())
            self.assertEqual(Path(web.GODOT_WEB_CERT).read_bytes(), self.original["server.crt"])
            reload.assert_not_called()
            activate.side_effect = None
            self.assertIn("Renewed", renewal._renew([443]))
            self.assertTrue(web._certificate_is_usable(web.GODOT_WEB_CERT, web.GODOT_WEB_KEY, self.names))
            self.assertEqual(self.trusted.read_bytes(), Path(web.GODOT_WEB_CA_CERT).read_bytes())
            Path(web.GODOT_WEB_CERT).unlink()
            with self.assertRaisesRegex(RuntimeError, "Incomplete"):
                renewal._renew([443])
            self.assertEqual(activate.call_count, 2)

    def test_restore_missing_download_only_with_confirmed_ca_and_never_overwrite(self):
        self.download.unlink()
        with patch.object(web, "_CERTIFICATE_RENEWAL_SECONDS", 0), \
                patch.object(renewal, "_serving", return_value=True), \
                patch.object(renewal, "_reload") as reload:
            renewal._renew([443])
            self.assertEqual(self.download.read_bytes(), self.original["ca.crt"])
            self.assertEqual(self.download.stat().st_mode & 0o777, 0o644)
            self.download.write_bytes(b"different")
            with self.assertRaisesRegex(RuntimeError, "differs"):
                renewal._renew([443])
            self.assertEqual(self.download.read_bytes(), b"different")
            self.download.unlink()
            self.trusted.write_bytes(b"different")
            with self.assertRaisesRegex(RuntimeError, "Cannot confirm"):
                renewal._renew([443])
            self.assertFalse(self.download.exists())
            reload.assert_not_called()
        self.assertEqual(self._contents(), self.original)

    def test_interrupted_activation_restores_the_original_pair(self):
        with patch.object(renewal, "_activate", side_effect=KeyboardInterrupt), \
                patch.object(renewal, "_reload") as reload:
            with self.assertRaises(KeyboardInterrupt):
                renewal._renew([443])
            reload.assert_called_once()
        self.assertEqual(self._contents(), self.original)

    def test_unconfirmed_activation_restores_old_pair_and_reloads(self):
        with patch.object(renewal, "_reload") as reload, \
                patch.object(renewal, "_serving", return_value=False), \
                patch.object(renewal, "time") as clock:
            clock.monotonic.side_effect = [0, 20]
            with self.assertRaisesRegex(RuntimeError, "did not serve"):
                renewal._renew([443])
            self.assertEqual(reload.call_count, 2)
        self.assertEqual(self._contents(), self.original)

    def test_reload_failure_restores_the_previous_files_before_retrying(self):
        def reload_nginx():
            if self._contents() != self.original:
                raise RuntimeError("Reload failed")

        with patch.object(renewal, "_reload", side_effect=reload_nginx) as reload:
            with self.assertRaisesRegex(RuntimeError, "Reload failed"):
                renewal._renew([443])
            self.assertEqual(reload.call_count, 2)
        self.assertEqual(self._contents(), self.original)

    def test_missed_reload_recovers_without_another_key_change(self):
        with patch.object(web, "_CERTIFICATE_RENEWAL_SECONDS", 0), \
                patch.object(renewal, "_serving", side_effect=[False, True]), \
                patch.object(renewal, "_reload") as reload:
            self.assertIn("Reloaded", renewal._renew([443]))
            reload.assert_called_once()
        self.assertEqual(self._contents(), self.original)

    def test_wrong_issuer_or_unsafe_files_never_replace_the_leaf(self):
        with patch.object(renewal, "_reload") as reload:
            ca = Path(web.GODOT_WEB_CA_CERT)
            ca.write_bytes(self.original["server.crt"])
            with self.assertRaises(RuntimeError):
                renewal._renew([443])
            ca.write_bytes(self.original["ca.crt"])
            Path(web.GODOT_WEB_KEY).unlink()
            os.symlink(self.fixture / "server.key", web.GODOT_WEB_KEY)
            with self.assertRaisesRegex(RuntimeError, "Unsafe"):
                renewal._renew([443])
            reload.assert_not_called()
        self.assertEqual(self._contents(), self.original)


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL required")
class TestDirectSelfSignedRenewal(unittest.TestCase):
    def test_expiring_leaf_keeps_its_private_key_and_is_replaced_only_after_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            cert = Path(tmp) / "listener.crt"
            key = Path(tmp) / "listener.key"
            subprocess.run([
                "openssl", "req", "-x509", "-days", "2", "-nodes", "-newkey", "rsa:2048", "-subj", "/CN=localhost",
                "-addext", "subjectAltName=DNS:localhost", "-keyout", key, "-out", cert,
            ], check=True, capture_output=True)
            original, private = cert.read_bytes(), key.read_bytes()
            with patch.object(nginx_config, "_self_signed_cert_path", return_value=(str(cert), str(key))):
                with patch.object(nginx_config, "certificate_is_usable", return_value=False):
                    with self.assertRaisesRegex(RuntimeError, "failed validation"):
                        nginx_config.generate_self_signed_cert("localhost")
                self.assertEqual(cert.read_bytes(), original)
                nginx_config.generate_self_signed_cert("localhost", ["127.0.0.1"])
                self.assertNotEqual(cert.read_bytes(), original)
                self.assertEqual(key.read_bytes(), private)
                self.assertTrue(nginx_config.certificate_is_usable(str(cert), str(key), ["localhost", "127.0.0.1"]))
                current = cert.read_bytes()
                nginx_config.generate_self_signed_cert("localhost")
                self.assertEqual(cert.read_bytes(), current)
                cert.unlink()
                nginx_config.generate_self_signed_cert("localhost")
                self.assertEqual(key.read_bytes(), private)
                self.assertTrue(nginx_config.certificate_is_usable(str(cert), str(key), ["localhost"]))
                key.unlink()
                with self.assertRaisesRegex(RuntimeError, "missing self-signed private key"):
                    nginx_config.generate_self_signed_cert("localhost")
                self.assertFalse(key.exists())
