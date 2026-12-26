"""SSH-delivered CA installers and the public certificate trust page."""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import os
import shutil
import subprocess
import tempfile
import unittest
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from email.message import Message
from unittest.mock import Mock, call, patch

from common import godot_web_steps
from common import web_panel_steps as steps
from common.service_tools import basaltwater_web
from common.service_tools import web_panel_ca_install as install
from common.service_tools import web_panel_service as panel
from lib.config import SetupConfig
from lib.display import print_service_access_summary


def _pem(seed: bytes = b"fictional basaltwater test CA") -> bytes:
    """Return a PEM-shaped fixture; installers check bytes, not X.509 contents."""
    body = base64.encodebytes(hashlib.sha512(seed).digest() * 4)
    return b"-----BEGIN CERTIFICATE-----\n" + body + b"-----END CERTIFICATE-----\n"


def _manifest(**overrides: object) -> dict[str, object]:
    return {
        "version": 1, "title": "Coding VM", "host": "vm.example.test", "panel_url": "https://vm.example.test/",
        "system_type": "agent_code_vm", "username": "dev", "services": [], "access": [], "features": {},
        **overrides,
    }


TRUST = {"publicly_trusted": False, "url": "https://vm.example.test:8443/basaltwater-ca.crt", "sha256": "a" * 64}


