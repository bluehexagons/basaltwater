"""Optional Proxmox panel setup, isolation, and certificate enrollment contracts."""

from __future__ import annotations

import hashlib
import io
import os
import select
import sys
import tempfile
import unittest
import urllib.parse
from contextlib import ExitStack, contextmanager, redirect_stdout
from types import SimpleNamespace
from unittest.mock import DEFAULT, Mock, call, patch

from common import godot_web_steps as tls
from common import proxmox_web_panel_steps as isolation
from common import web_panel_steps as steps
from common.service_tools import web_panel_diagnostics
from common.service_tools import web_panel_service as panel
from common.service_tools import web_panel_tls
from lib.arg_parser import create_setup_argument_parser
from lib.config import SetupConfig
from plugins.proxmox import build_server_proxmox_steps
from tests.unit_fakes import FakeSystemd


def config(**overrides: object) -> SetupConfig:
    return SetupConfig(**{"host": "pve.example.test", "username": "root",
                          "system_type": "server_proxmox", **overrides})


class ProxmoxPanelSetupTest(unittest.TestCase):
    def test_cli_opt_in_and_removal_plans(self) -> None:
        parser = create_setup_argument_parser("test")
        for flags, expected in (([], None), (["--web-panel"], 80),
                                (["--web-panel", "--ssl"], 443),
                                (["--web-panel", "9443", "--ssl"], 9443),
                                (["--no-web-panel"], None)):
            with self.subTest(flags=flags):
                parsed = SetupConfig.from_args(parser.parse_args(["pve.example.test", "root", *flags]),
                                               "server_proxmox")
                self.assertEqual(parsed.web_panel_port, expected)
                plan = build_server_proxmox_steps(parsed)
                self.assertEqual(sum(step is steps.configure_web_panel for _, step in plan), bool(flags))
                self.assertFalse(any("ufw" in step.__name__ for _, step in plan))

    def test_native_ui_port_is_reserved_before_mutations(self) -> None:
        with self.assertRaisesRegex(ValueError, "8006.*reserved"):
            config(web_panel_port=8006)

    def test_manifest_links_to_native_ipv6_ui(self) -> None:
        manifest = steps.build_web_panel_manifest(config(host="2001:db8::5", web_panel_port=9443),
                                                  ["2001:db8::5"])
        self.assertEqual(manifest["services"], [{"label": "Proxmox VE",
                         "url": "https://[2001:db8::5]:8006/",
                         "description": "Native Proxmox host and guest management"}])

    @contextmanager
    def mock_configuration(self):
        account = SimpleNamespace(pw_name="basaltwater-web-panel", pw_gid=991, pw_dir="/nonexistent")
        with ExitStack() as stack:
            mocks = stack.enter_context(patch.multiple(
                steps, _ensure_nginx=DEFAULT, _install_auth_file=DEFAULT,
                _ensure_web_panel_service_account=DEFAULT, _ensure_event_storage=DEFAULT,
                _validate_ingest_token_path=DEFAULT, _install_ingest_token=DEFAULT,
                write_json_atomic=DEFAULT, _configure_audit_exporter=DEFAULT,
                _configure_service=DEFAULT, _write_nginx_site=DEFAULT,
                configure_nginx_auth_failure_ban=DEFAULT, run=DEFAULT,
            ))
            mocks["_install_auth_file"].return_value = (False, None)
            mocks["_ensure_web_panel_service_account"].return_value = account
            mocks["run"].return_value = SimpleNamespace(returncode=0)
            stack.enter_context(patch.object(steps.os, "makedirs"))
            stack.enter_context(patch.object(steps, "is_dry_run", return_value=False))
            stack.enter_context(patch("desktop.guacamole_steps.preflight_units"))
            stack.enter_context(patch("desktop.guacamole_steps.preflight_configuration"))
            stack.enter_context(patch("desktop.guacamole_steps.remove_guacamole"))
            stack.enter_context(patch("web.github_runner_registration_steps.remove_registration_service"))
            stack.enter_context(patch.object(isolation, "preflight_proxmox_panel_nginx"))
            mocks["isolate"] = stack.enter_context(patch.object(isolation, "configure_proxmox_panel_nginx"))
            stack.enter_context(patch.object(isolation, "preflight_proxmox_snapshot"))
            mocks["snapshot"] = stack.enter_context(patch.object(isolation, "configure_proxmox_snapshot"))
            mocks["firewall"] = stack.enter_context(patch(
                "security.proxmox_web_panel_firewall.configure_proxmox_web_panel_firewall"))
            stack.enter_context(patch.object(tls, "discover_local_web_identities", return_value=[]))
            mocks["full_host"] = stack.enter_context(patch.object(tls, "configure_internal_web_host"))
            mocks["certificate"] = stack.enter_context(patch.object(tls, "configure_internal_web_tls",
                return_value=("/etc/basaltwater/internal-web/server.crt", "/etc/basaltwater/internal-web/server.key", True, True)))
            # Never read the CA published on the machine running the tests.
            ca_directory = stack.enter_context(tempfile.TemporaryDirectory())
            mocks["ca_download"] = os.path.join(ca_directory, "basaltwater-ca.crt")
            stack.enter_context(patch.object(tls, "GODOT_WEB_CA_DOWNLOAD", mocks["ca_download"]))
            yield mocks

    def test_ssl_setup_uses_certificate_only_path_and_native_firewall(self) -> None:
        selected = config(web_panel_port=9443, enable_ssl=True)
        with self.mock_configuration() as mocks:
            steps.configure_web_panel(selected)

        mocks["certificate"].assert_called_once()
        mocks["full_host"].assert_not_called()
        mocks["isolate"].assert_called_once()
        mocks["snapshot"].assert_called_once_with(991)
        mocks["firewall"].assert_called_once_with(selected)
        mocks["configure_nginx_auth_failure_ban"].assert_called_once_with(
            "web-panel", steps.WEB_PANEL_AUTH_FAILURE_LOG, port=9443)
        manifest = mocks["write_json_atomic"].call_args.args[1]
        self.assertEqual(manifest["certificate_trust"], {
            "certificate": "/etc/basaltwater/internal-web/server.crt", "local_ca": True})
        self.assertEqual(manifest["panel_url"], "https://pve.example.test:9443/")

    def test_ssl_setup_prints_the_published_ca_fingerprint_for_enrollment(self) -> None:
        certificate = b"-----BEGIN CERTIFICATE-----\nZmljdGlvbmFs\n-----END CERTIFICATE-----\n"
        for local_ca, published in ((True, True), (True, False), (False, True)):
            with self.subTest(local_ca=local_ca, published=published), self.mock_configuration() as mocks:
                mocks["certificate"].return_value = ("/etc/basaltwater/internal-web/server.crt",
                                                     "/etc/basaltwater/internal-web/server.key", local_ca, False)
                if published:
                    with open(mocks["ca_download"], "wb") as handle:
                        handle.write(certificate)
                with redirect_stdout(io.StringIO()) as output:
                    steps.configure_web_panel(config(web_panel_port=9443, enable_ssl=True))
                line = f"  ✓ Web panel CA SHA-256: {hashlib.sha256(certificate).hexdigest()}\n"
                self.assertEqual(line in output.getvalue(), local_ca and published)
                self.assertEqual("Web panel CA SHA-256" in output.getvalue(), local_ca and published)

    def test_certificate_renewal_reloads_an_unchanged_validated_site(self) -> None:
        write_site = steps._write_nginx_site
        selected = config(web_panel_port=9443, enable_ssl=True)
        for changed, reload_fails in ((False, False), (True, False), (True, True)):
            with self.subTest(changed=changed, reload_fails=reload_fails), tempfile.TemporaryDirectory() as temporary:
                with (
                    self.mock_configuration() as mocks,
                    patch.object(steps, "WEB_PANEL_NGINX_SITE", os.path.join(temporary, "panel.conf")),
                    patch.object(steps, "WEB_PANEL_NGINX_LINK", os.path.join(temporary, "enabled.conf")),
                ):
                    mocks["_write_nginx_site"].side_effect = write_site
                    steps.configure_web_panel(selected)
                    mocks["run"].reset_mock()
                    mocks["certificate"].return_value = (
                        "/etc/basaltwater/internal-web/server.crt",
                        "/etc/basaltwater/internal-web/server.key", True, changed,
                    )
                    if reload_fails:
                        mocks["run"].side_effect = [SimpleNamespace(returncode=0), RuntimeError("reload failed")]
                        with self.assertRaisesRegex(RuntimeError, "reload failed"):
                            steps.configure_web_panel(selected)
                    else:
                        steps.configure_web_panel(selected)
                    expected = [call("nginx -t", check=False, capture_output=True)]
                    if changed:
                        expected.append(call("systemctl reload nginx", check=True))
                    self.assertEqual(mocks["run"].call_args_list, expected)

    def test_removal_cleans_owned_proxmox_resources(self) -> None:
        with (
            patch.object(steps, "is_dry_run", return_value=False),
            patch.object(isolation, "preflight_proxmox_panel_nginx"),
            patch.object(isolation, "remove_proxmox_panel_nginx") as dropin,
            patch.object(steps, "remove_web_panel") as remove,
            patch("security.proxmox_web_panel_firewall.remove_proxmox_web_panel_firewall") as firewall,
        ):
            steps.configure_web_panel(config(disable_web_panel=True))
        remove.assert_called_once()
        firewall.assert_called_once()
        dropin.assert_called_once()

    def test_default_and_dry_run_do_not_install_anything(self) -> None:
        with (
            patch.object(steps, "is_dry_run", return_value=False) as dry,
            patch.object(steps, "_ensure_nginx") as install,
            patch.object(steps, "remove_web_panel") as remove,
            patch.object(isolation, "preflight_proxmox_panel_nginx") as preflight,
        ):
            steps.configure_web_panel(config())
            dry.return_value = True
            steps.configure_web_panel(config(web_panel_port=9443, enable_ssl=True))
            steps.configure_web_panel(config(disable_web_panel=True))
        install.assert_not_called()
        remove.assert_not_called()
        preflight.assert_not_called()

    def test_certificate_setup_does_not_install_shared_publishing_or_trust(self) -> None:
        with patch.multiple(tls, _ensure_nginx=DEFAULT, _ensure_managed_directory=DEFAULT,
                            _certificate_for_identities=DEFAULT, _configure_ca_download=DEFAULT,
                            _configure_web_policy=DEFAULT, _configure_web_control_service=DEFAULT,
                            _configure_nginx_site=DEFAULT, _install_chromium_ca_trust=DEFAULT) as mocks:
            mocks["_certificate_for_identities"].return_value = ("/tmp/cert", "/tmp/key", True, False)
            mocks["_configure_ca_download"].return_value = True
            self.assertEqual(tls.configure_internal_web_tls(["pve.example.test"]),
                             ("/tmp/cert", "/tmp/key", True, True))
        for name in ("_configure_web_policy", "_configure_web_control_service",
                     "_configure_nginx_site", "_install_chromium_ca_trust"):
            mocks[name].assert_not_called()

    def test_root_service_is_unprivileged_and_hides_proxmox_secrets(self) -> None:
        account = SimpleNamespace(pw_gid=991, pw_uid=991)
        with tempfile.TemporaryDirectory() as temporary:
            unit = os.path.join(temporary, "basaltwater-web-panel.service")
            sock = os.path.join(temporary, "http.sock")
            with open(sock, "w", encoding="utf-8"):
                pass
            with (
                patch.object(steps, "WEB_PANEL_SERVICE_FILE", unit),
                patch.object(steps, "WEB_PANEL_SOCKET", sock),
                patch.object(steps.pwd, "getpwnam", return_value=account),
                patch.object(steps, "run"),
                patch("lib.unit_transaction.run", side_effect=FakeSystemd(temporary)),
                patch.object(steps, "is_service_active", return_value=True),
            ):
                steps._configure_service(config(web_panel_port=9443), "/root")
            with open(unit, encoding="utf-8") as stream:
                content = stream.read()
        self.assertIn("User=basaltwater-web-panel\n", content)
        self.assertIn("HOME=/nonexistent", content)
        self.assertIn(isolation.PROXMOX_PANEL_INACCESSIBLE_PATHS, content)


