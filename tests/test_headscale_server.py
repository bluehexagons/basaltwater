"""Offline native hosting contract checks; never touch host services."""

from __future__ import annotations

from contextlib import ExitStack, redirect_stdout
from dataclasses import asdict
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from lib.atomic_io import write_json_atomic
from lib.config import SetupConfig
from lib.headscale import server
from web import headscale_steps as steps


def configuration(**values):
    return SetupConfig(host="vpn.example.com", username="operator", system_type="server_web", headscale=True,
                       headscale_domain="vpn.example.com", headscale_base_domain="mesh.example.net",
                       headscale_public_ipv4="198.51.100.34", **values)


def fixture_paths(root):
    root = Path(root)
    return server.ServerPaths(root / "etc", root / "data", root / "private", root / "nginx/site.conf", root / "socket")


class HeadscaleServerTests(unittest.TestCase):
    def test_installed_stable_version_accepts_build_metadata_but_not_prereleases(self):
        for label, expected in (("v0.29.7", "0.29.7"), ("v0.29.6+dirty", "0.29.6"),
                                ("0.29.7+build.12", "0.29.7")):
            with self.subTest(label=label), patch.object(server, "run", return_value=
                    subprocess.CompletedProcess([], 0, "headscale version " + label + "\ncommit: fixture\n")):
                self.assertEqual(server.installed_version(), expected)
        for output in ("", "headscale version v0.29.7-rc.1", "headscale version dev",
                       "headscale version v0.29.7+", "headscale version v0.29.7+dirty injected",
                       "unrelated diagnostic\nheadscale version v0.29.7"):
            with self.subTest(output=output), patch.object(server, "run", return_value=
                    subprocess.CompletedProcess([], 0, output)), self.assertRaises(ValueError):
                server.installed_version()

    def test_configtest_isolates_database_keys_and_environment(self):
        with tempfile.TemporaryDirectory() as root:
            paths = fixture_paths(root)
            paths.etc.mkdir()
            paths.data.mkdir()
            paths.config.write_text(server.render_config(configuration(), paths))
            paths.config.chmod(0o600)
            retained = {paths.data / "db.sqlite": b"live-database",
                        paths.data / "noise_private.key": b"private-noise",
                        paths.data / "derp_server_private.key": b"private-relay"}
            for path, value in retained.items():
                path.write_bytes(value)
                path.chmod(0o600)
            candidates = []

            def execute(command, **keywords):
                candidate = Path(command[2])
                candidates.append(candidate)
                content = json.loads(candidate.read_text())
                self.assertEqual(candidate.stat().st_mode & 0o777, 0o600)
                self.assertEqual(candidate.parent.stat().st_mode & 0o777, 0o700)
                self.assertFalse(any(key.startswith("HEADSCALE_") for key in keywords["env"]))
                database = Path(content["database"]["sqlite"]["path"])
                self.assertEqual(database.parent, candidate.parent)
                self.assertFalse(database.exists())
                database.write_bytes(b"native-migration")
                for section, filename, value in ((content["noise"], "noise.key", b"private-noise"),
                                                (content["derp"]["server"], "derp.key", b"private-relay")):
                    key = Path(section["private_key_path"])
                    self.assertEqual(key, candidate.parent / filename)
                    self.assertEqual(key.read_bytes(), value)
                    self.assertEqual(key.stat().st_mode & 0o777, 0o600)
                    key.write_bytes(b"native-side-effect")
                return subprocess.CompletedProcess(command, 1, "private-native-diagnostics")

            with patch.object(server, "run", side_effect=execute), \
                    patch.dict(server.os.environ, {"HEADSCALE_DATABASE_SQLITE_PATH": str(paths.data / "db.sqlite")}):
                with self.assertRaisesRegex(RuntimeError, "candidate not activated"):
                    server.configtest(paths.config)
            self.assertTrue(candidates)
            self.assertFalse(candidates[0].parent.exists())
            for path, value in retained.items():
                self.assertEqual(path.read_bytes(), value)

    @patch.object(steps.os, "fchown")
    @patch.object(steps, "require_capabilities")
    @patch.object(steps, "health")
    @patch.object(steps, "configtest")
    @patch.object(steps, "install_deb")
    @patch.object(steps, "preflight")
    @patch.object(steps, "run")
    def test_rerun_preserves_existing_policy_config_and_keys(self, run, preflight, install,
            configtest, health, capabilities, chown):
        with tempfile.TemporaryDirectory() as root:
            paths = fixture_paths(root)
            paths.etc.mkdir()
            paths.data.mkdir()
            paths.nginx.parent.mkdir()
            retained = [paths.config, paths.etc / "policy.hujson", paths.data / "noise_private.key"]
            for path in retained:
                path.write_text("retained-private-fixture")
            paths.config.write_text(server.render_config(configuration(), paths))
            domain = configuration().headscale_domain
            paths.nginx.write_text(server.render_nginx(domain, revision=1))
            paths.nginx.chmod(0o644)
            before = {path: path.read_text() for path in retained}
            preflight.return_value = server.manifest_for(configuration())
            run.return_value = subprocess.CompletedProcess([], 0, "Status: active")
            with patch.object(steps, "ServerPaths", return_value=paths), \
                    patch.object(steps, "publish_config") as publish:
                steps.configure_headscale(configuration(headscale_resolvers=["100.64.0.7"]))
                # An unedited earlier site is updated; an edited one is kept.
                self.assertEqual(server.render_nginx(domain), paths.nginx.read_text())
                paths.nginx.write_text(server.render_nginx(domain, revision=2))
                steps.configure_headscale(configuration())
                self.assertEqual(server.render_nginx(domain), paths.nginx.read_text())
                paths.nginx.write_text("# edited\n" + server.render_nginx(domain, revision=1))
                steps.configure_headscale(configuration())
                self.assertTrue(paths.nginx.read_text().startswith("# edited\n"))
                self.assertNotIn("syslog", paths.nginx.read_text())
            install.assert_not_called()
            publish.assert_not_called()
            for path in retained:
                self.assertEqual(path.read_text(), before[path])

    def test_older_server_is_upgraded_only_on_request(self):
        for requested in (False, True):
            with self.subTest(requested=requested), tempfile.TemporaryDirectory() as root, ExitStack() as stack:
                paths = fixture_paths(root)
                paths.private.mkdir(mode=0o700)
                output = stack.enter_context(redirect_stdout(io.StringIO()))
                stack.enter_context(patch.object(steps, "ServerPaths", return_value=paths))
                run = stack.enter_context(patch.object(steps, "run"))
                run.side_effect = lambda command, **options: subprocess.CompletedProcess(
                    command, 0, "amd64\n" if command[0] == "dpkg" else "Status: active")
                for name in ("require_capabilities", "configtest", "health", "verify_package", "relay_update"):
                    stack.enter_context(patch.object(steps, name, return_value=None))
                stack.enter_context(patch.object(server.os, "fchown"))
                stack.enter_context(patch.object(steps, "regular_bytes", return_value=b"edited"))
                stack.enter_context(patch.object(steps, "preflight", return_value=server.manifest_for(configuration(), "0.29.7")))
                upgrade = stack.enter_context(patch.object(steps, "upgrade_headscale"))
                steps.configure_headscale(configuration(headscale_upgrade=requested or None))
                urls = [call.args[0][-1] for call in run.call_args_list if call.args[0][0] == "curl"]
                if not requested:
                    upgrade.assert_not_called()
                    self.assertEqual([], urls)
                    self.assertIn("--headscale-upgrade", output.getvalue())
                    continue
                self.assertEqual(2, len(urls))
                self.assertEqual(("0.29.7", server.INSTALL_VERSION), tuple(
                    upgrade.call_args.kwargs[name].version for name in ("current", "target")))
                self.assertIn(["systemctl", "stop", "headscale"], [call.args[0] for call in run.call_args_list])

    def test_rerun_changes_only_relay_addresses(self):
        with tempfile.TemporaryDirectory() as root:
            paths = fixture_paths(root)
            paths.etc.mkdir()
            native = json.loads(server.render_config(configuration(), paths))
            native["dns"]["nameservers"]["global"] = ["100.64.0.7"]
            native["dns"]["override_local_dns"] = True
            paths.config.write_text(json.dumps(native))
            self.assertIsNone(server.relay_update(configuration(), paths))

            moved = configuration(headscale_public_ipv6="2001:db8::34")
            moved.headscale_public_ipv4 = "198.51.100.99"
            updated = json.loads(server.relay_update(moved, paths))
            relay = updated["derp"]["server"]
            self.assertEqual(("198.51.100.99", "2001:db8::34", "[::]:3478"),
                             (relay["ipv4"], relay["ipv6"], relay["stun_listen_addr"]))
            self.assertEqual(native["dns"], updated["dns"])

            # Without a fixed address, clients resolve the control hostname.
            dynamic = configuration()
            dynamic.headscale_public_ipv4 = None
            updated = json.loads(server.relay_update(dynamic, paths))
            self.assertNotIn("ipv4", updated["derp"]["server"])
            del native["derp"]["server"]["ipv4"]
            self.assertEqual(native, updated)

            paths.config.write_text("{}")
            with self.assertRaisesRegex(ValueError, "relay settings"):
                server.relay_update(configuration(), paths)

    @patch.object(steps.os, "chown")
    @patch.object(server.os, "fchown")
    @patch.object(steps.pwd, "getpwnam")
    @patch.object(steps, "setup_certificate_renewal")
    @patch.object(steps, "obtain_letsencrypt_certificate", return_value=True)
    @patch.object(steps, "verify_package")
    @patch.object(steps, "install_deb")
    @patch.object(steps, "require_capabilities")
    @patch.object(steps, "preflight", return_value=None)
    @patch.object(steps, "configtest")
    @patch.object(server, "configtest")
    @patch.object(server, "health")
    @patch.object(steps, "run")
    @patch.object(server, "run")
    def test_fresh_setup_publishes_private_manifest_after_health(self, native_run, run, health,
            native_test, configtest, preflight, capabilities, install, verify, certificate, renewal,
            account, fchown, chown):
        from types import SimpleNamespace
        account.return_value = SimpleNamespace(pw_uid=-1, pw_gid=-1)
        events = []
        def execute(cmd, **kw):
            events.append(cmd)
            output = ("Status: active" if cmd == ["ufw", "status"] else
                      "amd64" if cmd[0] == "dpkg" else
                      "inactive" if "--property=ActiveState" in cmd else "")
            return subprocess.CompletedProcess(cmd, 0, output)
        run.side_effect = native_run.side_effect = execute
        original_write = steps.write_json_atomic
        for fail_manifest in (False, True):
            with self.subTest(fail_manifest=fail_manifest), tempfile.TemporaryDirectory() as root:
                events.clear()
                health.reset_mock()
                paths = fixture_paths(root)
                paths.nginx.parent.mkdir()
                def write(path, value, **kwargs):
                    if fail_manifest and path == str(paths.manifest):
                        raise OSError("manifest publication failed")
                    original_write(path, value, **kwargs)
                with patch.object(steps, "ServerPaths", return_value=paths), \
                        patch.object(steps, "write_json_atomic", side_effect=write):
                    if fail_manifest:
                        with self.assertRaisesRegex(OSError, "manifest publication"):
                            steps.configure_headscale(configuration())
                    else:
                        steps.configure_headscale(configuration())
                health.assert_called_once_with(paths)
                self.assertEqual(json.loads((paths.etc / "policy.hujson").read_text())["acls"][0]["dst"], ["*:*"])
                if fail_manifest:
                    self.assertFalse(paths.manifest.exists())
                    self.assertTrue(paths.config.exists())
                    self.assertTrue((paths.private / "operation.json").exists())
                    restart = events.index(["systemctl", "restart", "headscale"])
                    mask = events.index(["systemctl", "mask", "headscale.service"])
                    stop = events.index(["systemctl", "stop", "headscale"])
                    self.assertLess(restart, mask)
                    self.assertLess(mask, stop)
                else:
                    self.assertEqual(server.load_manifest(paths), server.manifest_for(configuration()))
                    self.assertEqual(paths.manifest.stat().st_mode & 0o777, 0o600)
                    self.assertIn("proxy_set_header Upgrade", paths.nginx.read_text())
                    self.assertFalse((paths.private / "operation.json").exists())

    @patch.object(steps, "verify_package")
    @patch.object(steps, "install_deb")
    @patch.object(steps, "require_capabilities")
    @patch.object(server.shutil, "which", return_value=None)
    def test_failed_first_certificate_leaves_nothing_that_blocks_a_rerun(self, which, capabilities, install, verify):
        def execute(cmd, **kw):
            output = {"ufw": "Status: active", "dpkg": "amd64"}.get(cmd[0], "")
            return subprocess.CompletedProcess(cmd, 0, "not-found" if "--property=LoadState" in cmd else output)
        with tempfile.TemporaryDirectory() as root:
            paths = fixture_paths(root)
            paths.nginx.parent.mkdir()
            def refuse(*args, **kwargs):
                self.assertNotIn("listen 443", paths.nginx.read_text())
                return False
            with patch.object(steps, "ServerPaths", return_value=paths), \
                    patch.object(steps, "run", side_effect=execute), \
                    patch.object(server, "run", side_effect=execute), \
                    patch.object(steps, "obtain_letsencrypt_certificate", side_effect=refuse) as certificate:
                for _attempt in range(2):
                    with self.assertRaisesRegex(RuntimeError, "rerun the same setup command"):
                        steps.configure_headscale(configuration())
                self.assertEqual(2, certificate.call_count)
                install.assert_not_called()
                self.assertFalse(any(p.exists() for p in (paths.nginx, paths.etc, paths.data,
                                                          paths.private / "operation.json")))

                # Power loss during the wait keeps our plain HTTP site, and only that.
                paths.nginx.write_text(server.render_nginx("vpn.example.com", tls=False))
                paths.nginx.chmod(0o644)
                self.assertIsNone(server.preflight(configuration(), paths))
                paths.nginx.write_text(paths.nginx.read_text() + "# edited\n")
                with self.assertRaisesRegex(ValueError, "Unmanaged"):
                    server.preflight(configuration(), paths)

    def test_native_owned_only_render_and_candidate_resolvers(self):
        config = configuration(headscale_resolvers=["100.64.0.9"])
        rendered = json.loads(server.render_config(config))
        self.assertTrue(rendered["derp"]["server"]["verify_clients"])
        self.assertEqual(rendered["derp"]["urls"], [])
        self.assertEqual(rendered["derp"]["paths"], [])
        self.assertFalse(rendered["derp"]["auto_update_enabled"])
        self.assertNotIn("disable_check_updates", rendered)
        self.assertNotIn("auto_update", rendered)
        self.assertEqual(rendered["dns"]["nameservers"]["global"], [])
        self.assertFalse(rendered["dns"]["override_local_dns"])
        self.assertNotIn("100.64.0.9", json.dumps(rendered))
        self.assertEqual(rendered["unix_socket_permission"], "0600")
        for key in ("listen_addr", "grpc_listen_addr", "metrics_listen_addr"):
            self.assertTrue(rendered[key].startswith("127.0.0.1:"))

    def test_reachable_unicast_relay_and_same_network_guard(self):
        config = configuration()
        config.headscale_public_ipv4 = "192.0.2.5"
        self.assertEqual("192.0.2.5", json.loads(server.render_config(config))["derp"]["server"]["ipv4"])
        config.headscale_public_ipv4 = "127.0.0.1"
        with self.assertRaises(ValueError):
            server.render_config(config)
        with self.assertRaises(ValueError):
            configuration(tailscale=True, tailscale_login_server="https://vpn.example.com")

    def test_nginx_control_upgrade_and_no_general_logs(self):
        result = server.render_nginx("vpn.example.com")
        for content in ("proxy_http_version 1.1", "proxy_set_header Upgrade $http_upgrade",
                        "default upgrade", "proxy_set_header X-Forwarded-For $remote_addr",
                        "access_log off", "error_log /dev/null"):
            self.assertIn(content, result)
        self.assertNotIn("$proxy_add_x_forwarded_for", result)
        with self.assertRaises(ValueError):
            server.render_nginx("bad; inject")

    @patch.object(steps, "run")
    @patch.object(steps, "require_capabilities")
    def test_none_and_dry_run_are_inert(self, capabilities, run):
        config = configuration()
        config.headscale = None
        steps.configure_headscale(config)
        config.headscale = True
        config.dry_run = True
        steps.configure_headscale(config)
        capabilities.assert_not_called()
        run.assert_not_called()

    @patch.object(steps, "runtime_operation")
    @patch.object(steps, "load_manifest")
    @patch.object(steps, "require_capabilities")
    @patch.object(steps, "stopped")
    @patch.object(steps, "run")
    def test_disable_preserves_all_files(self, run, stopped, capabilities, manifest, operation):
        config = configuration()
        config.headscale = False
        steps.configure_headscale(config)
        self.assertEqual([c.args[0] for c in run.call_args_list],
                         [["systemctl", "stop", "headscale"], ["systemctl", "disable", "headscale"]])

    def test_unsafe_manifest_and_unknown_schema_fail_closed(self):
        with tempfile.TemporaryDirectory() as root:
            paths = fixture_paths(root)
            paths.private.mkdir()
            write_json_atomic(str(paths.manifest), {"schema": 999})
            with self.assertRaises(ValueError):
                server.load_manifest(paths)
            paths.manifest.unlink()
            paths.manifest.symlink_to(Path(root) / "absent")
            with self.assertRaises(OSError):
                server.load_manifest(paths)

    def test_preflight_accepts_the_matching_reviewed_installed_release(self):
        config = configuration()
        with tempfile.TemporaryDirectory() as root:
            paths = fixture_paths(root)
            for directory in (paths.etc, paths.data, paths.private, paths.nginx.parent):
                directory.mkdir(mode=0o700)
            paths.config.write_text(server.render_config(config, paths))
            paths.config.chmod(0o600)
            for path in (paths.etc / "policy.hujson", paths.data / "noise_private.key",
                         paths.data / "derp_server_private.key", paths.data / "db.sqlite", paths.nginx):
                path.touch(mode=0o600)
            with patch.object(server, "run", return_value=subprocess.CompletedProcess([], 0, "")), \
                    patch.object(server.Path, "glob", return_value=[]), \
                    patch.object(server, "installed_version") as installed_version:
                for version in ("0.29.7", "0.29.8", "0.29.9"):
                    with self.subTest(version=version):
                        manifest = server.manifest_for(config, version)
                        write_json_atomic(str(paths.manifest), asdict(manifest))
                        installed_version.return_value = version
                        self.assertEqual(server.preflight(config, paths), manifest)
                installed_version.return_value = "0.29.7"
                with self.assertRaisesRegex(ValueError, "version differs"):
                    server.preflight(config, paths)
                write_json_atomic(str(paths.manifest), asdict(server.manifest_for(config, "0.29.99")))
                with self.assertRaisesRegex(ValueError, "controlled upgrade"):
                    server.preflight(config, paths)

    def test_large_or_hardlinked_native_files_are_refused(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "native"
            with path.open("wb") as stream:
                stream.truncate(64 * 1024 * 1024 + 1)
            path.chmod(0o600)
            with self.assertRaises(ValueError):
                server.regular_bytes(path)
            path.write_text("fixture")
            import os
            os.link(path, Path(root) / "linked")
            with self.assertRaises(ValueError):
                server.regular_bytes(path)

    @patch.object(server.os, "fchown")
    def test_private_directory_does_not_adopt_writable_state(self, chown):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state"
            path.mkdir()
            path.chmod(0o775)
            with self.assertRaises(ValueError):
                server.private_directory(path)
            chown.assert_not_called()

    @patch.object(server, "run")
    @patch.object(server.shutil, "which", return_value=None)
    def test_unmanaged_state_and_listener_conflicts_precede_mutation(self, which, run):
        with tempfile.TemporaryDirectory() as root:
            paths = fixture_paths(root)
            paths.etc.mkdir()
            with self.assertRaisesRegex(ValueError, "Unmanaged"):
                server.preflight(configuration(), paths)
            run.assert_not_called()
            paths.etc.rmdir()
            run.side_effect = [subprocess.CompletedProcess([], 0, 'not-found'),
                               subprocess.CompletedProcess([], 0, 'tcp LISTEN 0 0 127.0.0.1:8080 *:* users:(("other",pid=1))')]
            with self.assertRaisesRegex(ValueError, "listener"):
                server.preflight(configuration(), paths)

    @patch.object(server.shutil, "which", return_value=None)
    @patch.object(server.Path, "glob", return_value=[])
    def test_preflight_checks_local_ports_and_protocol_without_parsing_ipv6_hextets(self, glob, which):
        listeners = (
            ('tcp LISTEN 0 128 [2001:db8:8080::1]:22 [2001:db8:443::2]:* users:(("sshd",pid=1))', False),
            ('tcp LISTEN 0 128 [::]:8080 [::]:* users:(("other",pid=1))', True),
            ('udp UNCONN 0 0 [::]:3478 [::]:* users:(("other",pid=1))', True),
            ('udp UNCONN 0 0 0.0.0.0:8080 0.0.0.0:* users:(("other",pid=1))', False),
            ('tcp LISTEN 0 128 *:3478 *:* users:(("other",pid=1))', False),
            ('tcp LISTEN 0 128 [::]:443 [::]:* users:(("other",pid=1))', True),
            ('udp UNCONN 0 0 [::]:443 [::]:* users:(("other",pid=1))', False),
            ('tcp LISTEN 0 128 [::]:443 [::]:* users:(("nginx",pid=1))', False),
            ('malformed observation', True),
        )
        with tempfile.TemporaryDirectory() as root:
            paths = fixture_paths(root)
            for listener, conflict in listeners:
                def execute(cmd, **kwargs):
                    output = "not-found" if cmd[0] == "systemctl" else listener if cmd[0] == "ss" else ""
                    return subprocess.CompletedProcess(cmd, 0, output)
                with self.subTest(listener=listener), patch.object(server, "run", side_effect=execute):
                    if conflict:
                        with self.assertRaisesRegex(ValueError, "listener|ingress"):
                            server.preflight(configuration(), paths)
                    else:
                        self.assertIsNone(server.preflight(configuration(), paths))

    @patch.object(server.os, "fchown")
    @patch.object(server, "run")
    @patch.object(server, "configtest")
    @patch.object(server, "health", side_effect=[RuntimeError("unhealthy"), None])
    @patch.object(server, "stopped")
    def test_failed_activation_restores_config(self, stopped, health, configtest, run, chown):
        with tempfile.TemporaryDirectory() as root:
            paths = fixture_paths(root)
            paths.etc.mkdir()
            paths.config.write_text("previous")
            paths.config.chmod(0o600)
            with self.assertRaisesRegex(RuntimeError, "unhealthy"):
                server.publish_config("candidate", paths, gid=-1)
            self.assertEqual(paths.config.read_text(), "previous")
            self.assertEqual(health.call_count, 2)

    @patch.object(server, "run")
    @patch.object(server, "verify_package")
    @patch.object(server, "stopped")
    def test_package_mask_precedes_install_and_survives_error(self, stopped, verify, run):
        def execute(command, **kwargs):
            if command[0] == "apt-get":
                raise RuntimeError("install failure")
        run.side_effect = execute
        with self.assertRaises(RuntimeError):
            version = server.INSTALL_VERSION
            server.install_deb(Path("/tmp/fixture.deb"), server.Release(version, "amd64", server.REVIEWED_SHA256[version]["amd64"]))
        self.assertEqual(run.call_args_list[0].args[0], ["systemctl", "mask", "headscale.service"])
        self.assertFalse(any("unmask" in call.args[0] for call in run.call_args_list))

    @patch.object(server.os, "fchown")
    def test_interruption_blocks_retry(self, chown):
        with tempfile.TemporaryDirectory() as root:
            paths = fixture_paths(root)
            with self.assertRaises(RuntimeError):
                with server.runtime_operation(paths, "headscale-test"):
                    raise RuntimeError("interrupted")
            with self.assertRaises(ValueError):
                with server.runtime_operation(paths, "headscale-test"):
                    self.fail("must not bypass unfinished operation")