class SshInstallScriptTest(unittest.TestCase):
    certificate = _pem()
    fingerprint = hashlib.sha256(certificate).hexdigest()

    def _run(self, script: str, shell: str = "sh") -> tuple[subprocess.CompletedProcess[str], str]:
        """Pipe a script into a shell, as `ssh ... | sh` does, with sudo stubbed."""
        directory = self.enterContext(tempfile.TemporaryDirectory())
        sudo = os.path.join(directory, "sudo")
        with open(sudo, "w", encoding="utf-8") as handle:
            handle.write('#!/bin/sh\nprintf \'%s\\n\' "$@" >> "$HOME/installed"\n'
                         'if [ "$1" = install ]; then cp "$3" "$HOME/installed.crt"; fi\n')
        os.chmod(sudo, 0o700)
        result = subprocess.run(
            [shell], input=script, cwd=directory, capture_output=True, text=True, timeout=10,
            env={"PATH": directory + ":/usr/bin:/bin", "TMPDIR": directory, "HOME": directory},
        )
        return result, directory

    def test_linux_scripts_install_the_exact_embedded_certificate(self) -> None:
        anchors = {
            "debian": ("/usr/local/share/ca-certificates/", "update-ca-certificates"),
            "arch": ("/etc/ca-certificates/trust-source/anchors/", "update-ca-trust"),
            "fedora": ("/etc/pki/ca-trust/source/anchors/", "update-ca-trust"),
        }
        for platform, (anchor, refresh) in anchors.items():
            for shell in ("sh", "bash"):
                with self.subTest(platform=platform, shell=shell):
                    result, directory = self._run(install.ssh_install_script(self.certificate, platform), shell)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("Certificate verified and installed", result.stdout)
                    with open(os.path.join(directory, "installed.crt"), "rb") as handle:
                        self.assertEqual(handle.read(), self.certificate)
                    with open(os.path.join(directory, "installed"), encoding="utf-8") as handle:
                        installed = handle.read()
                    self.assertIn(f"{anchor}basaltwater-ca-{self.fingerprint}.crt", installed)
                    self.assertIn(refresh, installed)
                    self.assertFalse(any(name.startswith("tmp.") for name in os.listdir(directory)))

    def test_truncated_transfer_runs_nothing(self) -> None:
        script = install.ssh_install_script(self.certificate, "debian")
        for cut in range(1, 8):
            with self.subTest(cut=cut):
                result, directory = self._run(script[:len(script) * cut // 8])
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("installed", os.listdir(directory))

    def test_altered_certificate_is_rejected_before_installation(self) -> None:
        script = install.ssh_install_script(self.certificate, "debian")
        line = self.certificate.decode().splitlines()[1]
        altered = ("B" if line[0] != "B" else "C") + line[1:]
        result, directory = self._run(script.replace(line, altered, 1))
        self.assertEqual(result.returncode, 1)
        self.assertIn("SHA-256 mismatch", result.stderr)
        self.assertNotIn("installed", os.listdir(directory))

    def test_macos_and_windows_scripts_embed_the_certificate(self) -> None:
        macos = install.ssh_install_script(self.certificate, "macos")
        self.assertIn("shasum -a 256", macos)
        self.assertIn("security add-trusted-cert", macos)
        self.assertIn(self.fingerprint, macos)
        self.assertEqual(subprocess.run(["bash", "-n"], input=macos, text=True).returncode, 0)
        windows = install.ssh_install_script(self.certificate, "windows")
        self.assertTrue(windows.startswith("& {"))
        self.assertIn(f"$ExpectedSha256 = '{self.fingerprint}'", windows)
        for line in self.certificate.decode().splitlines():
            self.assertIn(f"      '{line}'\n", windows)
        self.assertIn(install._SSH_NOTE, windows)
        self.assertNotIn("Invoke-WebRequest", windows)

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell is optional on the Debian test host")
    def test_windows_script_parses_in_powershell(self) -> None:
        script = install.ssh_install_script(self.certificate, "windows")
        check = ("$errors = $null; [System.Management.Automation.Language.Parser]::ParseInput("
                 "[Console]::In.ReadToEnd(), [ref]$null, [ref]$errors) | Out-Null; exit $errors.Count")
        result = subprocess.run(["pwsh", "-NoProfile", "-Command", check], input=script,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_browser_stores_and_invalid_choices(self) -> None:
        self.assertIn("certutil", install.ssh_install_script(self.certificate, "arch", "chromium"))
        self.assertIn("Firefox on Linux", install.ssh_install_script(self.certificate, "fedora", "firefox"))
        for platform, browser in (("macos", "firefox"), ("windows", "chromium"), ("plan9", "system"),
                                  ("debian", "safari")):
            with self.subTest(platform=platform, browser=browser), self.assertRaises(ValueError):
                install.ssh_install_script(self.certificate, platform, browser)

    def test_only_one_bounded_lf_pem_certificate_is_embedded(self) -> None:
        invalid = (
            b"",
            b"not a certificate\n",
            self.certificate.replace(b"\n", b"\r\n"),
            self.certificate + self.certificate,
            self.certificate.replace(b"\n-----END", b"\nBASALTWATER_CA\n-----END"),
            self.certificate.replace(b"\n-----END", b"\n'; exit\n-----END"),
            self.certificate.rstrip(b"\n"),
        )
        for certificate in invalid:
            with self.subTest(certificate=certificate[:40]), self.assertRaises(ValueError):
                install.ssh_install_script(certificate, "debian")
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "ca.crt")
            with open(path, "wb") as handle:
                handle.write(b"-----BEGIN CERTIFICATE-----\n" + b"QUFB\n" * 20000 + b"-----END CERTIFICATE-----\n")
            with self.assertRaises(ValueError):
                install.read_certificate(path)


class SshInstallCommandTest(unittest.TestCase):
    def test_commands_name_the_account_program_and_runner(self) -> None:
        cases = (
            (dict(host="vm.example.test", platform="debian"),
             "ssh -n USER@vm.example.test basaltwater-web ca --install-script debian | sh"),
            (dict(host="192.0.2.10", platform="arch", browser="firefox", username="dev"),
             "ssh -n dev@192.0.2.10 basaltwater-web ca --install-script arch --browser firefox | sh"),
            (dict(host="vm.example.test", platform="windows", username="dev"),
             "ssh -n dev@vm.example.test basaltwater-web ca --install-script windows | Out-String | Invoke-Expression"),
            (dict(host="pve.example.test", platform="macos", username="developer", proxmox=True),
             f"ssh -n root@pve.example.test {install.PROXMOX_INSTALL_PROGRAM} --install-script macos | sh"),
            (dict(host="2001:db8::10", platform="debian", username="dev"),
             "ssh -n dev@2001:db8::10 basaltwater-web ca --install-script debian | sh"),
        )
        for arguments, expected in cases:
            with self.subTest(arguments=arguments):
                arguments = dict(arguments)
                self.assertEqual(install.ssh_install_command(arguments.pop("host"), arguments.pop("platform"),
                                                             **arguments), expected)

    def test_unsafe_hosts_accounts_and_choices_are_rejected(self) -> None:
        for arguments in (dict(host="vm.example.test; id"), dict(host="-oProxyCommand=id"),
                          dict(host="vm.example.test", username="dev; id"), dict(host="vm.example.test", browser="edge"),
                          dict(host="vm.example.test", platform="windows", browser="firefox")):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                arguments = {"platform": "debian", **arguments}
                install.ssh_install_command(arguments.pop("host"), arguments.pop("platform"), **arguments)

    def test_target_host_skips_addresses_another_device_cannot_use(self) -> None:
        self.assertEqual(install.ssh_target_host(None, "localhost", "127.0.0.1", "fe80::1%eth0", "169.254.1.1",
                                                 "vm.example.test"), "vm.example.test")
        self.assertEqual(install.ssh_target_host("::", "192.0.2.10", "vm.example.test"), "192.0.2.10")
        self.assertIsNone(install.ssh_target_host("localhost.", "bad host", 42))

    def test_local_platform_follows_the_setup_computer(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "os-release")
            for contents, expected in (
                ('ID=debian\n', "debian"), ('ID=ubuntu\nID_LIKE=debian\n', "debian"),
                ('ID="cachyos"\nID_LIKE="arch"\n', "arch"), ('ID="rocky"\nID_LIKE="rhel centos fedora"\n', "fedora"),
                ('ID=fedora\n', "fedora"), ('ID=opensuse-tumbleweed\nID_LIKE="opensuse suse"\n', None),
            ):
                with self.subTest(contents=contents), patch.object(install.sys, "platform", "linux"):
                    with open(path, "w", encoding="utf-8") as handle:
                        handle.write(contents)
                    self.assertEqual(install.local_install_platform(path), expected)
            for platform, expected in (("darwin", "macos"), ("win32", "windows"), ("freebsd14", None)):
                with self.subTest(platform=platform), patch.object(install.sys, "platform", platform):
                    self.assertEqual(install.local_install_platform(path), expected)
            with patch.object(install.sys, "platform", "linux"):
                self.assertIsNone(install.local_install_platform(os.path.join(directory, "missing")))


class SshInstallEntryPointTest(unittest.TestCase):
    certificate = _pem()

    def _ca_file(self, contents: bytes | None) -> str:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        path = os.path.join(directory, "basaltwater-ca.crt")
        if contents is not None:
            with open(path, "wb") as handle:
                handle.write(contents)
        return path

    def test_proxmox_module_prints_the_published_ca_installer(self) -> None:
        for contents, code, expected in (
            (self.certificate, 0, install.ssh_install_script(self.certificate, "arch", "chromium")),
            (None, 1, "needs no client certificate installation"),
            (b"not a certificate\n", 1, "Error: The CA file must contain exactly one PEM certificate"),
        ):
            with self.subTest(code=code, expected=expected[:30]):
                path = self._ca_file(contents)
                with (patch.object(godot_web_steps, "GODOT_WEB_CA_DOWNLOAD", path),
                      redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                    self.assertEqual(install.main(["--install-script", "arch", "--browser", "chromium"]), code)
                if code == 0:
                    self.assertEqual(output.getvalue(), expected)
                else:
                    self.assertEqual(output.getvalue(), "")
                    self.assertIn(expected, errors.getvalue())

    def test_vm_command_prints_the_policy_ca_installer(self) -> None:
        path = self._ca_file(self.certificate)
        for policy, argv, code, expected in (
            ({"ca_certificate": path}, ["ca", "--install-script", "debian"], 0,
             install.ssh_install_script(self.certificate, "debian")),
            ({"ca_certificate": path}, ["ca", "--install-script", "fedora", "--browser", "firefox"], 0,
             install.ssh_install_script(self.certificate, "fedora", "firefox")),
            ({"ca_certificate": path}, ["ca", "--install-script", "macos", "--browser", "firefox"], 2,
             "only to Linux"),
            ({}, ["ca", "--install-script", "debian"], 1, "No VM-local CA is configured"),
            ({"ca_certificate": path}, ["ca", "--browser", "firefox"], 2, "--browser applies only with --install-script"),
        ):
            with self.subTest(argv=argv, policy=bool(policy)):
                with (patch.object(basaltwater_web, "_load_policy", return_value=policy),
                      patch.object(basaltwater_web.os, "geteuid", return_value=1000),
                      redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                    self.assertEqual(basaltwater_web.main(argv), code)
                if code == 0:
                    self.assertEqual(output.getvalue(), expected)
                else:
                    self.assertIn(expected, output.getvalue() + errors.getvalue())
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            basaltwater_web.main(["ca", "--json", "--install-script", "debian"])

    def test_vm_command_choices_match_the_installer(self) -> None:
        # basaltwater_web lists the choices literally to avoid importing the renderer.
        parser = basaltwater_web._parser()
        commands = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))
        choices = {action.dest: tuple(action.choices) for action in commands.choices["ca"]._actions if action.choices}
        self.assertEqual(choices, {"install_script": install.INSTALL_PLATFORMS, "browser": install.INSTALL_BROWSERS})


class PublicTrustPageTest(unittest.TestCase):
    def _render(self, trust: dict[str, object] | None, *, visited_host: str | None = None, **manifest: object) -> str:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        state = panel.WebPanelState(_manifest(**manifest), agent_home=directory)
        with patch.object(state, "certificate_trust", return_value=trust):
            return panel.render_public_trust(state, visited_host)

    def test_public_page_offers_ssh_without_naming_the_account(self) -> None:
        rendered = self._render(TRUST)
        self.assertIn("<h1>Trust this machine</h1>", rendered)
        self.assertIn('<details class="trust-disclosure" open>', rendered)
        self.assertIn("ssh -n USER@vm.example.test basaltwater-web ca --install-script debian | sh", rendered)
        self.assertIn('data-trust-ssh-placeholder="true"', rendered)
        self.assertIn("SHA-256 " + "a" * 64, rendered)
        self.assertNotIn("dev@", rendered)
        self.assertNotIn("Other devices can open these instructions", rendered)
        self.assertNotIn("/t3/", rendered)
        self.assertNotIn('src="', rendered)

    def test_public_page_downloads_from_the_visited_name_only_when_it_is_ours(self) -> None:
        original = urllib.parse.urlsplit(str(TRUST["url"]))
        names = ["vm.mesh.example.com", "fd7a:115c:a1e0::2"]
        for visited, expected in (("vm.mesh.example.com", "vm.mesh.example.com"), ("fd7a:115c:a1e0::2", "[fd7a:115c:a1e0::2]"),
                                  ("other.example.com", original.hostname), (None, original.hostname)):
            with self.subTest(visited=visited):
                rendered = self._render(TRUST, visited_host=visited, identities=names)
                port = f":{original.port}" if original.port else ""
                self.assertIn(f'<a class="trust-download" href="https://{expected}{port}{original.path}">', rendered)
                self.assertNotIn("other.example.com", rendered)

    def test_a_publicly_trusted_name_needs_no_installation(self) -> None:
        name = "vm.mesh.example.com"
        joined = {"identities": ["vm.example.test", name], "remote_host": name, "public_name": name,
                  "panel_url": "https://vm.example.test/"}
        rendered = self._render(TRUST, visited_host=name, **joined)
        self.assertIn("<h1>Sign in to continue</h1>", rendered)
        self.assertIn("already trust this address", rendered)
        self.assertNotIn("--install-script", rendered)
        rendered = self._render(TRUST, visited_host="vm.example.test", **joined)
        self.assertIn("<h1>Trust this machine</h1>", rendered)
        self.assertIn(f'With Tailscale, open <a href="https://{name}/">', rendered)
        self.assertIn("--install-script", rendered)
        self.assertNotIn("With Tailscale, open", self._render(TRUST, visited_host="vm.example.test"))

    def test_public_page_prefers_the_setup_address_and_proxmox_root(self) -> None:
        rendered = self._render(TRUST, ssh_host="192.0.2.10")
        self.assertIn("ssh -n USER@192.0.2.10 ", rendered)
        rendered = self._render(TRUST, system_type="server_proxmox", host="pve.example.test", username="root")
        self.assertIn(f"ssh -n root@pve.example.test {install.PROXMOX_INSTALL_PROGRAM} --install-script", rendered)
        self.assertNotIn("data-trust-ssh-placeholder", rendered)

    def test_public_page_hides_host_diagnostics(self) -> None:
        rendered = self._render({"status": "unknown", "reason": "configured CA certificate is missing"})
        self.assertIn("Certificate trust could not be verified", rendered)
        self.assertNotIn("configured CA certificate is missing", rendered)
        self.assertNotIn("Gateway diagnostic", rendered)
        self.assertNotIn("refresh --dry-run", rendered)
        self.assertIn("No enrollment details published", self._render(None))
        self.assertIn("No certificate installation required", self._render({"publicly_trusted": True}))

    def test_service_serves_the_page_to_get_and_head(self) -> None:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        handler = object.__new__(panel.WebPanelHandler)
        handler.state = panel.WebPanelState(_manifest(), agent_home=directory)
        handler.headers = Message()
        handler.headers["Host"] = "VM.mesh.example.com"
        handler._send = Mock()
        with patch.object(panel, "render_public_trust", return_value="<p>trust</p>") as render:
            for method in (handler.do_GET, handler.do_HEAD):
                with self.subTest(method=method.__name__):
                    handler._send.reset_mock()
                    handler.path = install.PUBLIC_TRUST_PATH
                    method()
                    handler._send.assert_called_once_with(200, "<p>trust</p>", "text/html")
        self.assertEqual([call(handler.state, "vm.mesh.example.com")] * 2, render.call_args_list)


class PublicTrustNginxTest(unittest.TestCase):
    def test_tls_panel_serves_only_exact_public_paths_without_identity(self) -> None:
        nginx = steps.render_web_panel_nginx(["vm.example.test"], 443, cert_path="/cert.pem", key_path="/key.pem")
        panel_server = nginx[nginx.index("    listen 443 ssl;"):]
        self.assertIn("    error_page 401 /trust;\n", panel_server)
        self.assertEqual(panel_server.count("auth_basic off;"), 2)
        for path in ("/trust", "/favicon.svg"):
            with self.subTest(path=path):
                start = panel_server.index(f"    location = {path} {{\n")
                block = panel_server[start:panel_server.index("\n    }\n", start)]
                self.assertIn("limit_except GET { deny all; }", block)
                self.assertIn("limit_req zone=basaltwater_web_panel_auth", block)
                self.assertIn(f"rewrite ^ {path}? break;", block)
                self.assertIn('proxy_set_header X-Basaltwater-User "";', block)
                self.assertIn('proxy_set_header Authorization "";', block)
        self.assertNotIn("location /trust", nginx)
        self.assertNotIn("location ^~ /trust", nginx)

    def test_http_panel_has_no_public_trust_page(self) -> None:
        nginx = steps.render_web_panel_nginx(["vm.example.test"], 80)
        self.assertNotIn("/trust", nginx)
        self.assertNotIn("auth_basic off", nginx)

    def test_manifest_prefers_the_address_setup_used_for_ssh(self) -> None:
        for host, expected in (("192.0.2.10", "192.0.2.10"), ("vm.example.test", "vm.example.test"),
                               ("localhost", "panel.example.test")):
            with self.subTest(host=host):
                config = SetupConfig(host=host, username="dev", system_type="server_dev", web_panel_port=443,
                                     enable_ssl=True)
                manifest = steps.build_web_panel_manifest(config, ["panel.example.test"])
                self.assertEqual(manifest.get("ssh_host"), expected)


class SetupTrustSummaryTest(unittest.TestCase):
    fingerprint = "b" * 64

    def _summary(self, platform: str | None, **overrides: object) -> str:
        values: dict[str, object] = dict(host="192.0.2.10", username="dev", system_type="server_dev",
                                         web_panel_port=443, enable_ssl=True)
        values.update(overrides)
        with (patch.object(install, "local_install_platform", return_value=platform),
              redirect_stdout(io.StringIO()) as output):
            print_service_access_summary(SetupConfig(**values),
                                         remote_access_details={"web-panel-ca-sha256": self.fingerprint})
        return output.getvalue()

    def test_summary_lists_the_trust_page_fingerprint_and_local_command(self) -> None:
        rendered = self._summary("debian")
        self.assertIn("Certificate trust: https://192.0.2.10/trust — install steps for any device; no sign-in", rendered)
        self.assertIn(f"Web panel CA: SHA-256 {self.fingerprint}", rendered)
        self.assertIn("Trust this computer: ssh -n dev@192.0.2.10 basaltwater-web ca --install-script debian | sh",
                      rendered)
        self.assertIn("(PowerShell)", self._summary("windows"))
        rendered = self._summary("macos", system_type="server_proxmox", username="developer")
        self.assertIn(f"ssh -n root@192.0.2.10 {install.PROXMOX_INSTALL_PROGRAM} --install-script macos | sh",
                      rendered)

    def test_summary_names_the_address_for_other_networks(self) -> None:
        with redirect_stdout(io.StringIO()) as output:
            print_service_access_summary(
                SetupConfig(host="192.0.2.10", username="dev", system_type="server_dev", web_panel_port=443, enable_ssl=True),
                remote_access_details={"web-panel-tailscale": "https://vm.mesh.example.com/"})
        self.assertIn("    Web panel over Tailscale: https://vm.mesh.example.com/ — works on any network", output.getvalue())

    def test_summary_limits_enrollment_to_the_lan_beside_a_public_certificate(self) -> None:
        with redirect_stdout(io.StringIO()) as output:
            print_service_access_summary(
                SetupConfig(host="192.0.2.10", username="dev", system_type="server_dev", web_panel_port=443, enable_ssl=True),
                remote_access_details={"web-panel-tailscale": "https://vm.mesh.example.com/", "web-panel-ca-sha256": self.fingerprint,
                                       "web-panel-tailscale-certificate": "public"})
        self.assertIn("on your enrolled devices; no certificate to install", output.getvalue())
        self.assertIn("/trust — install steps for devices that use this address", output.getvalue())

    def test_summary_omits_lines_it_cannot_support(self) -> None:
        rendered = self._summary(None)
        self.assertIn("Web panel CA: SHA-256", rendered)
        self.assertNotIn("Trust this computer", rendered)
        self.assertNotIn("Trust this computer", self._summary("debian", host="localhost"))
        with redirect_stdout(io.StringIO()) as output:
            print_service_access_summary(SetupConfig(host="192.0.2.10", username="dev", system_type="server_dev",
                                                     web_panel_port=443, enable_ssl=True))
        self.assertNotIn("Web panel CA", output.getvalue())

    def test_setup_output_capture_accepts_only_a_sha256(self) -> None:
        from lib import setup_common

        setup_common._LAST_REMOTE_ACCESS_DETAILS.clear()
        self.addCleanup(setup_common._LAST_REMOTE_ACCESS_DETAILS.clear)
        for value in ("B" * 64, "b" * 63, "b" * 64 + " extra", "<script>"):
            setup_common._record_remote_access_output(f"  ✓ Web panel CA SHA-256: {value}\n")
        self.assertEqual(setup_common.get_last_remote_access_details(), {})
        setup_common._record_remote_access_output(f"  ✓ Web panel CA SHA-256: {self.fingerprint}\n")
        self.assertEqual(setup_common.get_last_remote_access_details(), {"web-panel-ca-sha256": self.fingerprint})


if __name__ == "__main__":
    unittest.main()