class ProxmoxPanelTrustTest(unittest.TestCase):
    def test_trust_discovery_verifies_panel_without_installed_utility(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            ca = os.path.join(temporary, "ca.crt")
            with open(ca, "wb") as stream:
                stream.write(b"public CA fixture")
            manifest = steps.build_web_panel_manifest(config(web_panel_port=9443, enable_ssl=True),
                                                     ["pve.example.test"])
            manifest["certificate_trust"] = {"certificate": "/tmp/server.crt", "local_ca": True}

            def collect(command, **kwargs):
                self.assertEqual(command[0], sys.executable)
                self.assertEqual(os.path.realpath(command[1]), os.path.realpath(web_panel_tls.__file__))
                self.assertEqual(kwargs["timeout"], 10)
                output = io.StringIO()
                with redirect_stdout(output):
                    web_panel_tls.main(command[2:])
                return output.getvalue(), ""

            with (
                patch.object(tls, "GODOT_WEB_CA_DOWNLOAD", ca),
                patch("common.service_tools.basaltwater_web._verify_live_tls") as verify,
                patch.object(panel.shutil, "which", return_value=None),
                patch.object(panel, "_bounded_command", side_effect=collect) as subprocess_json,
            ):
                trust = panel.discover_certificate_trust(manifest)
            verify.assert_called_once_with("pve.example.test", 9443, ca, connect_host="127.0.0.1")
            subprocess_json.assert_called_once()
            self.assertEqual(trust["sha256"], hashlib.sha256(b"public CA fixture").hexdigest())
            self.assertEqual(trust["url"], "https://pve.example.test:9443/basaltwater-ca.crt")
            content = panel._render_certificate_trust(trust)
            self.assertIn("sha256sum " + ca, content)
            self.assertNotIn("basaltwater-web ca", content)

    def test_stalled_dns_is_terminated_by_the_collector_deadline(self) -> None:
        manifest = steps.build_web_panel_manifest(config(web_panel_port=9443, enable_ssl=True),
                                                 ["pve.example.test"])
        manifest["certificate_trust"] = {
            "certificate": "/etc/letsencrypt/live/pve.example.test/fullchain.pem", "local_ca": False,
        }
        bounded_command = panel._bounded_command
        with tempfile.TemporaryDirectory() as temporary:
            entered_dns = os.path.join(temporary, "dns-entered")

            def stalled_collector(command, **kwargs):
                self.assertEqual(kwargs["timeout"], 10)
                ready_r, ready_w = os.pipe()
                open_fds = {ready_r, ready_w}

                def close_fd(fd: int) -> None:
                    if fd in open_fds:
                        open_fds.remove(fd)
                        os.close(fd)

                script = (
                    "import os, runpy, socket, ssl, sys, threading\n"
                    "from unittest.mock import Mock\n"
                    "def stalled_dns(*args, **kwargs):\n"
                    f"    with open({entered_dns!r}, 'w') as marker: marker.write('entered')\n"
                    f"    os.write({ready_w}, b'1')\n"
                    "    threading.Event().wait()\n"
                    "socket.getaddrinfo = stalled_dns\n"
                    "ssl.create_default_context = Mock()\n"
                    f"sys.argv = [{command[1]!r}, *sys.argv[1:]]\n"
                    f"runpy.run_path({command[1]!r}, run_name='__main__')\n"
                )
                real_subprocess = web_panel_diagnostics.subprocess
                real_monotonic = web_panel_diagnostics.time.monotonic
                ready_at: list[float] = []

                def synced_popen(*popen_args, **popen_kwargs):
                    popen_kwargs["pass_fds"] = (*popen_kwargs.get("pass_fds", ()), ready_w)
                    process = real_subprocess.Popen(*popen_args, **popen_kwargs)
                    close_fd(ready_w)
                    try:
                        if select.select([ready_r], [], [], 5.0)[0]:
                            os.read(ready_r, 1)
                    finally:
                        close_fd(ready_r)
                    ready_at.append(real_monotonic())
                    return process

                fake_subprocess = SimpleNamespace(
                    Popen=synced_popen,
                    DEVNULL=real_subprocess.DEVNULL,
                    PIPE=real_subprocess.PIPE,
                    STDOUT=real_subprocess.STDOUT,
                    TimeoutExpired=real_subprocess.TimeoutExpired,
                )
                clock = SimpleNamespace(
                    monotonic=lambda: 0.0 if not ready_at else real_monotonic() - ready_at[0],
                )
                # Start the short test deadline only after the child enters
                # stalled_dns, keeping real selector timeout and kill/wait
                # behavior without flaking on slow process startup.
                kwargs["timeout"] = 0.02
                try:
                    with (
                        patch.object(web_panel_diagnostics, "subprocess", fake_subprocess),
                        patch.object(web_panel_diagnostics, "time", clock),
                    ):
                        return bounded_command([command[0], "-c", script, *command[2:]], **kwargs)
                finally:
                    close_fd(ready_r)
                    close_fd(ready_w)

            with patch.object(panel, "_bounded_command", side_effect=stalled_collector):
                trust = panel.discover_certificate_trust(manifest)
            self.assertTrue(os.path.isfile(entered_dns))
        self.assertEqual(trust["status"], "unknown")
        self.assertIn("sha256sum", trust["host_command"])
        self.assertNotIn("trust-download", panel._render_certificate_trust(trust))

    def test_retained_t3_runtime_cannot_enable_host_only_update_actions(self) -> None:
        manifest = steps.build_web_panel_manifest(
            config(username="agent", web_panel_port=9443, enable_ssl=True,
                   web_interfaces=["t3code"], agent_tools=["codex"]),
            ["pve.example.test"],
        )
        self.assertTrue(manifest["features"]["t3code"])
        with tempfile.TemporaryDirectory() as temporary:
            os.makedirs(os.path.join(temporary, ".t3", "runtime"))
            state = panel.WebPanelState(manifest, agent_home=temporary)
            with (
                patch.object(panel.os.path, "expanduser", return_value=temporary + "/.t3/runtime"),
                patch.object(panel.threading, "Thread") as worker,
            ):
                self.assertFalse(state.features().t3)
                handler = object.__new__(panel.WebPanelHandler)
                handler.state, handler.path = state, "/actions/t3-update"
                body = urllib.parse.urlencode({"csrf": state.csrf_token}).encode()
                handler.headers = {"Content-Length": str(len(body)), "X-Forwarded-Proto": "https"}
                handler.rfile = io.BytesIO(body)
                handler._send = Mock()
                handler.do_POST()
                self.assertEqual(handler._send.call_args.args[0], 404)
            worker.assert_not_called()

    def test_monitoring_profile_does_not_start_installed_tool_workers(self) -> None:
        manifest = steps.build_web_panel_manifest(config(web_panel_port=80), ["pve.example.test"])
        with tempfile.TemporaryDirectory() as temporary:
            state = panel.WebPanelState(manifest, agent_home=temporary)
            with (
                patch.object(panel, "discover_features") as discover,
                patch.object(state.agent_tasks, "start") as start,
            ):
                state.start_background_workers()
                self.assertEqual(state.features().tools, frozenset())
            discover.assert_not_called()
            start.assert_not_called()

    def test_monitoring_profile_omits_unsupported_administration_page(self) -> None:
        manifest = steps.build_web_panel_manifest(config(web_panel_port=9443), ["pve.example.test"])
        with tempfile.TemporaryDirectory() as temporary:
            state = panel.WebPanelState(manifest, agent_home=temporary)
            self.assertNotIn("admin", state.features().pages)
            self.assertNotIn("/admin", {item[0] for item in state.navigation("dashboard")})
            handler = object.__new__(panel.WebPanelHandler)
            handler.state = state
            handler._send = Mock()
            with patch.object(panel, "render_admin") as render:
                for path, method in (("/admin", handler.do_GET),
                                     ("/actions/admin", handler.do_POST),
                                     ("/actions/admin/cancel", handler.do_POST)):
                    with self.subTest(path=path):
                        handler.path = path
                        method()
                        self.assertEqual(handler._send.call_args.args[0], 404)
                render.assert_not_called()
        # Other profiles retain instructions for enabling their supported broker.
        self.assertIn("admin", panel.PanelFeatures().pages)

    def test_ca_routes_are_certificate_only_on_http_and_https(self) -> None:
        nginx = steps.render_web_panel_nginx(["pve.example.test"], 9443,
                                            cert_path="/tmp/server.crt", key_path="/tmp/server.key",
                                            ca_https_download=True)
        self.assertIn("listen 8442;", nginx)
        self.assertIn("listen 9443 ssl;", nginx)
        self.assertNotIn("listen 8443", nginx)
        self.assertEqual(nginx.count("location = /basaltwater-ca.crt"), 2)
        # The two certificate routes plus the public trust page and its icon.
        self.assertEqual(nginx.count("limit_except GET { deny all; }"), 4)
        http_server = nginx[nginx.index("listen 8442;"):nginx.index("listen 9443 ssl;")]
        self.assertNotIn("/trust", http_server)
        self.assertNotIn("/etc/pve", nginx)


class ProxmoxNginxIsolationTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = os.path.join(directory, "nginx.service.d", "panel.conf")
        self.enterContext(patch.object(isolation, "PROXMOX_PANEL_NGINX_DROPIN", self.path))
        self.runner = self.enterContext(patch.object(isolation, "run"))
        self.active = self.enterContext(patch.object(isolation, "is_service_active", return_value=True))

    def test_install_rerun_and_owned_removal(self) -> None:
        isolation.configure_proxmox_panel_nginx()
        with open(self.path, encoding="utf-8") as stream:
            self.assertIn(isolation.PROXMOX_PANEL_INACCESSIBLE_PATHS, stream.read())
        isolation.configure_proxmox_panel_nginx()
        self.assertEqual(self.runner.call_count, 4)
        isolation.remove_proxmox_panel_nginx()
        self.assertFalse(os.path.exists(self.path))
        isolation.remove_proxmox_panel_nginx()
        self.assertEqual(self.runner.call_count, 6)

    def test_retry_activates_isolation_after_interrupted_publication(self) -> None:
        self.runner.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            isolation.configure_proxmox_panel_nginx()
        self.assertTrue(os.path.isfile(self.path))
        self.runner.reset_mock(side_effect=True)
        isolation.configure_proxmox_panel_nginx()
        self.assertEqual(self.runner.call_args_list, [
            call("systemctl daemon-reload", check=True),
            call("systemctl restart nginx", check=True),
        ])
        self.active.assert_called_once_with("nginx")

    def test_failed_restart_restores_previous_configuration_and_mode(self) -> None:
        os.makedirs(os.path.dirname(self.path))
        original = isolation._MARKER + "\n[Service]\n# old isolation\n"
        with open(self.path, "w", encoding="utf-8") as stream:
            stream.write(original)
        os.chmod(self.path, 0o640)
        self.active.side_effect = [False, True]
        with self.assertRaisesRegex(RuntimeError, "Nginx did not start"):
            isolation.configure_proxmox_panel_nginx()
        with open(self.path, encoding="utf-8") as stream:
            self.assertEqual(stream.read(), original)
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o640)
        self.assertEqual(self.runner.call_count, 4)

    def test_failed_first_install_removes_dropin_and_restarts_old_nginx(self) -> None:
        self.active.side_effect = [False, True]
        with self.assertRaises(RuntimeError):
            isolation.configure_proxmox_panel_nginx()
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(self.runner.call_count, 4)

    def test_operator_files_and_links_are_refused_before_restart(self) -> None:
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w", encoding="utf-8") as stream:
            stream.write("[Service]\n# Operator configuration\n")
        for action in (isolation.configure_proxmox_panel_nginx, isolation.remove_proxmox_panel_nginx):
            with self.assertRaisesRegex(RuntimeError, "unmanaged"):
                action()
        os.rename(self.path, self.path + ".original")
        os.symlink(self.path + ".original", self.path)
        with self.assertRaises(OSError):
            isolation.configure_proxmox_panel_nginx()
        self.runner.assert_not_called()


if __name__ == "__main__":
    unittest.main()
